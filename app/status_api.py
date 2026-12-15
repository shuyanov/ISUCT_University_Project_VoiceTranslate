"""Локальный HTTP API VoiceClone Translate (Python 3.10+)."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Protocol
from urllib.parse import parse_qs, quote, unquote

from .errors import ApiError
from .http_uploads import bad_request, read_config, read_video, read_voice
from .store import Store
from .worker import JobRunner


PROJECT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE = PROJECT / "database" / "voiceclone.sqlite3"
SWAGGER_ORIGINS = {"http://localhost:8080", "http://127.0.0.1:8080"}
SESSIONS = "/api/v1/sessions"
RESOURCE = re.compile(r"/api/v1/sessions/([^/]+)(?:/(voice-sample|config|execution|cancellation|result))?")


class Authenticator:
    def __init__(self, user_tokens: dict[str, str]):
        if not isinstance(user_tokens, dict) or not user_tokens:
            raise ValueError("Нужен хотя бы один пользователь.")
        for user, token in user_tokens.items():
            if not isinstance(user, str) or not user.strip():
                raise ValueError("Нужен непустой идентификатор пользователя.")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
                raise ValueError("Нужен непустой Bearer-токен из допустимых ASCII-символов.")
        if len(set(user_tokens.values())) != len(user_tokens):
            raise ValueError("Каждому пользователю нужен отдельный токен.")
        self.tokens = dict(user_tokens)

    def authenticate(self, authorization: str) -> str | None:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.isascii():
            return None
        for user, known_token in self.tokens.items():
            if hmac.compare_digest(known_token, token):
                return user
        return None


class ISessionRepository(Protocol):
    def findForUser(self, user_id: str, session_id: str) -> dict | None: ...


class StorageUnavailable(Exception):
    pass


class SqliteSessionRepository(Store):
    """Keep the status scenario's repository port over the shared data store."""

    def __init__(self, path: Path, media_dir: Path | None = None):
        super().__init__(path, media_dir or path.parent / "media")

    def findForUser(self, user_id: str, session_id: str) -> dict | None:
        try:
            return self.status(user_id, session_id)
        except ApiError as exc:
            if exc.status == 404:
                return None
            if exc.status == 503:
                raise StorageUnavailable from exc
            raise


class ProcessingService:
    def __init__(self, repository: ISessionRepository):
        self.repository = repository

    def getStatus(self, user_id: str, session_id: str) -> dict | None:
        return self.repository.findForUser(user_id, session_id)


class TranslationController:
    def __init__(self, auth: Authenticator, service: ProcessingService):
        self.auth = auth
        self.service = service

    def require_user(self, authorization: str) -> str:
        user = self.auth.authenticate(authorization)
        if user is None:
            raise ApiError(401, "UNAUTHORIZED", "Требуется действительный Bearer-токен.")
        return user

    def getStatus(self, authorization: str, session_id: str) -> dict:
        user = self.require_user(authorization)
        try:
            snapshot = self.service.getStatus(user, session_id)
        except StorageUnavailable:
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Хранилище временно недоступно.") from None
        if snapshot is None:
            raise ApiError(404, "SESSION_NOT_FOUND", "Сессия не найдена.")
        return snapshot


def pagination(query: str) -> tuple[int, int]:
    try:
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        values = []
        for key, default in (("limit", "20"), ("offset", "0")):
            strings = params.pop(key, [default])
            if len(strings) != 1 or not re.fullmatch(r"[0-9]+", strings[0]):
                raise ValueError
            digits = strings[0].lstrip("0") or "0"
            # Every larger offset also yields an empty page in SQLite.
            value = int(digits) if len(digits) <= 19 else 2**63 - 1
            if key == "limit" and not 1 <= value <= 100:
                raise ValueError
            values.append(value)
        if params:
            raise ValueError
    except ValueError:
        raise bad_request("Проверьте параметры limit и offset.") from None
    return values[0], values[1]


