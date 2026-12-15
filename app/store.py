"""Owned sessions and immutable media objects for the local SQLite service."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .errors import ApiError


SNAPSHOT = """SELECT session_id AS sessionId, status, progress,
                     current_step AS currentStep, error_code AS errorCode
                FROM processing_sessions WHERE user_id = ? AND session_id = ?"""
NOW = "max(updated_at, strftime('%Y-%m-%dT%H:%M:%SZ','now'))"
JOB_COLUMN = "worker_claimed INTEGER CHECK (worker_claimed IN (0, 1))"


def _unavailable():
    return ApiError(503, "STORAGE_UNAVAILABLE", "Хранилище временно недоступно.")


def _invalid_config():
    return ApiError(422, "INVALID_CONFIG", "Проверьте языки, параметры и доступность модели.")


def _snapshot(db, user, sid, *, editable=False):
    row = db.execute(SNAPSHOT, (user, sid)).fetchone()
    if row is None:
        raise ApiError(404, "SESSION_NOT_FOUND", "Сессия не найдена.")
    if editable and row["status"] != "CREATED":
        raise ApiError(409, "EDITING_NOT_ALLOWED", "Изменения доступны до запуска обработки.")
    return dict(row)


def _validate_config(config):
    if not isinstance(config, dict) or config.keys() != {
        "sourceLanguage", "targetLanguage", "preserveMusic", "embedSubtitles", "model"
    }:
        raise _invalid_config()
    if config["sourceLanguage"] != "en" or config["targetLanguage"] != "ru":
        raise _invalid_config()
    if any(type(config[key]) is not bool for key in ("preserveMusic", "embedSubtitles")):
        raise _invalid_config()
    model = config["model"]
    if not isinstance(model, dict) or not isinstance(model.get("source"), str):
        raise _invalid_config()
    shapes = {
        "BUILTIN_QWEN": {"source", "modelId"},
        "UPLOADED": {"source", "modelId", "artifactId"},
        "EXTERNAL_API": {"source", "modelId", "connectionId"},
    }
    if model.keys() != shapes.get(model["source"]):
        raise _invalid_config()
    if any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in model.values()):
        raise _invalid_config()
    # JSON escapes may encode a lone surrogate, which SQLite cannot encode as UTF-8.
    try:
        for value in model.values():
            value.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid_config() from None
    return model


def _has_job_column(db):
    return any(row["name"] == "worker_claimed"
               for row in db.execute("PRAGMA table_info(processing_sessions)"))


def _remove_unreferenced(path):
    # A committed DB record always wins over a best-effort orphan cleanup.
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class Store:
    def __init__(self, path: Path, media: Path):
        self.path = Path(path).resolve()
        self.media = Path(media).resolve()

    @contextmanager
    def _db(self, *, write=False):
        mode = "rw" if write else "ro"
        try:
            uri = f"{self.path.as_uri()}?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        except (sqlite3.Error, OSError) as exc:
            raise _unavailable() from exc

    def _path(self, uri):
        path = (self.media / uri).resolve()
        if Path(uri).is_absolute() or not path.is_relative_to(self.media):
            raise _unavailable()
        return path

    def _copy_media(self, source, suffix, cleanup):
        # The file is complete before a short transaction publishes its URI.
        uri = f"objects/{uuid4().hex}{suffix}"
        path = self._path(uri)
        temporary = path.with_suffix(".part")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as reader, temporary.open("xb") as writer:
                cleanup.callback(_remove_unreferenced, temporary)
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
            temporary.replace(path)
            cleanup.callback(_remove_unreferenced, path)
        except OSError as exc:
            raise _unavailable() from exc
        return uri

    def create(self, user: str, video: Path) -> dict:
        sid = uuid4().hex
        with ExitStack() as cleanup:
            uri = self._copy_media(video, ".mp4", cleanup)
            with self._db(write=True) as db:
                db.execute("INSERT INTO processing_sessions(session_id, user_id) VALUES (?,?)",
                           (sid, user))
                db.execute("INSERT INTO media_files VALUES (?,?,'ORIGINAL_VIDEO',?)",
                           (uuid4().hex, sid, uri))
                snapshot = _snapshot(db, user, sid)
            cleanup.pop_all()
        return snapshot

    def history(self, user: str, limit: int, offset: int) -> dict:
        if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 100 or offset < 0:
            raise ApiError(400, "BAD_REQUEST", "Проверьте параметры страницы.")
        with self._db() as db:
            rows = db.execute("""
                SELECT s.session_id AS sessionId, s.status, s.progress,
                       s.created_at AS createdAt, c.model_source AS modelSource
                  FROM processing_sessions s
                  LEFT JOIN translation_configs c ON c.session_id = s.session_id
                 WHERE s.user_id = ? ORDER BY s.created_at DESC, s.session_id ASC
                 LIMIT ? OFFSET ?""", (user, limit, min(offset, 2**63 - 1)))
            return {"items": [dict(row) for row in rows]}

    def status(self, user: str, sid: str) -> dict:
        with self._db() as db:
            return _snapshot(db, user, sid)

    def save_voice(self, user: str, sid: str, voice: Path):
        with self._db() as db:
            _snapshot(db, user, sid, editable=True)
        with ExitStack() as cleanup:
            uri = self._copy_media(voice, ".wav", cleanup)
            with self._db(write=True) as db:
                _snapshot(db, user, sid, editable=True)
                old = db.execute("SELECT reference_audio_uri FROM voice_profiles WHERE session_id=?",
                                 (sid,)).fetchone()
                db.execute("""INSERT INTO voice_profiles (profile_id,session_id,reference_audio_uri)
                              VALUES (?,?,?) ON CONFLICT(session_id) DO UPDATE
                              SET reference_audio_uri=excluded.reference_audio_uri""",
                           (uuid4().hex, sid, uri))
            cleanup.pop_all()
        if old and Path(old[0]).parent == Path("objects"):
            _remove_unreferenced(self._path(old[0]))

    def save_config(self, user: str, sid: str, config: dict):
        with self._db(write=True) as db:
            _snapshot(db, user, sid, editable=True)
            model = _validate_config(config)
            if model["source"] == "UPLOADED":
                ref = db.execute("SELECT 1 FROM model_artifacts WHERE owner_id=? AND artifact_id=?",
                                 (user, model["artifactId"])).fetchone()
                if ref is None:
                    raise _invalid_config()
            if model["source"] == "EXTERNAL_API":
                ref = db.execute("SELECT 1 FROM api_connections WHERE owner_id=? AND connection_id=?",
                                 (user, model["connectionId"])).fetchone()
                if ref is None:
                    raise _invalid_config()
            db.execute("""
                INSERT INTO translation_configs(session_id,owner_id,source_language,target_language,
                        preserve_music,embed_subtitles,model_source,model_id,artifact_id,connection_id)
                 VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET
                        source_language=excluded.source_language,target_language=excluded.target_language,
                        preserve_music=excluded.preserve_music,embed_subtitles=excluded.embed_subtitles,
                        model_source=excluded.model_source,model_id=excluded.model_id,
                        artifact_id=excluded.artifact_id,connection_id=excluded.connection_id""",
                (sid, user, config["sourceLanguage"], config["targetLanguage"], config["preserveMusic"],
                 config["embedSubtitles"], model["source"], model["modelId"],
                 model.get("artifactId"), model.get("connectionId")))

    def start(self, user: str, sid: str) -> tuple[int, dict]:
        with self._db(write=True) as db:
            snapshot = _snapshot(db, user, sid)
            if snapshot["status"] != "CREATED":
                return 200, snapshot
            ready = db.execute("""
                SELECT m.storage_uri,v.reference_audio_uri FROM translation_configs c
                  JOIN voice_profiles v USING(session_id)
                  JOIN media_files m USING(session_id)
                 WHERE c.session_id=? AND m.file_role='ORIGINAL_VIDEO'""", (sid,)).fetchone()
            if ready is None:
                raise ApiError(409, "INPUT_INCOMPLETE", "Добавьте видео, образец голоса и настройки.")
            if not all(self._path(uri).is_file() for uri in ready):
                raise _unavailable()
            # Upgrade an existing database in the same transaction as the first job.
            if not _has_job_column(db):
                db.execute(f"ALTER TABLE processing_sessions ADD COLUMN {JOB_COLUMN}")
            db.execute(f"""UPDATE processing_sessions SET status='RUNNING', current_step='QUEUED',
                           worker_claimed=0, updated_at={NOW} WHERE session_id=?""", (sid,))
            return 202, _snapshot(db, user, sid)

    def cancel(self, user: str, sid: str):
        with self._db(write=True) as db:
            snapshot = _snapshot(db, user, sid)
            if snapshot["status"] != "RUNNING":
                raise ApiError(409, "CANCELLATION_REJECTED", "Отмена доступна во время выполнения.")
            db.execute(f"UPDATE processing_sessions SET status='CANCELLED', updated_at={NOW} WHERE session_id=?",
                       (sid,))

    def result(self, user: str, sid: str) -> Path:
        with self._db() as db:
            status = _snapshot(db, user, sid)["status"]
            if status in ("CREATED", "RUNNING"):
                raise ApiError(409, "RESULT_NOT_READY", "Результат ещё не готов.")
            if status != "COMPLETED":
                raise ApiError(409, "RESULT_UNAVAILABLE", "У этой сессии нет итогового видео.")
            row = db.execute("""SELECT storage_uri FROM media_files
                                WHERE session_id=? AND file_role='FINAL_VIDEO'""", (sid,)).fetchone()
            if row is None:
                raise _unavailable()
            path = self._path(row[0])
            if not path.is_file():
                raise _unavailable()
            return path

    def pending_jobs(self) -> list[str]:
        with self._db() as db:
            if not _has_job_column(db):
                return []
            rows = db.execute("""SELECT session_id FROM processing_sessions
                                  WHERE status='RUNNING' AND worker_claimed IS NOT NULL
                                  ORDER BY created_at,session_id""")
            return [row[0] for row in rows]

    def running(self, sid: str) -> bool:
        with self._db() as db:
            return db.execute("""SELECT 1 FROM processing_sessions
                                 WHERE session_id=? AND status='RUNNING'""", (sid,)).fetchone() is not None

    def work_dir(self, sid: str) -> Path:
        return self.media / ".job-work" / hashlib.sha256(sid.encode()).hexdigest()

    @contextmanager
    def claim(self, sid: str):
        """Hold the lock for the whole processing attempt."""
        locks = self.media / ".job-locks"
        try:
            locks.mkdir(parents=True, exist_ok=True)
            lock = (locks / hashlib.sha256(sid.encode()).hexdigest()).open("a+b")
        except OSError as exc:
            raise _unavailable() from exc
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield None
                return
            work = self.work_dir(sid)
            # Only the lock holder removes a previous attempt. An API crash can
            # leave both an in-flight DB claim and gigabytes of temporary audio.
            if work.exists():
                shutil.rmtree(work)
            work.mkdir(parents=True)
            try:
                yield self._claim_locked(sid)
            finally:
                shutil.rmtree(work, ignore_errors=True)

    def _claim_locked(self, sid):
        with self._db(write=True) as db:
            if not _has_job_column(db):
                return None
            row = db.execute("""
                SELECT s.user_id,s.worker_claimed,s.current_step,m.storage_uri,v.reference_audio_uri,
                       c.source_language,c.target_language,c.preserve_music,c.embed_subtitles,
                       c.model_source,c.model_id,c.artifact_id,c.connection_id,
                       a.storage_uri AS artifact_uri,x.secret_ref
                  FROM processing_sessions s
                  JOIN media_files m ON m.session_id=s.session_id AND m.file_role='ORIGINAL_VIDEO'
                  JOIN voice_profiles v ON v.session_id=s.session_id
                  JOIN translation_configs c ON c.session_id=s.session_id
                  LEFT JOIN model_artifacts a ON a.artifact_id=c.artifact_id AND a.owner_id=s.user_id
                  LEFT JOIN api_connections x ON x.connection_id=c.connection_id AND x.owner_id=s.user_id
                 WHERE s.session_id=? AND s.status='RUNNING' AND s.worker_claimed IS NOT NULL""",
                             (sid,)).fetchone()
            if row is None:
                return None
            if row["worker_claimed"]:
                # The lock is free but an attempt already started: external calls may
                # have completed. Record the interruption without replaying that attempt.
                self._mark_failed(db, sid, row["current_step"], "PROCESSING_INTERRUPTED",
                                  "Предыдущее выполнение прервалось.")
                return None
            db.execute("UPDATE processing_sessions SET worker_claimed=1 WHERE session_id=?", (sid,))
            model = {"source": row["model_source"], "modelId": row["model_id"]}
            if row["artifact_id"] is not None:
                model["artifactId"] = row["artifact_id"]
            if row["connection_id"] is not None:
                model["connectionId"] = row["connection_id"]
            config = {"sourceLanguage": row["source_language"], "targetLanguage": row["target_language"],
                      "preserveMusic": bool(row["preserve_music"]), "embedSubtitles": bool(row["embed_subtitles"]),
                      "model": model}
            return {
                "session_id": sid,
                "user_id": row["user_id"],
                "video": self._path(row["storage_uri"]),
                "voice": self._path(row["reference_audio_uri"]),
                "config": config,
                "artifact_path": self._path(row["artifact_uri"]) if row["artifact_uri"] else None,
                "secret_ref": row["secret_ref"],
            }

    def progress(self, sid: str, stage: str, percent: float) -> bool:
        with self._db(write=True) as db:
            row = db.execute(f"""UPDATE processing_sessions SET current_step=?,
                                 progress=max(progress, ?), updated_at={NOW}
                                 WHERE session_id=? AND status='RUNNING'""", (stage, percent, sid))
            return row.rowcount == 1

    @staticmethod
    def _mark_failed(db, sid, stage, code, safe_message):
        row = db.execute(f"""UPDATE processing_sessions SET status='FAILED', current_step=?,
                             error_code=?, updated_at={NOW} WHERE session_id=? AND status='RUNNING'""",
                         (stage, code, sid))
        if row.rowcount == 0:
            return False
        db.execute("""INSERT INTO error_logs (error_id,session_id,occurred_at,error_code,stage,safe_message)
                      SELECT ?,session_id,updated_at,?,?,? FROM processing_sessions WHERE session_id=?""",
                   (uuid4().hex, code, stage, safe_message, sid))
        return True

    def fail(self, sid: str, stage: str, code: str, safe_message: str) -> bool:
        with self._db(write=True) as db:
            return self._mark_failed(db, sid, stage, code, safe_message)

    def complete(self, sid: str, video: Path, audio: Path | None = None, segments=()) -> bool:
        if not self.running(sid):
            return False
        with ExitStack() as cleanup:
            files = [("FINAL_VIDEO", self._copy_media(video, ".mp4", cleanup))]
            if audio is not None:
                files.append(("GENERATED_AUDIO", self._copy_media(audio, ".wav", cleanup)))
            with self._db(write=True) as db:
                row = db.execute(f"""UPDATE processing_sessions SET status='COMPLETED', progress=100,
                                     current_step='DONE', updated_at={NOW}
                                     WHERE session_id=? AND status='RUNNING'""", (sid,))
                if row.rowcount == 0:
                    return False
                db.executemany("INSERT INTO media_files VALUES (?,?,?,?)",
                               ((uuid4().hex, sid, role, uri) for role, uri in files))
                if segments:
                    tid = uuid4().hex
                    db.execute("INSERT INTO transcripts VALUES (?,?)", (tid, sid))
                    db.executemany("""INSERT INTO text_segments
                                      (segment_id,transcript_id,start_ms,end_ms,original_text,translated_text)
                                      VALUES (?,?,?,?,?,?)""",
                                   ((uuid4().hex, tid, seg["start_ms"], seg["end_ms"],
                                     seg["original_text"], seg["translated_text"]) for seg in segments))
            cleanup.pop_all()
        return True
