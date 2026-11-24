-- Q1. История сессий Анны, новые записи первыми.
SELECT s.session_id, s.status, s.progress, c.model_source, s.created_at
FROM processing_sessions AS s
LEFT JOIN translation_configs AS c USING (session_id)
WHERE s.user_id = 'u1'
ORDER BY s.created_at DESC, s.session_id;

-- Q2. Итоговое видео доступно владельцу завершённой сессии.
SELECT s.session_id, m.storage_uri
FROM processing_sessions AS s
JOIN media_files AS m USING (session_id)
WHERE s.user_id = 'u1' AND s.session_id = 's1'
  AND s.status = 'COMPLETED' AND m.file_role = 'FINAL_VIDEO';

-- Q3. Причина сбоя синтеза, которую можно показать владельцу.
SELECT s.session_id, e.error_code, e.stage, e.safe_message
FROM processing_sessions AS s
JOIN error_logs AS e USING (session_id)
WHERE s.user_id = 'u1' AND s.session_id = 's2' AND s.status = 'FAILED'
ORDER BY e.occurred_at, e.error_id;

-- Q4. Состояние всех демонстрационных сессий (учебная сводка).
SELECT status, count(*) AS sessions
FROM processing_sessions
GROUP BY status
ORDER BY status;

-- Q5. Реплики исходной и переведённой дорожек на одной шкале времени.
SELECT g.start_ms, g.end_ms, g.original_text, g.translated_text, g.emotion_tag
FROM processing_sessions AS s
JOIN transcripts AS t USING (session_id)
JOIN text_segments AS g USING (transcript_id)
WHERE s.user_id = 'u1' AND s.session_id = 's1'
ORDER BY g.start_ms;

-- Q6. Что произошло при отмене сессии Ильи.
SELECT h.occurred_at, h.status
FROM processing_sessions AS s
JOIN history_events AS h USING (session_id)
WHERE s.user_id = 'u2' AND s.session_id = 's3'
ORDER BY h.occurred_at,
    CASE h.status WHEN 'CREATED' THEN 1 WHEN 'RUNNING' THEN 2 ELSE 3 END;
