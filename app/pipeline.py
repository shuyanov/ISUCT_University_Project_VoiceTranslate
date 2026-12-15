"""Translate an uploaded MP4 and dub its dialogue using the speaker's WAV sample."""

from __future__ import annotations

import html
import os
import subprocess
import sys
import wave
from collections.abc import Callable
from pathlib import Path

from app.media_tools import ffmpeg_binary
from app.media_translation import translate_segments


def _ffmpeg(*args):
    subprocess.run(
        [ffmpeg_binary(), "-nostdin", "-hide_banner",
         "-loglevel", "error", "-xerror", "-y", *map(str, args)],
        check=True,
    )


def _extract(video, target, rate, channels):
    _ffmpeg("-protocol_whitelist", "file", "-f", "mov", "-i", video, "-map", "0:a:0",
            "-af", "aresample=async=1:first_pts=0", "-ar", rate, "-ac", channels,
            "-c:a", "pcm_s16le", target)


def _recognize(source, duration_ms, progress):
    import numpy as np
    from faster_whisper import WhisperModel

    model = WhisperModel(os.environ.get("VOICECLONE_ASR_MODEL", "base.en"), device="cpu",
                         compute_type="int8")
    # FFmpeg has already decoded mono 16 kHz PCM. Supply it directly to Whisper.
    with wave.open(str(source), "rb") as wav:
        signal = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32)
    signal /= 32768
    utterances, _ = model.transcribe(signal, language="en", task="transcribe", vad_filter=True)
    segments = []
    previous_end = 0
    for item in utterances:
        start = max(previous_end, round(item.start * 1000))
        end = min(duration_ms, round(item.end * 1000))
        text = item.text.strip()
        if text and end > start:
            segments.append({"start_ms": start, "end_ms": end, "original_text": text})
            previous_end = end
            progress("RECOGNITION", 5 + 24 * end // duration_ms)
    if not segments:
        raise ValueError("No English speech detected")
    return segments


def _synthesize(voice, segments, work, progress):
    import numpy as np
    import soundfile as sf
    import torch
    from qwen_tts import Qwen3TTSModel

    device = os.environ.get("VOICECLONE_TTS_DEVICE")
    if device is None:
        if torch.cuda.is_available():
            device = "cuda:0"
        elif torch.backends.mps.is_available():
            device = "mps:0"
        else:
            device = "cpu"
    model = Qwen3TTSModel.from_pretrained(
        os.environ.get("VOICECLONE_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base"),
        device_map=device, dtype=torch.float32 if device == "cpu" else torch.float16,
        attn_implementation="sdpa",
    )
    # The API receives a recording without its transcript. Qwen's speaker-vector mode
    # can use this directly. Compute the speaker prompt just once per session.
    prompt = model.create_voice_clone_prompt(ref_audio=str(voice), x_vector_only_mode=True)
    clips = []
    for index, item in enumerate(segments):
        progress("SYNTHESIS", 55 + 28 * index // len(segments))
        signals, rate = model.generate_voice_clone(
            text=item["translated_text"], language="Russian", voice_clone_prompt=prompt,
            do_sample=False, subtalker_dosample=False, max_new_tokens=1024,
        )
        signal = np.asarray(signals[0])
        if not signal.size or not np.isfinite(signal).all() or np.abs(signal).max() < 0.00001:
            raise ValueError("Invalid synthesized audio")
        clip = work / f"speech-{index}.wav"
        sf.write(str(clip), signal, rate, subtype="PCM_16")
        clips.append(clip)
    return clips


def _silence(output, frames):
    while frames > 0:
        chunk = min(frames, 32768)
        output.writeframesraw(bytes(2 * chunk))
        frames -= chunk


def _timeline(segments, clips, duration_ms, target):
    rate = 24000
    cursor = 0
    with wave.open(str(target), "wb") as output:
        output.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        for segment, clip in zip(segments, clips, strict=True):
            start = segment["start_ms"] * rate // 1000
            end = segment["end_ms"] * rate // 1000
            with wave.open(str(clip), "rb") as source:
                seconds = source.getnframes() / source.getframerate()
            speed = seconds * rate / (end - start)
            effects = []
            # Give faster speech enough room without changing its pitch.
            while speed > 2:
                effects.append("atempo=2")
                speed /= 2
            if speed > 1:
                effects.append(f"atempo={speed:.8f}")
            adjusted = target.with_name("aligned-line.wav")
            _ffmpeg("-i", clip, "-af", ",".join(effects) or "anull", "-ac", 1, "-ar", rate,
                    "-c:a", "pcm_s16le", adjusted)
            _silence(output, start - cursor)
            with wave.open(str(adjusted), "rb") as source:
                phrase = source.readframes(end - start)
            output.writeframesraw(phrase)
            cursor = start + len(phrase) // 2
        _silence(output, duration_ms * rate // 1000 - cursor)


def _write_subtitles(segments, path):
    def timestamp(milliseconds):
        seconds, ms = divmod(milliseconds, 1000)
        minutes, sec = divmod(seconds, 60)
        hour, minute = divmod(minutes, 60)
        return f"{hour:02}:{minute:02}:{sec:02},{ms:03}"

    with path.open("w", encoding="utf-8") as stream:
        for index, item in enumerate(segments, 1):
            text = html.escape(" ".join(item["translated_text"].split()), quote=False)
            stream.write(f"{index}\n{timestamp(item['start_ms'])} --> {timestamp(item['end_ms'])}\n{text}\n\n")


def _background(video, work):
    source = work / "soundtrack.wav"
    music = work / "instrumental.wav"
    _extract(video, source, 44100, 2)
    python = os.environ.get("VOICECLONE_DEMUCS_PYTHON") or sys.executable
    helper = Path(__file__).with_name("media_background.py")
    subprocess.run([python, str(helper), str(source), str(music)], check=True)
    return music


def _compose(job, segments, clips, work, duration_ms):
    video = Path(job["video"])
    dubbing = work / "dubbing.wav"
    _timeline(segments, clips, duration_ms, dubbing)
    inputs = ["-protocol_whitelist", "file", "-f", "mov", "-i", video, "-i", dubbing]
    audio_map = ["-map", "1:a:0"]
    num_inputs = 2
    if job["config"]["preserveMusic"]:
        inputs += ["-i", _background(video, work)]
        num_inputs += 1
        audio_map = ["-filter_complex",
                     "[1:a]aformat=channel_layouts=stereo[dub];"
                     "[dub][2:a]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97:latency=1[a]",
                     "-map", "[a]"]
    subtitle_map = []
    if job["config"]["embedSubtitles"]:
        captions = work / "ru.srt"
        _write_subtitles(segments, captions)
        inputs += ["-f", "srt", "-i", captions]
        subtitle_map = ["-map", f"{num_inputs}:s:0", "-c:s", "mov_text",
                        "-metadata:s:s:0", "language=rus"]
    output = work / "result.mp4"
    _ffmpeg(*inputs, "-map", "0:v:0", *audio_map, *subtitle_map,
            "-c:v", "copy", "-c:a", "aac", "-metadata:s:a:0", "language=rus",
            "-map_metadata", "-1", "-movflags", "+faststart", output)
    return {"video": output, "audio": dubbing, "segments": segments}


def run_pipeline(job: dict, work: Path, progress: Callable[[str, int], None]) -> dict:
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    progress("RECOGNITION", 1)
    source = work / "source.wav"
    _extract(job["video"], source, 16000, 1)
    with wave.open(str(source), "rb") as audio:
        duration_ms = round(1000 * audio.getnframes() / audio.getframerate())
    if duration_ms < 1:
        raise ValueError("Empty source audio")
    segments = _recognize(source, duration_ms, progress)
    progress("TRANSLATION", 30)
    translate_segments(job, segments, progress)
    progress("SYNTHESIS", 55)
    clips = _synthesize(job["voice"], segments, work, progress)
    progress("COMPOSITION", 85)
    return _compose(job, segments, clips, work, duration_ms)
