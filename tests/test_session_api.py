"""HTTP contract checks against real SQLite, files and a controllable job runner."""

import io
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import wave
from contextlib import closing
from email.message import Message
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from app import status_api
from app.media_tools import ffmpeg_binary
from app.http_uploads import CHUNK, RequestBody, VIDEO_LIMIT, _video_part


BASE = "/api/v1/sessions"
BOUNDARY = b"voiceclone-form"
FORM = {"Content-Type": "multipart/form-data; boundary=voiceclone-form"}
SETTINGS = {"sourceLanguage": "en", "targetLanguage": "ru", "preserveMusic": False,
            "embedSubtitles": True, "model": {"source": "BUILTIN_QWEN", "modelId": "qwen"}}


def video_form(video):
    return (b"--" + BOUNDARY + b'\r\nContent-Disposition: form-data; name="video"; filename="clip.mp4"'
            + b"\r\nContent-Type: video/mp4\r\n\r\n" + video + b"\r\n--" + BOUNDARY + b"--\r\n")


def voice_sample():
    file = io.BytesIO()
    with wave.open(file, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(b"\0\0" * 1600)
    return file.getvalue()


class SessionApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.ffmpeg = shutil.which(ffmpeg_binary())
        except FileNotFoundError:
            cls.ffmpeg = None
        if cls.ffmpeg:
            with tempfile.TemporaryDirectory() as tmp:
                video = Path(tmp) / "clip.mp4"
                subprocess.run([cls.ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                                "color=size=32x32:duration=0.2", "-c:v", "mpeg4", str(video)], check=True)
                cls.video = video.read_bytes()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        database = Path(temp.name) / "test.sqlite3"
        shutil.copyfile(status_api.DEFAULT_DATABASE, database)
        self.media = Path(temp.name) / "media"
        auth = status_api.Authenticator({"u1": "anna", "u2": "ilya"})
        with patch("app.status_api.JobRunner", autospec=True):
            self.server = status_api.make_server(database, auth, 0, self.media)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None, token="anna"):
        supplied = dict(headers or {})
        if token:
            supplied["Authorization"] = f"Bearer {token}"
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=6)) as client:
            client.request(method, BASE + path, body, supplied)
            response = client.getresponse()
            data = response.read()
            headers = dict(response.getheaders())
            if headers.get("Content-Type", "").startswith("application/json"):
                data = json.loads(data)
            return response.status, data, headers

    def test_history_auth_pagination_and_swagger_origin(self):
        self.assertEqual(self.request("GET", "", token=None)[0], 401)
        status, page, _ = self.request("GET", "?limit=1&offset=1")
        self.assertEqual((status, [item["sessionId"] for item in page["items"]]), (200, ["s2"]))
        self.assertEqual(self.request("GET", "?offset=" + "9" * 100)[:2], (200, {"items": []}))
        for query in ["?offset=-1", "?limit=101", "?limit=2&limit=1", "?limit=", "?offset=1.5"]:
            with self.subTest(query=query):
                self.assertEqual(self.request("GET", query)[0], 400)
        for origin, allowed in [("http://localhost:8080", True), ("http://example.test", False)]:
            headers = {"Origin": origin, "Access-Control-Request-Method": "PUT"}
            status, _, received = self.request("OPTIONS", "/s4/config", headers=headers, token=None)
            self.assertEqual(status, 204)
            self.assertEqual(received.get("Access-Control-Allow-Origin"), origin if allowed else None)
            status, _, received = self.request("GET", "/s4", headers=headers)
            self.assertEqual(received.get("Access-Control-Allow-Origin"), origin if allowed else None)

    def test_request_and_media_errors(self):
        self.assertEqual(self.request("POST", "", b"hello", {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("POST", "", b"bad form", FORM)[0], 400)
        self.assertEqual(self.request("POST", "", video_form(b"plain text"), FORM)[0], 422)
        self.assertEqual(self.request("POST", "", video_form(b"abc").replace(b"video/mp4", b"text/html"), FORM)[0], 415)
        self.assertEqual(self.request("POST", "", b"", {**FORM, "Content-Length": str(VIDEO_LIMIT * 2)})[0], 413)
        extra = video_form(b"abc").replace(b'--voiceclone-form--\r\n', b'--voiceclone-form\r\nextra')
        self.assertEqual(self.request("POST", "", extra, FORM)[0], 400)
        # Private session lookup takes precedence over decoding the request body.
        for action in ["config", "voice-sample", "execution", "cancellation"]:
            status, body, _ = self.request("PUT", "/s3/" + action, b"bad")
            self.assertEqual((status, body["code"]), (404, "SESSION_NOT_FOUND"))

    def test_downloads_owned_finished_session(self):
        self.assertEqual(self.request("GET", "/s1/result")[0], 503)
        # Legacy fixture only has a relative path. Supply the fixture file on disk.
        path = self.media / "media/u1/s1/final.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        file = b"one completed video"
        path.write_bytes(file)
        status, response, headers = self.request("GET", "/s1/result")
        self.assertEqual((status, response, headers.get("Content-Type")), (200, file, "video/mp4"))
        self.assertEqual(self.request("GET", "/s1/result", token="ilya")[0], 404)
        self.assertEqual(self.request("GET", "/s2/result")[1]["code"], "RESULT_UNAVAILABLE")
        self.assertEqual(self.request("GET", "/s4/result")[1]["code"], "RESULT_NOT_READY")

    def test_create_configure_start_cancel(self):
        if not self.ffmpeg:
            self.skipTest("Для проверки загрузки реального MP4 и WAV нужен FFmpeg.")
        status, created, headers = self.request("POST", "", video_form(self.video), FORM)
        self.assertEqual((status, created["status"]), (201, "CREATED"))
        sid = "/" + created["sessionId"]
        self.assertEqual(headers["Location"], BASE + sid)
        self.assertEqual(self.request("GET", sid)[1], created)
        self.assertEqual(self.request("PUT", sid + "/execution")[1]["code"], "INPUT_INCOMPLETE")
        self.assertEqual(self.request("GET", sid, token="ilya")[0], 404)
        self.assertEqual(self.request("PUT", sid + "/voice-sample", b"corrupt", {"Content-Type": "audio/wav"})[0], 422)
        self.assertEqual(self.request("PUT", sid + "/voice-sample", voice_sample(), {"Content-Type": "audio/wav"})[:2], (204, b""))
        js = {"Content-Type": "application/json"}
        self.assertEqual(self.request("PUT", sid + "/config", b"{", js)[0], 400)
        self.assertEqual(self.request("PUT", sid + "/config", b"{}", js)[0], 422)
        foreign = {**SETTINGS, "model": {"source": "EXTERNAL_API", "modelId": "m", "connectionId": "c1"}}
        self.assertEqual(self.request("PUT", sid + "/config", json.dumps(foreign), js)[0], 422)
        self.assertEqual(self.request("PUT", sid + "/config", json.dumps(SETTINGS), js)[0], 204)
        status, started, headers = self.request("PUT", sid + "/execution")
        self.assertEqual((status, started["status"], headers["Location"]), (202, "RUNNING", BASE + sid))
        self.assertEqual(self.request("PUT", sid + "/execution")[0], 200)
        self.assertEqual(self.request("PUT", sid + "/config", json.dumps(SETTINGS), js)[0], 409)
        self.assertEqual(self.request("PUT", sid + "/cancellation", token="ilya")[0], 404)
        self.assertEqual(self.request("PUT", sid + "/cancellation")[:2], (204, b""))
        self.assertEqual(self.request("PUT", sid + "/cancellation")[0], 409)
        self.assertEqual(self.request("PUT", sid + "/execution")[1]["status"], "CANCELLED")
        self.assertEqual(self.request("GET", sid + "/result")[1]["code"], "RESULT_UNAVAILABLE")


class MultipartStreamingTest(unittest.TestCase):
    def test_delimiters_on_chunk_boundaries(self):
        marker = b"\r\n--" + BOUNDARY
        for shift in range(-len(marker), 5):
            with self.subTest(shift=shift):
                binary = b"x" * (CHUNK + shift) + marker + b"_inside_binary" + b"\0" * CHUNK
                full = binary + marker + b"--\r\n"
                headers = Message()
                headers["Content-Length"] = str(len(full))
                output = io.BytesIO()
                _video_part(RequestBody(io.BytesIO(full), headers, VIDEO_LIMIT), marker, output)
                self.assertEqual(output.getvalue(), binary)
