"""SQLite queue recovery and atomic file publication on a copy of the original DB."""

import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from app.errors import ApiError
from app.store import Store


class SessionStoreTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        database = root / "database.sqlite3"
        shutil.copyfile(Path(__file__).resolve().parents[1] / "database/voiceclone.sqlite3", database)
        self.store = Store(database, root / "media")
        self.upload = root / "upload"
        self.upload.write_bytes(b"content already validated by the HTTP adapter")
        self.sid = self.store.create("u1", self.upload)["sessionId"]
        self.store.save_voice("u1", self.sid, self.upload)
        self.config = {
            "sourceLanguage": "en", "targetLanguage": "ru", "preserveMusic": False,
            "embedSubtitles": True, "model": {"source": "BUILTIN_QWEN", "modelId": "qwen"},
        }
        self.store.save_config("u1", self.sid, self.config)

    def test_racing_starts_and_interrupted_claim(self):
        self.assertEqual(self.store.pending_jobs(), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = [pool.submit(self.store.start, "u1", self.sid) for _ in range(2)]
        self.assertEqual(sorted(result.result()[0] for result in starts), [200, 202])
        other = Store(self.store.path, self.store.media)
        self.assertEqual(other.pending_jobs(), [self.sid])
        with self.store.claim(self.sid) as job:
            self.assertEqual(job["config"], self.config)
            self.assertEqual(job["video"].read_bytes(), self.upload.read_bytes())
            with other.claim(self.sid) as duplicate:
                self.assertIsNone(duplicate)
            self.assertTrue(self.store.progress(self.sid, "RECOGNITION", 15))
        # The worker stopped without persisting a terminal state. A restart must
        # avoid repeating model calls already made during that attempt.
        old_work = self.store.work_dir(self.sid)
        old_work.mkdir(parents=True, exist_ok=True)
        (old_work / "orphan.wav").write_bytes(b"partial synthesis")
        with other.claim(self.sid) as recovered:
            self.assertIsNone(recovered)
        self.assertFalse(old_work.exists())
        self.assertEqual(other.status("u1", self.sid)["errorCode"], "PROCESSING_INTERRUPTED")
        self.assertEqual(other.pending_jobs(), [])
        self.assertTrue(other.running("s4"))  # The legacy fixture never enters the queue.
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM error_logs WHERE session_id=?",
                                        (self.sid,)).fetchone()[0], 1)

    def test_failed_publication_rolls_back_files_transcript_and_status(self):
        self.store.start("u1", self.sid)
        objects = self.store.media / "objects"
        inputs = set(objects.iterdir())
        segment = {"start_ms": 0, "end_ms": 1100, "original_text": "Hello", "translated_text": "Привет"}
        with self.assertRaises(ApiError):
            self.store.complete(self.sid, self.upload, self.upload, [segment, segment])
        self.assertEqual(set(objects.iterdir()), inputs)
        self.assertTrue(self.store.running(self.sid))
        self.assertTrue(self.store.complete(self.sid, self.upload, self.upload, [segment]))
        self.assertEqual(self.store.result("u1", self.sid).read_bytes(), self.upload.read_bytes())
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM transcripts WHERE session_id=?",
                                        (self.sid,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM media_files WHERE session_id=?",
                                        (self.sid,)).fetchone()[0], 3)

    def test_concurrent_completion_and_cancellation_publish_one_terminal_state(self):
        self.store.start("u1", self.sid)
        with ThreadPoolExecutor(max_workers=2) as pool:
            complete = pool.submit(self.store.complete, self.sid, self.upload)
            cancel = pool.submit(self.store.cancel, "u1", self.sid)
        if complete.result():
            with self.assertRaises(ApiError) as failure:
                cancel.result()
            self.assertEqual(failure.exception.code, "CANCELLATION_REJECTED")
            self.assertEqual(self.store.status("u1", self.sid)["status"], "COMPLETED")
        else:
            self.assertIsNone(cancel.result())
            self.assertEqual(self.store.status("u1", self.sid)["status"], "CANCELLED")
            self.assertFalse(self.store.fail(self.sid, "SYNTHESIS", "SYNTHESIS_ERROR", "Сбой синтеза."))
            self.assertEqual(len(list((self.store.media / "objects").iterdir())), 2)
        with closing(sqlite3.connect(self.store.path)) as db:
            states = db.execute("SELECT status FROM history_events WHERE session_id=?", (self.sid,)).fetchall()
            self.assertEqual(len(states), 3)

    def test_uploaded_model_requires_registered_owner(self):
        sid = self.store.create("u2", self.upload)["sessionId"]
        for artifact in ("a1", "unknown", "../models/private.gguf"):
            config = {**self.config, "model": {
                "source": "UPLOADED", "modelId": "lecture", "artifactId": artifact,
            }}
            with self.subTest(artifact=artifact), self.assertRaises(ApiError) as failure:
                self.store.save_config("u2", sid, config)
            self.assertEqual(failure.exception.code, "INVALID_CONFIG")

    def test_settings_replace_and_reject_foreign_reference(self):
        allowed = {**self.config, "model": {"source": "UPLOADED", "modelId": "test", "artifactId": "a1"}}
        self.store.save_config("u1", self.sid, allowed)
        for invalid in [
            {**self.config, "model": {"source": "EXTERNAL_API", "modelId": "x", "connectionId": "c1"}},
            {**self.config, "model": []}, {**self.config, "model": {"source": [], "modelId": "x"}},
            {**self.config, "preserveMusic": 1}, {**self.config, "extra": "x"},
        ]:
            with self.subTest(config=invalid), self.assertRaises(ApiError) as failure:
                self.store.save_config("u1", self.sid, invalid)
            self.assertEqual(failure.exception.code, "INVALID_CONFIG")
        self.store.start("u1", self.sid)
        with self.store.claim(self.sid) as job:
            self.assertEqual(job["config"], allowed)
            self.assertEqual(job["artifact_path"], self.store.media / "models/u1/lecture-model.gguf")
