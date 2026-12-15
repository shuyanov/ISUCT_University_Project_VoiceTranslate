# VoiceClone Translate

Сервис переводит английскую речь в MP4 на русский и озвучивает реплики по образцу голоса в WAV. Владелец может загрузить видео, выбрать модель, запустить или отменить обработку, посмотреть историю и скачать результат. Сервер хранит сессии в SQLite, а видео и звук — в каталоге медиафайлов.

## Запуск API и Swagger

В корне проекта запустите API. При первом запуске сервер создаст рабочую копию демонстрационной базы в `.runtime/voiceclone.sqlite3`. Команда подставляет локальные учебные токены `demo-anna` и `demo-ilya`. Чтобы задать свои токены, передайте переменную `VOICECLONE_TOKENS`.

```sh
make api
```

Для просмотра демоданных достаточно Python 3.10+. Для загрузки файлов нужен FFmpeg, для перевода — окружение и модели из раздела ниже. В отдельном терминале запустите Swagger UI при работающем Docker.

```sh
make swagger
```

Откройте [localhost:8080](http://localhost:8080/). В **Authorize** введите `demo-anna`. Для проверки соединения выберите **GET /sessions**, затем **Try it out → Execute**. У каждой операции свой пример запроса. API слушает `127.0.0.1:8765`.

## Перевод видео

Используйте Python 3.12 и Ollama. Установите зависимости и один раз скачайте модель локального переводчика при запущенном Ollama.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-worker.txt
ollama pull qwen2.5:7b
make api
```

`make api` выбирает Python из `.venv`, если окружение создано. При первом переводе faster-whisper и Qwen3-TTS загружают веса. Для автономной работы можно заранее подготовить модели и указать локальные каталоги в `VOICECLONE_ASR_MODEL` и `VOICECLONE_TTS_MODEL`. Локальные параметры запуска `make api` можно сохранить в `.runtime/api.mk`, например `api: export VOICECLONE_OLLAMA_MODEL ?= translategemma:12b`. Для установки с отдельным интерпретатором укажите его абсолютный путь в `VOICECLONE_WORKER_PYTHON`. При наличии системного FFmpeg он используется в первую очередь. Можно указать исполняемый файл через `VOICECLONE_FFMPEG`.

1. В Swagger вызовите **POST /sessions** с английским видео в поле `video`. Скопируйте `sessionId` из ответа.
2. Загрузите WAV через **PUT /sessions/{sessionId}/voice-sample** и сохраните настройки через **PUT /sessions/{sessionId}/config**. Для первого запуска подходит пример ниже.
3. Вызовите **PUT /sessions/{sessionId}/execution**. Сервер вернёт `202`. Повторный запрос вернёт текущее состояние.
4. Запрашивайте **GET /sessions/{sessionId}**. После `COMPLETED` скачайте MP4 через **GET /sessions/{sessionId}/result**. Чтобы отменить выполняющуюся сессию, используйте **PUT /sessions/{sessionId}/cancellation**.

```json
{
  "sourceLanguage": "en",
  "targetLanguage": "ru",
  "preserveMusic": false,
  "embedSubtitles": true,
  "model": {"source": "BUILTIN_QWEN", "modelId": "qwen"}
}
```

faster-whisper распознаёт реплики с временными метками, переводчик получает их текст, а Qwen3-TTS синтезирует русскую речь по загруженному образцу. FFmpeg совмещает реплики с исходным видео и добавляет русские субтитры при `embedSubtitles: true`. Интеграция перевода через Ollama и озвучивания через Qwen3-TTS основана на проекте **Voicer by Marat Zimnurov**. [Voicer](https://github.com/the-homeless-god/voicer)

### Модели и дополнительные режимы

- **BUILTIN_QWEN**. Имя `qwen` соответствует `qwen2.5:7b`. Если уже установлена модель из Voicer, укажите в настройках сессии `"modelId": "translategemma:12b"` или задайте `VOICECLONE_OLLAMA_MODEL=translategemma:12b` при старте API.
- **UPLOADED**. Зарегистрируйте GGUF-файл в таблице `model_artifacts` для владельца сессии. `storage_uri` — путь внутри каталога медиа. Установите `llama-cpp-python` в окружение исполнителя. В запросе укажите `modelId` и `artifactId`.
- **EXTERNAL_API**. Зарегистрируйте подключение в `api_connections`. Сервер берёт адрес HTTPS и имя переменной с ключом из `VOICECLONE_CONNECTIONS`. Например, `{"voiceclone/u2/translator":{"url":"https://provider.example/v1/chat/completions","keyEnv":"TRANSLATOR_API_KEY"}}`. Укажите действительный адрес и установите ключ в окружении сервера. В запрос передаются `modelId` и `connectionId`. Опция `"idempotency": true` разрешает один повтор при временном сбое, если поставщик поддерживает ключи идемпотентности.
- **Сохранение музыки**. При `preserveMusic: true` Demucs отделяет фон от исходного голоса. FFmpeg смешивает фон с русской речью.

Для режима сохранения музыки установите Demucs в отдельное окружение Python 3.11. Файл весов `htdemucs` загрузится при первом обращении. Укажите интерпретатор и каталог кеша перед запуском API.

```sh
python3.11 -m venv .runtime/demucs
.runtime/demucs/bin/python -m pip install 'setuptools<81' 'numpy<2' soundfile 'torch==2.0.1' 'torchaudio==2.0.2' 'demucs==4.0.1'
export VOICECLONE_DEMUCS_PYTHON="$PWD/.runtime/demucs/bin/python"
export TORCH_HOME="$PWD/.runtime/torch"
make api
```

Демонстрационные сессии из исходной базы хранят метаданные. Для скачивания реального видео создайте новую сессию и дождитесь завершения. Файлы новых сессий сохраняются в `.runtime/media`. Фоновый исполнитель берёт сессии из очереди по одной. После перезапуска сервер подхватит ожидающие задания и отметит прерванное выполнение ошибкой `PROCESSING_INTERRUPTED`.

## Пример проверки статуса из терминала

Прочитайте один снимок сессии Анны, затем запросите ту же сессию от имени Ильи.

```sh
VOICECLONE_TOKEN=demo-anna python3 -m app.watch_status s4 --once
VOICECLONE_TOKEN=demo-ilya python3 -m app.watch_status s4 --once
```

Анна увидит прогресс 20 % и этап `RECOGNITION`. Илья получит HTTP 404 с кодом `SESSION_NOT_FOUND`. Чтобы увидеть поля API напрямую, выполните

```sh
curl -i -H 'Authorization: Bearer demo-anna' http://127.0.0.1:8765/api/v1/sessions/s4
```

```json
{"sessionId":"s4","status":"RUNNING","progress":20.0,"currentStep":"RECOGNITION","errorCode":null}
```

Без флага `--once` клиент опрашивает сервер каждые две секунды до завершения, отмены или сбоя обработки. В демонстрационном наборе состояние сессий зафиксировано. На `s2` можно показать чтение терминального состояния: сервер возвращает HTTP 200, статус `FAILED` и код `SYNTHESIS_ERROR`.

## Проверки

```sh
python3 database/verify.py
.venv/bin/python -m unittest discover -s tests -v
```

Проверки используют временные копии базы. Набор тестов охватывает HTTP-операции, доступ владельца, ошибки медиа, конкурирующие запросы, отмену, восстановление очереди и сборку MP4. Для медиатестов используйте интерпретатор из окружения обработки.

Шесть прикладных SQL-запросов можно отдельно выполнить в консоли SQLite

```sh
sqlite3 -readonly -header -column database/voiceclone.sqlite3 < database/queries.sql
```

## Структура проекта

| Раздел | Где искать |
| --- | --- |
| Приложение | [HTTP-сервер](app/status_api.py) и [терминальный клиент](app/watch_status.py) |
| База данных | [Описание и ER-диаграмма](database/README.md), [SQLite](database/voiceclone.sqlite3), [DDL](database/schema.sql), [тестовые данные](database/seed.sql) и [примеры запросов](database/queries.sql) |
| Архитектура | [Требования, C4 и последовательность чтения статуса](docs/architecture.md), [четыре ADR](docs/adr.md) |
| API и интеграции | [Интерфейсы, безопасность и трассировка](docs/api.md), [контракт OpenAPI](docs/openapi.yaml) и [проверка в Swagger Editor](docs/swagger-editor.png) |
| Тесты | [Тесты HTTP, очереди и обработки медиа](tests/) и [проверки БД](database/verify.py) |
| Защита | [Презентация проекта](defense/VoiceClone_Translate.pptx) и [текст выступления](defense/VoiceClone_Translate_Speech.docx) |

База содержит четыре сессии двух владельцев. У Анны (`u1`) в истории видны `s4`, `s2`, `s1`, у Ильи (`u2`) — отменённая `s3`. Видео, голосовые образцы и модели представлены в тестовых данных путями к файлам. В качестве примера интеграции перевода и синтеза речи использован соседний проект `univercity/voicer`.
