"""Проверка ВИ с настоящим HTTP-клиентом и SQLite. Использует временную копию БД."""

import io
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from app import status_api, watch_status


class StatusScenarioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.database = Path(temp.name) / "copy.sqlite3"
        shutil.copyfile(status_api.DEFAULT_DATABASE, cls.database)
        auth = status_api.Authenticator({"u1": "demo-one", "u2": "demo-two"})
        cls.server = status_api.make_server(cls.database, auth, 0)
        worker = threading.Thread(target=cls.server.serve_forever, daemon=True)
        worker.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(worker.join)
        cls.addClassCleanup(cls.server.shutdown)

    def get(self, session_id, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", f"/api/v1/sessions/{session_id}", headers=headers)
            response = client.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return response.status, dict(response.getheaders()), json.load(response)

    def test_current_snapshot(self):
        status, _, body = self.get("s4", "demo-one")
        self.assertEqual(status, 200)
        self.assertEqual(body, dict(sessionId="s4", status="RUNNING", progress=20,
                                    currentStep="RECOGNITION", errorCode=None))

    def test_terminal_snapshots(self):
        for sid, token, state, error in [
            ("s1", "demo-one", "COMPLETED", None),
            ("s2", "demo-one", "FAILED", "SYNTHESIS_ERROR"),
            ("s3", "demo-two", "CANCELLED", None),
        ]:
            with self.subTest(session=sid):
                status, _, body = self.get(sid, token)
                self.assertEqual((status, body["status"], body["errorCode"]), (200, state, error))

    def test_authentication(self):
        for token in (None, "unknown"):
            with self.subTest(token=token):
                status, headers, body = self.get("s4", token)
                self.assertEqual((status, body["code"]), (401, "UNAUTHORIZED"))
                self.assertEqual(headers["WWW-Authenticate"], "Bearer")

    def test_ownership(self):
        foreign_status, _, foreign_body = self.get("s3", "demo-one")
        missing_status, _, missing_body = self.get("absent", "demo-one")
        self.assertEqual((foreign_status, missing_status), (404, 404))
        self.assertEqual(foreign_body, missing_body)
        self.assertEqual(foreign_body["code"], "SESSION_NOT_FOUND")

    def test_unavailable_storage(self):
        offline = self.database.with_suffix(".offline")
        self.database.rename(offline)
        try:
            status, _, body = self.get("s4", "demo-one")
            self.assertEqual((status, body["code"]), (503, "STORAGE_UNAVAILABLE"))
            self.assertFalse(self.database.exists())
        finally:
            offline.rename(self.database)

    def test_client_recovers_after_storage_returns(self):
        offline = self.database.with_suffix(".offline")
        self.database.rename(offline)
        try:
            with patch.object(watch_status.time, "sleep", side_effect=lambda _: offline.rename(self.database)) as pause:
                with redirect_stdout(io.StringIO()):
                    code = watch_status.watch("s4", "demo-one", self.server.server_port, once=True)
            self.assertEqual(code, 0)
            pause.assert_called_once_with(1)
        finally:
            if offline.exists():
                offline.rename(self.database)

    def test_poll_until_terminal(self):
        # Только в копии БД моделируем отмену другой операцией между двумя GET.
        def cancel(_interval):
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("""UPDATE processing_sessions SET status='CANCELLED',
                              updated_at='2026-11-10T10:02:00Z' WHERE session_id='s4'""")

        buffer = io.StringIO()
        try:
            with patch.object(watch_status.time, "sleep", side_effect=cancel) as pause, redirect_stdout(buffer):
                code = watch_status.watch("s4", "demo-one", self.server.server_port)
            self.assertEqual(code, 0)
            pause.assert_called_once_with(2)
            first, last = buffer.getvalue().splitlines()
            self.assertIn("Идёт обработка", first)
            self.assertIn("Обработка отменена", last)
        finally:
            shutil.copyfile(status_api.DEFAULT_DATABASE, self.database)


if __name__ == "__main__":
    unittest.main(verbosity=2)
