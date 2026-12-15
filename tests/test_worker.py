"""Exercise queue ownership, subprocess termination and result handoff without ML weights."""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import worker
from app.store import Store


# The worker executable receives exactly the same DB, media and working directory
# as the production interpreter. Only the long model computation is substituted.
CHILD = """
import json
import os
import sys
import subprocess
import time
from pathlib import Path
sys.path.insert(0, os.getcwd())
from app.store import Store

database, media, work = map(Path, sys.argv[3:6])
job = json.loads((work / 'job.json').read_text())
sid = job['session_id']
store = Store(database, media)
store.progress(sid, 'RECOGNITION', 10)
with (media / 'launches').open('a') as launches:
    print(sid, os.getpid(), file=launches)
mode = job['config']['model']['modelId']
if mode == 'wait':
    time.sleep(30)
elif mode == 'crash':
    descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
    (media / 'descendant').write_text(str(descendant.pid))
    os._exit(9)
elif mode == 'bad-manifest':
    (work / 'result.json').write_text('{')
else:
    (work / 'final.mp4').write_bytes(b'finished video')
    (work / 'dubbing.wav').write_bytes(b'finished audio')
    (work / 'result.json').write_text(json.dumps({
        'video': str(work / 'final.mp4'), 'audio': str(work / 'dubbing.wav'), 'segments': []}))
"""


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        database = root / "database.sqlite3"
        shutil.copyfile(Path(__file__).resolve().parents[1] / "database/voiceclone.sqlite3", database)
        self.store = Store(database, root / "media")
        self.upload = root / "upload"
        self.upload.write_bytes(b"validated")
        child = root / "worker-python"
        child.write_text("#!" + sys.executable + "\n" + CHILD)
        child.chmod(0o700)
        env = patch.dict(os.environ, {"VOICECLONE_WORKER_PYTHON": str(child)})
        env.start()
        self.addCleanup(env.stop)

    def job(self, mode):
        sid = self.store.create("u1", self.upload)["sessionId"]
        self.store.save_voice("u1", sid, self.upload)
        self.store.save_config("u1", sid, {
            "sourceLanguage": "en", "targetLanguage": "ru", "preserveMusic": False,
            "embedSubtitles": False, "model": {"source": "BUILTIN_QWEN", "modelId": mode},
        })
        self.store.start("u1", sid)
        return sid

    def runner(self):
        runner = worker.JobRunner(self.store)
        self.addCleanup(runner.close)
        return runner

    def wait_for(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if result := condition():
                return result
            time.sleep(0.025)
        self.fail("Timed out waiting for worker condition")

    def terminal(self, sid):
        def state():
            row = self.store.status("u1", sid)
            return row if row["status"] not in ("CREATED", "RUNNING") else None
        return self.wait_for(state)

    def test_unavailable_job_does_not_block_other_sessions(self):
        blocked, healthy = self.job("wait"), self.job("success")
        real_claim = self.store.claim

        def claim(sid):
            if sid == blocked:
                raise OSError("job staging disk offline")
            return real_claim(sid)

        with patch.object(self.store, "pending_jobs", return_value=[blocked, healthy]), patch.object(
                self.store, "claim", side_effect=claim):
            runner = worker.JobRunner(self.store)
            try:
                self.assertEqual(self.terminal(healthy)["status"], "COMPLETED")
            finally:
                runner.close()
        self.assertTrue(self.store.running(blocked))

    def test_two_runners_launch_once_and_publish_result(self):
        sid = self.job("success")
        self.runner()
        self.runner()
        self.assertEqual(self.terminal(sid)["status"], "COMPLETED")
        launches = (self.store.media / "launches").read_text().splitlines()
        self.assertEqual([line.split()[0] for line in launches], [sid])
        self.assertEqual(self.store.result("u1", sid).read_bytes(), b"finished video")

    @staticmethod
    def no_process(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def test_failure_reaps_tools_after_worker_crash(self):
        sid = self.job("crash")
        self.runner()
        failure = self.terminal(sid)
        self.assertEqual(failure["errorCode"], "RECOGNITION_ERROR")
        pid = int((self.store.media / "descendant").read_text())
        self.wait_for(lambda: self.no_process(pid))

    def test_cancel_stops_the_process_and_preserves_cancelled(self):
        sid = self.job("wait")
        runner = self.runner()
        launches = self.store.media / "launches"
        self.wait_for(lambda: launches.exists() and launches.read_text().strip())
        pid = int(launches.read_text().split()[1])
        self.store.cancel("u1", sid)
        runner.wake()

        self.wait_for(lambda: self.no_process(pid))
        self.assertEqual(self.store.status("u1", sid)["status"], "CANCELLED")
        self.assertFalse(self.store.pending_jobs())

    def test_stage_deadline_fails_job_and_releases_queue(self):
        short_deadline = patch.object(worker, "STAGE_SECONDS", 1.0)
        short_deadline.start()
        self.addCleanup(short_deadline.stop)
        sid = self.job("wait")
        runner = self.runner()
        failure = self.terminal(sid)
        self.assertEqual((failure["status"], failure["errorCode"]), ("FAILED", "RECOGNITION_TIMEOUT"))
        next_sid = self.job("success")
        runner.wake()
        self.assertEqual(self.terminal(next_sid)["status"], "COMPLETED")

    def test_bad_manifest_does_not_stop_queue(self):
        sid = self.job("bad-manifest")
        runner = self.runner()
        self.assertEqual(self.terminal(sid)["status"], "FAILED")
        next_sid = self.job("success")
        runner.wake()
        self.assertEqual(self.terminal(next_sid)["status"], "COMPLETED")
