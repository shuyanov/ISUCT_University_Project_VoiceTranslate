## 5. Данные и границы

| Элемент | Предварительный источник | Правило / проверка |
|---|---|---|
| Статус, прогресс, текущий этап | Ответ GET /sessions/{id}: status, progress, currentStep | Сервер проверяет владельца и возвращает состояние |
| Список сессий | GET /sessions; processing_sessions | Только свои сессии; номер, дата, прогресс, статус и источник модели |
| Видео и результат | Файловое хранилище, media_files | MP4 до 512 МиБ; результат доступен при COMPLETED |
| Голосовой образец | VoiceProfile / файловое хранилище | WAV до 64 МиБ; изменение только в CREATED |
| Настройки | TranslationConfig / translation_configs | en → ru; preserveMusic, embedSubtitles; model.source и modelId; artifactId или connectionId по источнику. Сервер проверяет |


Э1 передаёт токен операторского стенда в Authorization. Authenticator определяет владельца. Э3 объединяет оба выбора в FilesView. Э4 передаёт modelId и при необходимости artifactId или connectionId. Э6 получает video/mp4 при COMPLETED. Имя файла из истории не поступает. Для восстановления использовать sessionId. Правила доступа и проверки состояния исполняет сервер.
