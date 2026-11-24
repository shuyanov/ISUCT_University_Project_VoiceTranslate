"""Учебный HTTP-адаптер для ВИ «Отслеживать обработку» (Python 3.10+)."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote


PROJECT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE = PROJECT / "database" / "voiceclone.sqlite3"


class ISessionRepository(Protocol):
    def findForUser(self, user_id: str, session_id: str) -> dict | None: ...


class StorageUnavailable(Exception):
    pass


class SqliteSessionRepository:
    def __init__(self, path: Path):
        self.uri = path.resolve().as_uri() + "?mode=ro"

    def findForUser(self, user_id: str, session_id: str) -> dict | None:
        try:
            with closing(sqlite3.connect(self.uri, uri=True, timeout=1.0)) as db:
                db.row_factory = sqlite3.Row
                row = db.execute(
                    """SELECT session_id AS sessionId, status, progress,
                              current_step AS currentStep, error_code AS errorCode
                         FROM processing_sessions
                        WHERE user_id = ? AND session_id = ?""",
                    (user_id, session_id),
                ).fetchone()
        except sqlite3.Error as exc:
            raise StorageUnavailable from exc
        return dict(row) if row is not None else None


class ProcessingService:
    def __init__(self, repository: ISessionRepository):
        self.repository = repository

    def getStatus(self, user_id: str, session_id: str) -> dict | None:
        return self.repository.findForUser(user_id, session_id)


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


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class TranslationController:
    def __init__(self, auth: Authenticator, service: ProcessingService):
        self.auth = auth
        self.service = service

    def getStatus(self, authorization: str, session_id: str) -> dict:
        user_id = self.auth.authenticate(authorization)
        if user_id is None:
            raise ApiError(401, "UNAUTHORIZED", "Требуется действительный Bearer-токен.")
        try:
            snapshot = self.service.getStatus(user_id, session_id)
        except StorageUnavailable:
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Хранилище временно недоступно.") from None
        if snapshot is None:
            raise ApiError(404, "SESSION_NOT_FOUND", "Сессия не найдена.")
        return snapshot


class StatusHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, controller: TranslationController, **kwargs):
        self.controller = controller
        super().__init__(*args, **kwargs)

    def do_GET(self):
        path = self.path.partition("?")[0]
        match = re.fullmatch(r"/api/v1/sessions/([^/]+)", path)
        try:
            if match is None:
                raise ApiError(404, "ROUTE_NOT_FOUND", "Маршрут не найден.")
            snapshot = self.controller.getStatus(
                self.headers.get("Authorization", ""), unquote(match[1])
            )
        except ApiError as exc:
            self.send_json(exc.status, {"code": exc.code, "message": str(exc)})
        else:
            self.send_json(200, snapshot)

    def send_json(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def make_server(path: Path, auth: Authenticator, port: int) -> ThreadingHTTPServer:
    service = ProcessingService(SqliteSessionRepository(path))
    handler = partial(StatusHandler, controller=TranslationController(auth, service))
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    args = parser.parse_args()
    try:
        auth = Authenticator(json.loads(os.environ.get("VOICECLONE_TOKENS", "{}")))
    except ValueError as exc:
        parser.error(f"Проверьте VOICECLONE_TOKENS. {exc}")
    with make_server(args.database, auth, args.port) as server:
        print(f"VoiceClone Translate · http://127.0.0.1:{server.server_port}/api/v1", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
