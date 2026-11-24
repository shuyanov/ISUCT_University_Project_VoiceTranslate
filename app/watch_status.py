"""Клиент варианта использования «Отслеживать обработку»."""

import argparse
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


MESSAGES = {
    "CREATED": "Обработка ещё не запущена",
    "RUNNING": "Идёт обработка",
    "COMPLETED": "Обработка завершена, можно перейти к результату",
    "FAILED": "Не удалось завершить обработку",
    "CANCELLED": "Обработка отменена",
}
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED"}


def fetch_snapshot(request):
    # Повторяем только безопасное чтение, с двумя ограниченными паузами.
    for delay in (1, 2, None):
        try:
            with urlopen(request, timeout=3) as response:
                return json.load(response)
        except HTTPError as exc:
            with exc:
                detail = json.load(exc)
            if exc.code != 503 or delay is None:
                raise RuntimeError(f"HTTP {exc.code} · {detail['code']} · {detail['message']}") from exc
        except (URLError, TimeoutError) as exc:
            if delay is None:
                raise RuntimeError("Нет связи с локальным сервером статуса.") from exc
        time.sleep(delay)


def watch(session_id, token, port, once=False):
    path = "/api/v1/sessions/" + quote(session_id, safe="")
    request = Request(f"http://127.0.0.1:{port}{path}", headers={"Authorization": "Bearer " + token})
    while True:
        try:
            snapshot = fetch_snapshot(request)
        except RuntimeError as exc:
            print(f"{exc} Повторите запрос после устранения причины.", file=sys.stderr)
            return 1

        status = snapshot["status"]
        step = snapshot["currentStep"] or "—"
        reason = f" · {snapshot['errorCode']}" if snapshot["errorCode"] else ""
        print(f"{session_id} · {snapshot['progress']:g}% · {step} · {MESSAGES[status]}{reason}", flush=True)
        if once or status in TERMINAL:
            return 0
        time.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_id", help="Идентификатор сессии, например s4")
    parser.add_argument("--once", action="store_true", help="Показать один снимок состояния")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    token = os.environ.get("VOICECLONE_TOKEN")
    if not token:
        parser.error("Задайте персональный токен в VOICECLONE_TOKEN.")
    try:
        sys.exit(watch(args.session_id, token, args.port, args.once))
    except KeyboardInterrupt:
        sys.exit(130)
