"""Проверка снимка БД и независимой сборки из SQL. Только стандартная библиотека."""

import sqlite3
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def sql_file(name):
    return (ROOT / name).read_text(encoding="utf-8")


def expect(actual, expected):
    if actual != expected:
        raise AssertionError(f"Ожидалось {expected!r}, получено {actual!r}")


def rejects(db, statement, error_text):
    try:
        db.execute(statement)
    except sqlite3.IntegrityError as exc:
        if error_text not in str(exc):
            raise AssertionError(f"Другое ограничение: {exc}") from exc
    else:
        raise AssertionError(f"База приняла некорректный запрос: {statement}")


def check(db):
    db.execute("PRAGMA foreign_keys = ON")
    queries = sql_file("queries.sql").strip().split(";")
    results = [db.execute(query).fetchall() for query in queries if query.strip()]
    expect(len(results), 6)
    history, video, errors, counts, segments, cancellation = results

    expect(db.execute("PRAGMA foreign_key_check").fetchall(), [])
    expect(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
    expect(db.execute("SELECT count(*) FROM sqlite_schema WHERE type='table'").fetchone(), (11,))
    rejects(db, "INSERT INTO transcripts VALUES ('orphan', 'unknown')", "FOREIGN KEY")
    print("1. OK  Структура файла, 11 таблиц и ссылочная целостность")

    expect(counts, [(s, 1) for s in ["CANCELLED", "COMPLETED", "FAILED", "RUNNING"]])
    expect(history, [
        ("s4", "RUNNING", 20, "BUILTIN_QWEN", "2026-11-10T10:00:00Z"),
        ("s2", "FAILED", 75, "UPLOADED", "2026-11-09T11:00:00Z"),
        ("s1", "COMPLETED", 100, "BUILTIN_QWEN", "2026-11-09T10:00:00Z"),
    ])
    expect(db.execute("SELECT count(DISTINCT model_source) FROM translation_configs").fetchone(), (3,))
    print("2. OK  Четыре сессии, три источника модели, история одного владельца")

    expect(video, [("s1", "media/u1/s1/final.mp4")])
    expect(segments, [
        (0, 1500, "Hello everyone", "Всем привет", "friendly"),
        (1500, 4200, "Welcome to the lecture", "Добро пожаловать на лекцию", "neutral"),
    ])
    print("3. OK  Итоговое видео и две реплики с переводом и таймкодами")

    expect(db.execute("SELECT count(*) FROM media_files WHERE session_id='s4' AND file_role='FINAL_VIDEO'").fetchone(), (0,))
    rejects(db, "UPDATE processing_sessions SET progress=101 WHERE session_id='s4'", "CHECK")
    print("4. OK  У активной сессии отсутствует результат, процент ограничен")

    expect(errors, [("s2", "SYNTHESIS_ERROR", "SYNTHESIS", "Не удалось синтезировать звуковую дорожку.")])
    print("5. OK  Сбой синтеза записан с кодом, этапом и сообщением")

    expect(cancellation, [
        ("2026-11-10T09:00:00Z", "CREATED"),
        ("2026-11-10T09:01:00Z", "RUNNING"),
        ("2026-11-10T09:02:00Z", "CANCELLED"),
    ])
    rejects(db, "UPDATE processing_sessions SET status='RUNNING' WHERE session_id='s3'", "Invalid session state transition")
    print("6. OK  Три события отмены по времени, терминальный статус защищён")

    db.execute("INSERT INTO processing_sessions (session_id,user_id) VALUES ('draft','u1')")
    db.execute("INSERT INTO translation_configs (session_id,owner_id,model_id) VALUES ('draft','u1','qwen')")
    rejects(db, "INSERT INTO translation_configs (session_id,owner_id,model_id) VALUES ('draft','u1','qwen')", "UNIQUE")
    rejects(db, "UPDATE translation_configs SET source_language='de' WHERE session_id='draft'", "CHECK")
    rejects(db, "UPDATE processing_sessions SET status='RUNNING' WHERE session_id='draft'", "Missing reference audio")
    print("7. OK  Дубликат настроек, другая пара языков и старт без образца отклонены")

    rejects(db, "UPDATE translation_configs SET model_source='UPLOADED' WHERE session_id='draft'", "CHECK")
    rejects(db, "UPDATE translation_configs SET model_source='EXTERNAL_API' WHERE session_id='draft'", "CHECK")
    rejects(db, "UPDATE translation_configs SET model_source='EXTERNAL_API', connection_id='c1' WHERE session_id='draft'", "FOREIGN KEY")
    print("8. OK  Модель требует артефакт, внешний API требует собственное подключение")


def main():
    # Снимок открыт только для чтения. Негативные проверки меняют копию в памяти.
    uri = (ROOT / "voiceclone.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as snapshot, closing(sqlite3.connect(":memory:")) as copy:
        snapshot.backup(copy)
        print("Готовая БД")
        check(copy)
    with closing(sqlite3.connect(":memory:")) as rebuilt:
        rebuilt.executescript(sql_file("schema.sql"))
        rebuilt.executescript(sql_file("seed.sql"))
        print("\nНезависимая сборка из SQL")
        check(rebuilt)
    print("\nПроверены оба экземпляра БД и результаты шести запросов.")


if __name__ == "__main__":
    main()
