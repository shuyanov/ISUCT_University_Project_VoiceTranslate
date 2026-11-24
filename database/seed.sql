PRAGMA foreign_keys = ON;
BEGIN;
INSERT INTO users VALUES ('u1', 'Анна'), ('u2', 'Илья');

INSERT INTO processing_sessions (session_id, user_id, created_at, updated_at) VALUES
    ('s1', 'u1', '2026-11-09T10:00:00Z', '2026-11-09T10:00:00Z'),
    ('s2', 'u1', '2026-11-09T11:00:00Z', '2026-11-09T11:00:00Z'),
    ('s3', 'u2', '2026-11-10T09:00:00Z', '2026-11-10T09:00:00Z'),
    ('s4', 'u1', '2026-11-10T10:00:00Z', '2026-11-10T10:00:00Z');

INSERT INTO model_artifacts VALUES ('a1', 'u1', 'models/u1/lecture-model.gguf');
INSERT INTO api_connections VALUES ('c1', 'u2', 'voiceclone/u2/translator');

INSERT INTO translation_configs (session_id, owner_id, model_source, model_id, artifact_id, connection_id, embed_subtitles) VALUES
    ('s1', 'u1', 'BUILTIN_QWEN', 'qwen', NULL, NULL, 1),
    ('s2', 'u1', 'UPLOADED', 'lecture-model', 'a1', NULL, 0),
    ('s3', 'u2', 'EXTERNAL_API', 'remote-translator', NULL, 'c1', 0),
    ('s4', 'u1', 'BUILTIN_QWEN', 'qwen', NULL, NULL, 0);

INSERT INTO voice_profiles VALUES
    ('v1', 's1', 'media/u1/s1/reference.wav'),
    ('v2', 's2', 'media/u1/s2/reference.wav'),
    ('v3', 's3', 'media/u2/s3/reference.wav'),
    ('v4', 's4', 'media/u1/s4/reference.wav');

INSERT INTO media_files VALUES
    ('m1', 's1', 'ORIGINAL_VIDEO', 'media/u1/s1/source.mp4'),
    ('m2', 's2', 'ORIGINAL_VIDEO', 'media/u1/s2/source.mp4'),
    ('m3', 's3', 'ORIGINAL_VIDEO', 'media/u2/s3/source.mp4'),
    ('m4', 's4', 'ORIGINAL_VIDEO', 'media/u1/s4/source.mp4');

-- Время фиксировано для воспроизводимого порядка истории и отчёта.
UPDATE processing_sessions SET status = 'RUNNING', current_step = 'RECOGNITION',
    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '+1 minute');

UPDATE processing_sessions SET progress = 20 WHERE session_id = 's4';

INSERT INTO transcripts VALUES ('t1', 's1');
INSERT INTO text_segments VALUES
    ('seg1', 't1', 0, 1500, 'Hello everyone', 'Всем привет', 'friendly'),
    ('seg2', 't1', 1500, 4200, 'Welcome to the lecture', 'Добро пожаловать на лекцию', 'neutral');

UPDATE processing_sessions SET status = 'COMPLETED', progress = 100, current_step = 'DONE',
    updated_at = '2026-11-09T10:08:00Z' WHERE session_id = 's1';
INSERT INTO media_files VALUES ('m5', 's1', 'FINAL_VIDEO', 'media/u1/s1/final.mp4');

UPDATE processing_sessions SET status = 'FAILED', progress = 75, current_step = 'SYNTHESIS',
    error_code = 'SYNTHESIS_ERROR', updated_at = '2026-11-09T11:06:00Z' WHERE session_id = 's2';
INSERT INTO error_logs VALUES
    ('e1', 's2', '2026-11-09T11:06:00Z', 'SYNTHESIS_ERROR', 'SYNTHESIS', 'Не удалось синтезировать звуковую дорожку.');

UPDATE processing_sessions SET status = 'CANCELLED', progress = 30, current_step = 'TRANSLATION',
    updated_at = '2026-11-10T09:02:00Z' WHERE session_id = 's3';

COMMIT;
