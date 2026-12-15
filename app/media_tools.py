"""Select the same FFmpeg for upload validation and the media worker."""

import os
import shutil


def ffmpeg_binary():
    configured = os.environ.get("VOICECLONE_FFMPEG") or shutil.which("ffmpeg")
    if configured:
        return configured
    try:
        import imageio_ffmpeg
    except ImportError:
        return "ffmpeg"
    return imageio_ffmpeg.get_ffmpeg_exe()
