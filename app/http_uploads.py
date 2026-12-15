"""Bounded HTTP request bodies and media validation for the local API."""

from __future__ import annotations

import json
import re
import subprocess
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path

from .errors import ApiError
from .media_tools import ffmpeg_binary


VIDEO_LIMIT = 512 * 1024 * 1024
VOICE_LIMIT = 64 * 1024 * 1024
CONFIG_LIMIT = 64 * 1024
HEADER_LIMIT = 16 * 1024
CHUNK = 128 * 1024


def bad_request(message: str) -> ApiError:
    return ApiError(400, "BAD_REQUEST", message)


def require_type(headers, expected: str) -> None:
    if headers.get_content_type() != expected:
        raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", f"Ожидается {expected}.")


class RequestBody:
    def __init__(self, stream, headers, max_length: int):
        lengths = headers.get_all("Content-Length", [])
        if (headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,19}", lengths[0])):
            raise bad_request("Укажите длину тела запроса в Content-Length.")
        self.remaining = int(lengths[0])
        if self.remaining > max_length:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Тело запроса слишком велико.")
        self.stream = stream

    def read(self, count: int, *, line: bool = False) -> bytes:
        if not self.remaining:
            return b""
        size = min(count, self.remaining)
        data = self.stream.readline(size) if line else self.stream.read(size)
        if not data:
            raise bad_request("Получено неполное тело запроса.")
        self.remaining -= len(data)
        return data


def read_config(stream, headers) -> dict:
    require_type(headers, "application/json")
    body = RequestBody(stream, headers, CONFIG_LIMIT)
    try:
        return json.loads(body.read(CONFIG_LIMIT).decode("utf-8"))
    except (ValueError, RecursionError):
        raise bad_request("Ожидается корректный JSON в кодировке UTF-8.") from None


def validate_media(path: Path, kind: str) -> None:
    # Check the container first, then let the same decoder as the worker read
    # the first video frame or audio samples. Never probe arbitrary URLs.
    with path.open("rb") as source:
        signature = source.read(12)
    is_video = kind == "video"
    if is_video:
        valid = signature[4:8] == b"ftyp"
    else:
        valid = signature[:4] in (b"RIFF", b"RF64", b"RIFX") and signature[8:12] == b"WAVE"
    error = ApiError(422, "INVALID_MEDIA", "Медиафайл не удалось прочитать.")
    if not valid:
        raise error

    stream_type = "v" if is_video else "a"
    options = ["-nostdin", "-v", "error",
               "-xerror", "-protocol_whitelist", "file", "-f", "mov" if is_video else "wav",
               *(["-enable_drefs", "0", "-use_absolute_path", "0"] if is_video else []),
               "-i", str(path), "-map", f"0:{stream_type}:0", f"-frames:{stream_type}", "1",
               "-abort_on", "empty_output", "-f", "null", "-"]
    try:
        result = subprocess.run([ffmpeg_binary(), *options], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=30, check=False)
    except OSError:
        raise ApiError(503, "MEDIA_TOOL_UNAVAILABLE", "Не удалось запустить FFmpeg.") from None
    except subprocess.TimeoutExpired:
        raise error from None
    if result.returncode:
        raise error


def read_voice(stream, headers, path: Path) -> None:
    require_type(headers, "audio/wav")
    body = RequestBody(stream, headers, VOICE_LIMIT)
    with path.open("wb") as output:
        while body.remaining:
            output.write(body.read(CHUNK))
    validate_media(path, "voice")


def _video_part(body: RequestBody, marker: bytes, output) -> None:
    # Retain a possible delimiter prefix between reads. An embedded prefix
    # followed by ordinary binary data is part of the video.
    tail = b""
    while body.remaining:
        block = tail + body.read(CHUNK)
        search_from = 0
        while (at := block.find(marker, search_from)) >= 0:
            suffix = block[at + len(marker):at + len(marker) + 4]
            if len(suffix) < 4 and body.remaining:
                break
            if suffix.startswith(b"\r\n"):
                raise bad_request("Форма должна содержать только одно поле video.")
            if suffix == b"--\r\n" or (suffix == b"--" and not body.remaining):
                output.write(block[:at])
                return
            search_from = at + len(marker)
        keep = len(marker) + 4
        output.write(block[:-keep])
        tail = block[-keep:]
    raise bad_request("В multipart отсутствует завершающая граница.")


def read_video(stream, headers, path: Path) -> None:
    require_type(headers, "multipart/form-data")
    boundary = headers.get_boundary()
    if not boundary or not re.fullmatch(r"[A-Za-z0-9'()+_,./:=? -]{1,70}", boundary) or boundary.endswith(" "):
        raise bad_request("В multipart требуется корректная граница раздела.")
    marker = b"--" + boundary.encode("ascii")
    body = RequestBody(stream, headers, VIDEO_LIMIT + HEADER_LIMIT + 256)
    if body.read(len(marker) + 2) != marker + b"\r\n":
        raise bad_request("Повреждён заголовок multipart.")
    raw_headers = bytearray()
    while True:
        line = body.read(HEADER_LIMIT + 1 - len(raw_headers), line=True)
        raw_headers.extend(line)
        if len(raw_headers) > HEADER_LIMIT or not line.endswith(b"\r\n"):
            raise bad_request("Некорректные заголовки поля video.")
        if line == b"\r\n":
            break
    part = BytesHeaderParser(policy=policy.default).parsebytes(bytes(raw_headers))
    if (part.defects or part.get_content_disposition() != "form-data"
            or part.get_param("name", header="Content-Disposition") != "video"):
        raise bad_request("Ожидается поле формы video.")
    require_type(part, "video/mp4")
    with path.open("wb") as output:
        _video_part(body, b"\r\n" + marker, output)
        if output.tell() > VIDEO_LIMIT:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "Видеофайл слишком велик.")
    validate_media(path, "video")
