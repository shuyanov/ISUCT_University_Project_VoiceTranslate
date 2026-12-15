"""Segment translation using an Ollama, registered GGUF or HTTPS chat model."""

from __future__ import annotations

import http.client
import json
import os
import socket
from threading import Timer
import time
from contextlib import closing, suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit


def _translation(reply):
    text = reply["choices"][0]["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Empty translation")
    return text.strip()


class _ProviderBusy(Exception):
    def __init__(self, retry_after):
        self.retry_after = retry_after


def _chat(url, body, headers, connect_timeout, deadline):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("Invalid translation endpoint")
    connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    with closing(connection(parts.hostname, parts.port, timeout=connect_timeout)) as client:
        client.connect()
        sock = client.sock

        def abort_read():
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        # A slow stream can satisfy each socket read timeout and still exceed the
        # total provider budget. A hard deadline also bounds that case.
        timer = Timer(max(0, deadline - time.monotonic()), abort_read)
        timer.start()
        try:
            sock.settimeout(max(0.01, deadline - time.monotonic()))
            target = parts.path + ("?" + parts.query if parts.query else "")
            client.request("POST", target, body, headers)
            with client.getresponse() as response:
                if response.status in (429, 503):
                    raise _ProviderBusy(response.getheader("Retry-After"))
                if response.status != 200:
                    raise RuntimeError(f"Translation provider HTTP {response.status}")
                # Do not follow redirects or expose response text in API errors.
                data = response.read(1024 * 1024 + 1)
                if len(data) > 1024 * 1024:
                    raise ValueError("Oversized translation response")
                return _translation(json.loads(data))
        finally:
            timer.cancel()


def _retry_seconds(value):
    if value is None:
        return 1
    if value.isascii() and value.isdecimal():
        return int(value)
    try:
        return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 1


def translate_segments(job, segments, progress):
    model = job["config"]["model"]
    source = model["source"]
    model_id = model["modelId"]
    headers = {"Content-Type": "application/json"}
    deduplicates = False
    local_model = None
    if source == "UPLOADED":
        from llama_cpp import Llama

        artifact = job["artifact_path"]
        if not artifact or not os.path.isfile(artifact):
            raise FileNotFoundError("Missing registered GGUF")
        local_model = Llama(model_path=str(artifact), n_ctx=4096, verbose=False)
    elif source == "BUILTIN_QWEN":
        url = "http://127.0.0.1:11434/v1/chat/completions"
        if model_id == "qwen":
            model_id = os.environ.get("VOICECLONE_OLLAMA_MODEL", "qwen2.5:7b")
    elif source == "EXTERNAL_API":
        settings = json.loads(os.environ["VOICECLONE_CONNECTIONS"])[job["secret_ref"]]
        url = settings["url"]
        if urlsplit(url).scheme != "https":
            raise ValueError("External model requires HTTPS")
        headers["Authorization"] = "Bearer " + os.environ[settings["keyEnv"]]
        deduplicates = settings.get("idempotency") is True
    else:
        raise ValueError("Unknown translation model source")

    for index, segment in enumerate(segments):
        progress("TRANSLATION", 30 + 25 * index // len(segments))
        messages = [{
            "role": "user",
            "content": "Translate this English speech into natural spoken Russian. "
                       "Return only the Russian translation.\n\n" + segment["original_text"],
        }]
        params = {"model": model_id, "messages": messages, "temperature": 0.2, "max_tokens": 1024}
        if local_model is not None:
            translated = _translation(local_model.create_chat_completion(**params))
        else:
            body = json.dumps(params, ensure_ascii=False).encode()
            external = source == "EXTERNAL_API"
            if deduplicates:
                headers["Idempotency-Key"] = f"{job['session_id']}:{index}"
            total_deadline = time.monotonic() + (125 if external else 120)
            attempts = 2 if deduplicates else 1
            for attempt in range(attempts):
                expiry = min(total_deadline, time.monotonic() + (60 if external else 120))
                try:
                    translated = _chat(url, body, headers, 3 if external else 2, expiry)
                    break
                except (_ProviderBusy, ConnectionError, TimeoutError, http.client.IncompleteRead) as error:
                    delay = _retry_seconds(error.retry_after) if isinstance(error, _ProviderBusy) else 1
                    if attempt + 1 == attempts or time.monotonic() + delay + 60 > total_deadline:
                        raise
                    time.sleep(delay)
        segment["translated_text"] = translated
