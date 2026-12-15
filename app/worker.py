"""Run one media job at a time, outside the HTTP process and SQLite transactions."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .errors import ApiError
from .store import Store

LOG = logging.getLogger(__name__)
PROJECT = Path(__file__).resolve().parents[1]
STAGE_SECONDS = 600
FAILURES = {
    "RECOGNITION": "Не удалось распознать речь.",
    "TRANSLATION": "Не удалось перевести речь.",
    "SYNTHESIS": "Не удалось синтезировать звуковую дорожку.",
    "COMPOSITION": "Не удалось собрать итоговое видео.",
}


def _stop_group(process):
    # Child tools (FFmpeg and model helpers) belong to this same process group.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


class JobRunner:
    def __init__(self, store: Store):
        self.store = store
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._schedule, name="voiceclone-jobs", daemon=True)
        self._thread.start()

    def wake(self):
        self._wake.set()

    def close(self):
        self._stop.set()
        self.wake()
        self._thread.join()

    def _schedule(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                pending = self.store.pending_jobs()
            except ApiError as exc:
                pending = []
                LOG.debug("Queue unavailable (%s)", type(exc).__name__)
            for sid in pending:
                if self._stop.is_set():
                    break
                try:
                    with self.store.claim(sid) as job:
                        if job is not None:
                            self._process(job)
                except (ApiError, OSError) as exc:
                    # A temporarily unavailable job must not block other sessions.
                    LOG.debug("Session %s unavailable (%s)", sid, type(exc).__name__)
            self._wake.wait(timeout=1)

    def _process(self, job):
        sid = job["session_id"]
        stage = "QUEUED"
        code = "WORKER_ERROR"
        message = "Не удалось запустить обработку."
        try:
            with tempfile.TemporaryDirectory(dir=self.store.work_dir(sid), prefix="attempt-") as directory:
                work = Path(directory)
                descriptor = work / "job.json"
                descriptor.write_text(json.dumps(job, default=str), encoding="utf-8")
                python = os.environ.get("VOICECLONE_WORKER_PYTHON") or sys.executable
                process = subprocess.Popen(
                    [python, "-m", "app.worker", str(self.store.path), str(self.store.media),
                     directory, str(os.getpid())],
                    cwd=PROJECT, start_new_session=True, stdin=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + STAGE_SECONDS
                try:
                    while True:
                        state = self.store.status(job["user_id"], sid)
                        if state["status"] != "RUNNING":
                            return
                        if stage != state["currentStep"]:
                            stage = state["currentStep"]
                            deadline = time.monotonic() + STAGE_SECONDS
                        if self._stop.is_set():
                            code, message = "PROCESSING_INTERRUPTED", "Сервер остановлен во время обработки."
                            break
                        if time.monotonic() >= deadline:
                            code, message = f"{stage}_TIMEOUT", "Истекло время обработки этапа."
                            break
                        if process.poll() is not None:
                            manifest = work / "result.json"
                            if process.returncode == 0 and manifest.is_file():
                                data = json.loads(manifest.read_text(encoding="utf-8"))
                                self.store.complete(sid, Path(data["video"]), Path(data["audio"]),
                                                    data["segments"])
                                return
                            code = f"{stage}_ERROR" if stage in FAILURES else "WORKER_ERROR"
                            message = FAILURES.get(stage, message)
                            break
                        self._wake.wait(timeout=0.3)
                        self._wake.clear()
                finally:
                    _stop_group(process)
        except ApiError:
            code, message = "STORAGE_UNAVAILABLE", "Не удалось сохранить результат обработки."
        except (OSError, ValueError, TypeError, KeyError) as exc:
            LOG.warning("Could not finish session %s (%s)", sid, type(exc).__name__)
        # Conditional UPDATE also covers a completion/cancellation concurrent with exit.
        self.store.fail(sid, stage, code, message)


class JobCancelled(Exception):
    pass


def _watch_parent(parent_pid):
    # A hard stop of the API must not leave ffmpeg or an ML process behind.
    while os.getppid() == parent_pid:
        time.sleep(1)
    if os.getpgrp() == os.getpid():
        os.killpg(os.getpid(), signal.SIGKILL)


def run_child(database, media, directory, parent_pid):
    threading.Thread(target=_watch_parent, args=(parent_pid,), daemon=True).start()
    from .pipeline import run_pipeline

    store = Store(database, media)
    job = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    for key in ("video", "voice", "artifact_path"):
        if job[key] is not None:
            job[key] = Path(job[key])
    sid = job["session_id"]
    stage = "QUEUED"

    def progress(step, percent):
        nonlocal stage
        stage = step
        if not store.progress(sid, step, percent):
            raise JobCancelled

    try:
        result = run_pipeline(job, directory, progress)
        (directory / "result.json").write_text(json.dumps(result, default=str), encoding="utf-8")
    except JobCancelled:
        pass
    except Exception as exc:
        # Provider exception strings may include secrets or transcript text.
        LOG.error("Session %s failed at %s (%s)", sid, stage, type(exc).__name__)
        code = "STORAGE_UNAVAILABLE" if isinstance(exc, ApiError) else f"{stage}_ERROR"
        store.fail(sid, stage, code, FAILURES.get(stage, "Не удалось обработать сессию."))


if __name__ == "__main__":
    run_child(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
