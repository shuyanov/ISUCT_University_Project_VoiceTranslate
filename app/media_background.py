"""Extract the instrumental stems with the optional Demucs runtime."""

import sys
from pathlib import Path


def separate_background(source: Path, music: Path):
    import soundfile as sf
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    model = get_model("htdemucs").eval()
    samples, rate = sf.read(source, dtype="float32", always_2d=True)
    if rate != model.samplerate or samples.shape[1] != model.audio_channels:
        raise ValueError("Expected stereo 44.1 kHz input for htdemucs")
    mixture = torch.from_numpy(samples.T.copy())
    mono = mixture.mean(dim=0)
    center, scale = mono.mean(), mono.std().clamp_min(1e-6)
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    with torch.inference_mode():
        stems = apply_model(model, ((mixture - center) / scale).unsqueeze(0),
                            device=device, shifts=1, split=True)[0]
    instrumental = [track * scale + center for name, track in zip(model.sources, stems)
                    if name != "vocals"]
    sf.write(music, torch.stack(instrumental).sum(dim=0).T.cpu().numpy(), rate, subtype="FLOAT")


if __name__ == "__main__":
    separate_background(Path(sys.argv[1]), Path(sys.argv[2]))
