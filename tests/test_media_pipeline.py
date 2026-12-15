"""Check the media timeline and provider routing without downloading model weights."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from app import media_translation, pipeline
from app.media_tools import ffmpeg_binary


class TranslationTest(unittest.TestCase):
    def test_registered_external_provider_reuses_key_only_for_one_segment(self):
        calls = []

        def chat(url, body, headers, timeout, deadline):
            calls.append((url, json.loads(body), dict(headers)))
            if len(calls) == 1:
                raise media_translation._ProviderBusy("0")
            return "Перевод"

        endpoint = "https://translator.example/v1/chat/completions"
        mapping = {"keyEnv": "TEST_KEY", "url": endpoint, "idempotency": True}
        job = {"secret_ref": "tenant/key", "session_id": "session-one",
               "config": {"model": {"source": "EXTERNAL_API", "modelId": "test"}}}
        segments = [{"original_text": "Hello."}, {"original_text": "Bye."}]
        with patch.dict(os.environ, {"VOICECLONE_CONNECTIONS": json.dumps({"tenant/key": mapping}),
                                     "TEST_KEY": "demo"}), patch.object(media_translation, "_chat", chat):
            media_translation.translate_segments(job, segments, lambda *_: None)
        self.assertEqual([record[2]["Idempotency-Key"] for record in calls],
                         ["session-one:0", "session-one:0", "session-one:1"])
        self.assertTrue(all(record[0] == endpoint for record in calls))
        self.assertEqual(calls[0][2]["Authorization"], "Bearer demo")
        self.assertEqual([item["translated_text"] for item in segments], ["Перевод", "Перевод"])

    def test_uploaded_model_opens_registered_file_and_translates_locally(self):
        llama_cpp = Mock()
        inference = llama_cpp.Llama.return_value.create_chat_completion
        inference.return_value = {"choices": [{"message": {"content": "Привет."}}]}
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"llama_cpp": llama_cpp}):
            artifact = Path(directory) / "operator-registered.gguf"
            artifact.touch()
            job = {"artifact_path": artifact,
                   "config": {"model": {"source": "UPLOADED", "modelId": "lecture"}}}
            segments = [{"original_text": "Hello."}]
            media_translation.translate_segments(job, segments, lambda *_: None)
        self.assertEqual(llama_cpp.Llama.call_args.kwargs["model_path"], str(artifact))
        self.assertEqual(segments[0]["translated_text"], "Привет.")
        self.assertEqual(inference.call_args.kwargs["model"], "lecture")

    def test_provider_without_deduplication_never_retries(self):
        mapping = {"url": "https://translator.example/api", "keyEnv": "TEST_KEY"}
        job = {"secret_ref": "key",
               "config": {"model": {"source": "EXTERNAL_API", "modelId": "test"}}}
        with patch.dict(os.environ, {"VOICECLONE_CONNECTIONS": json.dumps({"key": mapping}),
                                     "TEST_KEY": "demo"}), patch.object(
            media_translation, "_chat", side_effect=ConnectionResetError()
        ) as chat, self.assertRaises(ConnectionResetError):
            media_translation.translate_segments(job, [{"original_text": "Hello."}], lambda *_: None)
        self.assertEqual(chat.call_count, 1)
        self.assertNotIn("Idempotency-Key", chat.call_args.args[2])

    def test_builtin_uses_configured_model_alias_and_loopback(self):
        segment = {"original_text": "Hello."}
        job = {"config": {"model": {"source": "BUILTIN_QWEN", "modelId": "qwen"}}}
        with patch.dict(os.environ, {"VOICECLONE_OLLAMA_MODEL": "translategemma:12b"}), patch.object(
            media_translation, "_chat", return_value="Привет."
        ) as chat:
            media_translation.translate_segments(job, [segment], lambda *_: None)
        url, data, headers, *_ = chat.call_args.args
        self.assertEqual(url, "http://127.0.0.1:11434/v1/chat/completions")
        self.assertEqual(json.loads(data)["model"], "translategemma:12b")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(segment["translated_text"], "Привет.")


@unittest.skipUnless(shutil.which(ffmpeg_binary()), "FFmpeg required")
class MediaTimelineTest(unittest.TestCase):
    def test_dubbing_starts_at_utterance_and_mp4_preserves_video_and_subtitles(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            video = work / "input.mp4"
            pipeline._ffmpeg("-f", "lavfi", "-i", "color=size=96x64:rate=10:duration=2",
                             "-f", "lavfi", "-i", "sine=frequency=330:duration=2",
                             "-map", "0:v", "-map", "1:a", "-c:v", "mpeg4", "-c:a", "aac", video)
            clip = work / "clip.wav"
            pipeline._ffmpeg("-f", "lavfi", "-i", "sine=frequency=550:duration=1.3", clip)
            segment = {"start_ms": 400, "end_ms": 1100, "original_text": "Hello",
                       "translated_text": "Привет!"}
            config = {"preserveMusic": False, "embedSubtitles": True}
            result = pipeline._compose({"video": video, "config": config}, [segment], [clip], work, 2000)
            with wave.open(str(result["audio"])) as audio:
                rate = audio.getframerate()
                self.assertEqual(audio.getnframes(), 2 * rate)
                self.assertFalse(any(audio.readframes(rate * 400 // 1000)))
                self.assertTrue(any(audio.readframes(rate * 700 // 1000)))
                self.assertFalse(any(audio.readframes(rate * 900 // 1000)))
            binary = ffmpeg_binary()
            captions = subprocess.check_output([binary, "-loglevel", "error", "-i", str(result["video"]),
                                                "-map", "0:s:0", "-f", "srt", "-"])
            self.assertIn("Привет!", captions.decode())
            self.assertIn("00:00:00,400 --> 00:00:01,100", captions.decode())
            pipeline._ffmpeg("-i", result["video"], "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")


if __name__ == "__main__":
    unittest.main()
