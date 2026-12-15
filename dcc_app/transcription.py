"""Local speech-to-text with faster-whisper (offline after first model download).

The model is downloaded once into data/models/hf and reused. CPU int8 by
default, which is fast enough for preaching-length audio on a typical PC.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Callable

from . import config, media

ProgressCb = Callable[[float, str], None]

MODEL_SIZES = ("tiny", "base", "small", "medium", "large-v3")


class TranscriptionError(RuntimeError):
    pass


def _ensure_hf_home() -> None:
    models_dir = config.DATA_DIR / "models" / "hf"
    models_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(models_dir))


def _load_model(model_size: str):
    _ensure_hf_home()
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise TranscriptionError(
            "faster-whisper is not installed. Run: pip install faster-whisper "
            "(the packaged exe already includes it).") from None
    return WhisperModel(model_size, device="cpu", compute_type="int8")


def _srt_timestamp(seconds: float) -> str:
    ms = int(round(float(seconds) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def transcribe_file(audio_path: str | Path, model_size: str = "small",
                    language: str | None = None,
                    progress_cb: ProgressCb | None = None,
                    should_cancel: Callable[[], bool] | None = None) -> dict:
    """Transcribe an audio/video file. Returns text + timed segments."""
    audio_path = Path(audio_path)
    if not audio_path.exists():
        raise TranscriptionError(f"Audio file not found: {audio_path}")
    model_size = (model_size or "small").strip() or "small"
    if progress_cb:
        progress_cb(0.02, f"Loading Whisper model '{model_size}' (first run downloads it once)…")
    model = _load_model(model_size)
    try:
        duration = media.probe(audio_path)["duration"]
    except Exception:
        duration = 0.0
    if progress_cb:
        progress_cb(0.05, "Transcribing audio (this can take a while for long preachings)…")
    # Decode via FFmpeg to a 16 kHz mono PCM array instead of letting
    # faster-whisper/PyAV decode the file (PyAV API changes broke that path).
    import subprocess

    import numpy as np

    ffmpeg = config.find_tool("ffmpeg")
    if not ffmpeg:
        raise TranscriptionError("ffmpeg not found (needed to decode audio for transcription).")
    proc = subprocess.Popen(
        [ffmpeg, "-v", "error", "-i", str(audio_path), "-vn", "-ac", "1", "-ar", "16000",
         "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **config.no_window_kwargs())
    assert proc.stdout is not None
    pcm = bytearray()
    try:
        while True:
            if should_cancel and should_cancel():
                proc.terminate()
                raise media.CancelledError("Transcription cancelled.")
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            pcm.extend(chunk)
        proc.wait(timeout=30)
    except media.CancelledError:
        raise
    if not pcm:
        raise TranscriptionError("Could not decode any audio from the file (ffmpeg produced no samples).")
    audio_array = np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32) / 32768.0

    def _run(vad: bool):
        segs_iter, info_obj = model.transcribe(
            audio_array, language=language or None,
            beam_size=1, vad_filter=vad, word_timestamps=False)
        segs, txts = [], []
        for seg in segs_iter:
            if should_cancel and should_cancel():
                raise media.CancelledError("Transcription cancelled.")
            text = (seg.text or "").strip()
            if text:
                segs.append({"start": float(seg.start), "end": float(seg.end), "text": text})
                txts.append(text)
            if progress_cb and duration > 0:
                frac = 0.05 + 0.93 * min(1.0, float(seg.end) / duration)
                progress_cb(frac, f"Transcribing… {seg.end:.0f}s / {duration:.0f}s")
        return segs, txts, info_obj

    # VAD needs faster-whisper's bundled silero ONNX asset; if it's missing
    # (e.g. an incomplete bundle), retry without VAD instead of failing.
    try:
        import faster_whisper as _fw
        _vad_asset = Path(_fw.__file__).resolve().parent / "assets" / "silero_vad_v6.onnx"
        _use_vad = _vad_asset.exists()
    except Exception:
        _use_vad = False
    if not _use_vad and progress_cb:
        progress_cb(0.06, "Voice-activity model not bundled here — transcribing without VAD filter…")
    segments: list[dict] = []
    parts: list[str] = []
    info = None
    try:
        try:
            segments, parts, info = _run(_use_vad)
        except media.CancelledError:
            raise
        except Exception as e:
            if _use_vad and ("silero" in str(e).lower() or "onnx" in str(e).lower()):
                if progress_cb:
                    progress_cb(0.06, "VAD model unavailable — retrying transcription without VAD…")
                segments, parts, info = _run(False)
            else:
                raise
    except media.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        raise TranscriptionError(f"Transcription failed: {e}") from e
    if progress_cb:
        progress_cb(1.0, "Transcription complete.")
    return {
        "text": " ".join(parts).strip(),
        "language": getattr(info, "language", "") or "",
        "duration": float(duration or getattr(info, "duration", 0) or 0),
        "segments": segments,
        "model": model_size,
    }


def write_transcript_files(result: dict, base_without_ext: str | Path) -> dict:
    """Write <base>_transcript.txt and <base>_transcript.srt. Returns paths."""
    base = Path(base_without_ext)
    segments = result.get("segments") or []
    # Plain text: group segments into ~30-second paragraphs.
    paras: list[str] = []
    buf: list[str] = []
    buf_start = None
    for seg in segments:
        if buf_start is None:
            buf_start = seg["start"]
        buf.append(seg["text"])
        if seg["end"] - buf_start >= 30:
            paras.append(" ".join(buf))
            buf, buf_start = [], None
    if buf:
        paras.append(" ".join(buf))
    if not paras and result.get("text"):
        paras = [result["text"]]
    txt_path = base.parent / f"{base.name}_transcript.txt"
    srt_path = base.parent / f"{base.name}_transcript.srt"
    txt_path.write_text("\n\n".join(paras) + "\n", encoding="utf-8")
    lines = []
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))
        lines.append(f"{_srt_timestamp(seg['start'])} --> {_srt_timestamp(seg['end'])}")
        lines.append(seg["text"])
        lines.append("")
    srt_path.write_text("\n".join(lines), encoding="utf-8")
    return {"txt": str(txt_path), "srt": str(srt_path)}


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()
