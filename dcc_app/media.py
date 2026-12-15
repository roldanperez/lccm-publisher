"""FFmpeg/FFprobe wrapper: probe, waveform peaks, video trim and podcast MP3 export."""
from __future__ import annotations

import json
import math
import re
import struct
import subprocess
from pathlib import Path
from typing import Callable

from . import config

ProgressCb = Callable[[float, str], None]
_TIME_RE = re.compile(r"time=(\d+):(\d+):([\d.]+)")


class MediaError(RuntimeError):
    pass


class CancelledError(Exception):
    pass


def _require(tool: str) -> str:
    path = config.find_tool(tool)
    if not path:
        raise MediaError(
            f"'{tool}' was not found. Install it with: winget install Gyan.FFmpeg "
            f"(or yt-dlp: pip install yt-dlp), then restart the app.")
    return path


def format_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0))
    total_ms = int(round(seconds * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def format_duration_short(seconds: float) -> str:
    seconds = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(text: str) -> float:
    """Accept 'hh:mm:ss[.mmm]', 'mm:ss', or plain seconds."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Time is empty.")
    parts = text.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"Cannot parse time: {text!r} (use HH:MM:SS)") from None
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    raise ValueError(f"Cannot parse time: {text!r} (use HH:MM:SS)")


def probe(path: str | Path) -> dict:
    ffprobe = _require("ffprobe")
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", **config.no_window_kwargs())
    if proc.returncode != 0:
        raise MediaError(f"Could not read media file:\n{proc.stderr.strip()[-800:]}")
    data = json.loads(proc.stdout)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    try:
        duration = float(fmt.get("duration") or video.get("duration") or audio.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    size = 0
    try:
        size = int(fmt.get("size") or Path(path).stat().st_size)
    except OSError:
        pass
    return {
        "duration": duration,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "video_codec": video.get("codec_name", ""),
        "audio_codec": audio.get("codec_name", ""),
        "format_name": fmt.get("format_name", ""),
        "size_bytes": size,
        "bitrate": int(fmt.get("bit_rate") or 0) if str(fmt.get("bit_rate") or "").isdigit() else 0,
    }


def compute_waveform_peaks(path: str | Path, duration: float,
                           progress_cb: ProgressCb | None = None,
                           should_cancel: Callable[[], bool] | None = None) -> list[float]:
    """Stream-decode audio at 8 kHz mono and return one peak (0..1) per bucket.

    Bucket count scales with duration (about 2 buckets/second, min 200, max 6000)
    which is plenty for a trim timeline and keeps memory bounded.
    """
    ffmpeg = _require("ffmpeg")
    duration = float(duration or 0)
    if duration <= 0:
        duration = probe(path)["duration"]
    if duration <= 0:
        return []
    buckets = int(min(6000, max(200, duration * 2)))
    samples_per_bucket = max(1, int(8000 * duration / buckets))
    peaks = [0.0] * len(range(0, int(duration * 8000) + 1, samples_per_bucket))
    proc = subprocess.Popen(
        [ffmpeg, "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "8000",
         "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **config.no_window_kwargs())
    assert proc.stdout is not None
    idx = 0
    bucket_max = 0.0
    in_bucket = 0
    total_samples = int(duration * 8000)
    seen = 0
    try:
        while True:
            if should_cancel and should_cancel():
                proc.terminate()
                raise CancelledError("Cancelled.")
            chunk = proc.stdout.read(8192)  # 4096 samples
            if not chunk:
                break
            n = len(chunk) // 2
            samples = struct.unpack(f"<{n}h", chunk[: n * 2])
            for s in samples:
                v = abs(s) / 32768.0
                if v > bucket_max:
                    bucket_max = v
                in_bucket += 1
                seen += 1
                if in_bucket >= samples_per_bucket:
                    if idx < len(peaks):
                        peaks[idx] = bucket_max
                        idx += 1
                    bucket_max = 0.0
                    in_bucket = 0
            if progress_cb and total_samples:
                progress_cb(min(0.99, seen / total_samples), "Analyzing audio waveform…")
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except Exception:
            pass
    if in_bucket and idx < len(peaks):
        peaks[idx] = bucket_max
    if progress_cb:
        progress_cb(1.0, "Waveform ready.")
    return peaks or [0.0] * buckets


def _run_ffmpeg(cmd: list[str], duration: float | None,
                progress_cb: ProgressCb | None, label: str,
                should_cancel: Callable[[], bool] | None = None) -> None:
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **config.no_window_kwargs())
    assert proc.stderr is not None
    try:
        # Binary readline avoids text-mode pipe buffering delaying progress.
        while True:
            raw = proc.stderr.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            if should_cancel and should_cancel():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise CancelledError("Export cancelled.")
            if progress_cb and duration:
                m = _TIME_RE.search(line)
                if m:
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    progress_cb(min(0.999, t / duration), label)
        proc.wait(timeout=30)
    except CancelledError:
        raise
    if proc.returncode != 0:
        raise MediaError(f"FFmpeg failed ({label.lower()}):\n(see log for details)")


def _clear_partial(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass


def trim_video(src: str | Path, dst: str | Path, start: float, end: float,
               accurate: bool = True, title: str = "",
               progress_cb: ProgressCb | None = None,
               should_cancel: Callable[[], bool] | None = None) -> Path:
    """Trim video. accurate=True re-encodes (frame-accurate, slower);
    accurate=False stream-copies (fast, starts at nearest keyframe before `start`)."""
    ffmpeg = _require("ffmpeg")
    src, dst = Path(src), Path(dst)
    duration = max(0.1, float(end) - float(start))
    dst.parent.mkdir(parents=True, exist_ok=True)
    if accurate:
        cmd = [ffmpeg, "-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{duration:.3f}",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    else:
        cmd = [ffmpeg, "-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{duration:.3f}",
               "-c", "copy", "-movflags", "+faststart"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    cmd.append(str(dst))
    _run_ffmpeg(cmd, duration, progress_cb, "Trimming video…", should_cancel)
    _clear_partial(dst)
    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaError("Video export produced no file. Try the accurate (re-encode) mode.")
    return dst


def export_audio_mp3(src: str | Path, dst: str | Path, start: float, end: float,
                     bitrate: str = "128k", loudnorm: bool = True,
                     title: str = "", artist: str = "",
                     progress_cb: ProgressCb | None = None,
                     should_cancel: Callable[[], bool] | None = None) -> Path:
    """Export trimmed MP3 for the podcast, optionally loudness-normalized
    to about -16 LUFS (podcast standard, single-pass)."""
    ffmpeg = _require("ffmpeg")
    src, dst = Path(src), Path(dst)
    duration = max(0.1, float(end) - float(start))
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{duration:.3f}",
           "-vn", "-c:a", "libmp3lame", "-b:a", bitrate]
    if loudnorm:
        cmd += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    cmd += ["-ar", "44100"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    if artist:
        cmd += ["-metadata", f"artist={artist}"]
    cmd.append(str(dst))
    _run_ffmpeg(cmd, duration, progress_cb, "Exporting podcast MP3…", should_cancel)
    _clear_partial(dst)
    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaError("Audio export produced no file.")
    return dst


def make_thumbnail(src: str | Path, dst: str | Path, at_seconds: float = 5.0) -> Path | None:
    ffmpeg = config.find_tool("ffmpeg")
    if not ffmpeg:
        return None
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [ffmpeg, "-y", "-ss", f"{max(0.0, at_seconds):.1f}", "-i", str(src),
         "-frames:v", "1", "-q:v", "4", str(dst)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, **config.no_window_kwargs())
    return dst if proc.returncode == 0 and dst.exists() else None


def waveform_cache_path(path: str | Path) -> Path:
    import hashlib
    p = Path(path)
    try:
        st = p.stat()
        key = hashlib.md5(f"{p.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
    except OSError:
        key = hashlib.md5(str(p).encode()).hexdigest()
    return config.CACHE_DIR / f"wave_{key}.json"


def load_cached_peaks(path: str | Path) -> list[float] | None:
    f = waveform_cache_path(path)
    if f.exists():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            peaks = data.get("peaks") or []
            return [float(x) for x in peaks] or None
        except (OSError, ValueError, TypeError):
            return None
    return None


def save_peaks_cache(path: str | Path, peaks: list[float]) -> None:
    try:
        config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        waveform_cache_path(path).write_text(json.dumps({"peaks": peaks}), encoding="utf-8")
    except OSError:
        pass


def choose_unique_path(dst: str | Path) -> Path:
    dst = Path(dst)
    if not dst.exists():
        return dst
    stem, suffix, parent = dst.stem, dst.suffix, dst.parent
    for i in range(2, 1000):
        cand = parent / f"{stem} ({i}){suffix}"
        if not cand.exists():
            return cand
    return dst
