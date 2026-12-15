PRAGMA foreign_keys = ON;
BEGIN;

CREATE TABLE users (
    user_id TEXT PRIMARY KEY NOT NULL,
    display_name TEXT NOT NULL CHECK (length(trim(display_name)) > 0)
);

CREATE TABLE processing_sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    status TEXT NOT NULL DEFAULT 'CREATED'
        CHECK (status IN ('CREATED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED')),
    progress REAL NOT NULL DEFAULT 0 CHECK (typeof(progress) IN ('real', 'integer') AND progress BETWEEN 0 AND 100),
    current_step TEXT NOT NULL DEFAULT 'PENDING',
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    -- NULL для демонстрационных записей, 0 в очереди, 1 после захвата исполнителем.
    worker_claimed INTEGER CHECK (worker_claimed IN (0, 1)),
    UNIQUE (session_id, user_id),
    CHECK (updated_at >= created_at),
    CHECK (status <> 'CREATED' OR progress = 0),
    CHECK ((status = 'COMPLETED') = (progress = 100)),
    CHECK ((status = 'FAILED') = (error_code IS NOT NULL))
);

CREATE INDEX sessions_by_owner_time ON processing_sessions(user_id, created_at DESC, session_id);

CREATE TABLE model_artifacts (
    artifact_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(user_id),
    storage_uri TEXT NOT NULL UNIQUE CHECK (length(trim(storage_uri)) > 0),
    UNIQUE (artifact_id, owner_id)
);

CREATE TABLE api_connections (
    connection_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(user_id),
    secret_ref TEXT NOT NULL CHECK (length(trim(secret_ref)) > 0),
    UNIQUE (connection_id, owner_id)
);

CREATE TABLE translation_configs (
    session_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    source_language TEXT NOT NULL DEFAULT 'en' CHECK (source_language = 'en'),
    target_language TEXT NOT NULL DEFAULT 'ru' CHECK (target_language = 'ru'),
    preserve_music INTEGER NOT NULL DEFAULT 0 CHECK (preserve_music IN (0, 1)),
    embed_subtitles INTEGER NOT NULL DEFAULT 0 CHECK (embed_subtitles IN (0, 1)),
    model_source TEXT NOT NULL DEFAULT 'BUILTIN_QWEN',
    model_id TEXT NOT NULL CHECK (length(trim(model_id)) > 0),
    artifact_id TEXT,
    connection_id TEXT,
    FOREIGN KEY (session_id, owner_id) REFERENCES processing_sessions(session_id, user_id),
    FOREIGN KEY (artifact_id, owner_id) REFERENCES model_artifacts(artifact_id, owner_id),
    FOREIGN KEY (connection_id, owner_id) REFERENCES api_connections(connection_id, owner_id),
    CHECK (
        (model_source = 'BUILTIN_QWEN' AND artifact_id IS NULL AND connection_id IS NULL) OR
        (model_source = 'UPLOADED' AND artifact_id IS NOT NULL AND connection_id IS NULL) OR
        (model_source = 'EXTERNAL_API' AND artifact_id IS NULL AND connection_id IS NOT NULL)
    )
);

CREATE TABLE voice_profiles (
    profile_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL UNIQUE REFERENCES processing_sessions(session_id),
    reference_audio_uri TEXT NOT NULL CHECK (length(trim(reference_audio_uri)) > 0)
);

CREATE TABLE media_files (
    media_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL REFERENCES processing_sessions(session_id),
    file_role TEXT NOT NULL CHECK (file_role IN ('ORIGINAL_VIDEO', 'GENERATED_AUDIO', 'FINAL_VIDEO')),
    storage_uri TEXT NOT NULL UNIQUE CHECK (length(trim(storage_uri)) > 0),
    UNIQUE (session_id, file_role)
);

CREATE TABLE transcripts (
    transcript_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL UNIQUE REFERENCES processing_sessions(session_id)
);

CREATE TABLE text_segments (
    segment_id TEXT PRIMARY KEY NOT NULL,
    transcript_id TEXT NOT NULL REFERENCES transcripts(transcript_id),
    start_ms INTEGER NOT NULL CHECK (typeof(start_ms) = 'integer' AND start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK (typeof(end_ms) = 'integer' AND end_ms > start_ms),
    original_text TEXT NOT NULL CHECK (length(trim(original_text)) > 0),
    translated_text TEXT,
    emotion_tag TEXT,
    UNIQUE (transcript_id, start_ms)
);

CREATE TABLE history_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL REFERENCES processing_sessions(session_id),
    status TEXT NOT NULL CHECK (status IN ('CREATED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED')),
    occurred_at TEXT NOT NULL
);

CREATE INDEX history_by_session_time ON history_events(session_id, occurred_at, event_id);

CREATE TABLE error_logs (
    error_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL REFERENCES processing_sessions(session_id),
    occurred_at TEXT NOT NULL,
    error_code TEXT NOT NULL,
    stage TEXT NOT NULL,
    safe_message TEXT NOT NULL
);

CREATE INDEX errors_by_session_time ON error_logs(session_id, occurred_at);

-- Сессия начинает жизненный цикл в CREATED. Смену статуса и событие
-- фиксирует одна транзакция. Повторная попытка создаёт новую сессию.
CREATE TRIGGER session_initial_state BEFORE INSERT ON processing_sessions
WHEN NEW.status <> 'CREATED'
BEGIN
    SELECT RAISE(ABORT, 'A session must start in CREATED');
END;

CREATE TRIGGER session_transition BEFORE UPDATE OF status ON processing_sessions
WHEN NEW.status <> OLD.status
 AND NOT ((OLD.status = 'CREATED' AND NEW.status = 'RUNNING') OR
          (OLD.status = 'RUNNING' AND NEW.status IN ('COMPLETED', 'FAILED', 'CANCELLED')))
BEGIN
    SELECT RAISE(ABORT, 'Invalid session state transition');
END;

CREATE TRIGGER session_require_inputs BEFORE UPDATE OF status ON processing_sessions
WHEN OLD.status = 'CREATED' AND NEW.status = 'RUNNING'
BEGIN
    SELECT RAISE(ABORT, 'Missing translation settings')
      WHERE NOT EXISTS (SELECT 1 FROM translation_configs WHERE session_id = NEW.session_id);
    SELECT RAISE(ABORT, 'Missing reference audio')
      WHERE NOT EXISTS (SELECT 1 FROM voice_profiles WHERE session_id = NEW.session_id);
    SELECT RAISE(ABORT, 'Missing original video')
      WHERE NOT EXISTS (SELECT 1 FROM media_files WHERE session_id = NEW.session_id AND file_role = 'ORIGINAL_VIDEO');
END;

CREATE TRIGGER session_created AFTER INSERT ON processing_sessions
BEGIN
    INSERT INTO history_events VALUES (NEW.session_id || ':CREATED', NEW.session_id, 'CREATED', NEW.created_at);
END;

CREATE TRIGGER session_status_changed AFTER UPDATE OF status ON processing_sessions
WHEN NEW.status <> OLD.status
BEGIN
    INSERT INTO history_events VALUES (NEW.session_id || ':' || NEW.status, NEW.session_id, NEW.status, NEW.updated_at);
END;

COMMIT;