class StatusHandler(BaseHTTPRequestHandler):
    server: SessionServer
    timeout = 60

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Origin")
        origin = self.headers.get("Origin")
        if origin in SWAGGER_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Expose-Headers", "Location, WWW-Authenticate")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        if self.headers.get("Origin") in SWAGGER_ORIGINS:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def _serve(self):
        try:
            self.dispatch()
        except ApiError as exc:
            self.send_json(exc.status, {"code": exc.code, "message": str(exc)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except OSError:
            self.send_json(503, {"code": "STORAGE_UNAVAILABLE", "message": "Хранилище временно недоступно."})

    do_GET = do_POST = do_PUT = _serve

    def dispatch(self) -> None:
        store = self.server.store
        path, _, query = self.path.partition("?")
        match = RESOURCE.fullmatch(path)
        authorization = self.headers.get("Authorization", "")
        if self.command == "GET" and match and match[2] is None:
            self.send_json(200, self.server.controller.getStatus(authorization, unquote(match[1])))
            return
        user = self.server.controller.require_user(authorization)
        if path == SESSIONS:
            if self.command == "GET":
                self.send_json(200, store.history(user, *pagination(query)))
                return
            if self.command == "POST":
                with TemporaryDirectory(prefix="voiceclone-upload-") as directory:
                    video = Path(directory) / "video.mp4"
                    read_video(self.rfile, self.headers, video)
                    snapshot = store.create(user, video)
                self.send_json(201, snapshot, location=SESSIONS + "/" + quote(snapshot["sessionId"], safe=""))
                return

        if match is None:
            raise ApiError(404, "ROUTE_NOT_FOUND", "Маршрут не найден.")
        sid, action = unquote(match[1]), match[2]
        if self.command == "GET" and action == "result":
            self.send_video(store.result(user, sid))
        elif self.command == "PUT" and action in {"voice-sample", "config"}:
            # Reject a foreign or inactive session before decoding a large upload.
            # The store checks again inside the write transaction to prevent races.
            if store.status(user, sid)["status"] != "CREATED":
                raise ApiError(409, "EDITING_NOT_ALLOWED", "Изменения доступны до запуска обработки.")
            if action == "voice-sample":
                with TemporaryDirectory(prefix="voiceclone-upload-") as directory:
                    voice = Path(directory) / "voice.wav"
                    read_voice(self.rfile, self.headers, voice)
                    store.save_voice(user, sid, voice)
            else:
                store.save_config(user, sid, read_config(self.rfile, self.headers))
            self.send_empty()
        elif self.command == "PUT" and action == "execution":
            status, snapshot = store.start(user, sid)
            self.server.runner.wake()
            location = SESSIONS + "/" + quote(sid, safe="") if status == 202 else None
            self.send_json(status, snapshot, location=location)
        elif self.command == "PUT" and action == "cancellation":
            store.cancel(user, sid)
            self.server.runner.wake()
            self.send_empty()
        else:
            raise ApiError(404, "ROUTE_NOT_FOUND", "Маршрут не найден.")

    def send_empty(self):
        self.send_response(204)
        self.end_headers()

    def send_json(self, status: int, payload: dict, *, location: str | None = None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if location is not None:
            self.send_header("Location", location)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_video(self, path: Path):
        with path.open("rb") as source:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
            self.end_headers()
            try:
                shutil.copyfileobj(source, self.wfile, length=128 * 1024)
            except OSError:
                # Headers are committed. A partial transfer becomes visible through Content-Length.
                self.close_connection = True


class SessionServer(ThreadingHTTPServer):
    def __init__(self, port: int, auth: Authenticator, store: SqliteSessionRepository):
        self.controller = TranslationController(auth, ProcessingService(store))
        self.store = store
        self.runner = None
        super().__init__(("127.0.0.1", port), StatusHandler)
        try:
            self.runner = JobRunner(store)
        except BaseException:
            self.server_close()
            raise

    def server_close(self):
        super().server_close()
        if self.runner is not None:
            self.runner.close()
            self.runner = None


def make_server(path: Path, auth: Authenticator, port: int, media_dir: Path | None = None) -> SessionServer:
    return SessionServer(port, auth, SqliteSessionRepository(path, media_dir))


def runtime_database() -> Path:
    database = PROJECT / ".runtime" / "voiceclone.sqlite3"
    if database.exists():
        return database
    database.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=database.parent, suffix=".sqlite3") as temp:
        with closing(sqlite3.connect(DEFAULT_DATABASE.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(temp.name)) as destination:
                source.backup(destination)
        try:
            os.link(temp.name, database)
        except FileExistsError:
            pass  # Another server finished initialization first.
    return database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, help="Файл SQLite (по умолчанию .runtime/voiceclone.sqlite3).")
    parser.add_argument("--media-dir", type=Path, help="Каталог медиафайлов (по умолчанию media рядом с БД).")
    args = parser.parse_args()
    try:
        auth = Authenticator(json.loads(os.environ.get("VOICECLONE_TOKENS", "{}")))
    except ValueError as exc:
        parser.error(f"Проверьте VOICECLONE_TOKENS. {exc}")
    with make_server(args.database or runtime_database(), auth, args.port, args.media_dir) as server:
        print(f"VoiceClone Translate · http://127.0.0.1:{server.server_port}/api/v1", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
