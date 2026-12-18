#!/usr/bin/env python3
"""ALIGN-01 common infrastructure: frozen benchmark loading, crop cutting, time coords.

Time-coordinate contract (must match FROZEN_BENCHMARK.json):
  abs_ms      : source-video absolute time (canonical)
  local_ms    : abs_ms - audio_origin_ms        (position in the 300s source wav)
  crop_local  : position inside a per-event crop wav
  conversion  : abs = crop_start_abs + crop_local_ms   (exactly ONE addition)
"""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "projects/alignment_benchmark_01"
FFMPEG = "/opt/homebrew/bin/ffmpeg"

VOCALS_STEM = ROOT / "projects/m2_speaker_patch11_2026-10-30/diarization/day1_vocals_16k_mono.wav"
VOCALS_STEM_ORIGIN_MS = 277640  # stem covers abs 04:37.640-60:10.872
VOCALS_STEM_END_MS = 277640 + 3333232  # 3610872; Blind01 (65:20+) is NOT covered


def load_benchmark():
    return json.loads((BENCH / "FROZEN_BENCHMARK.json").read_text(encoding="utf-8"))


def crop_audio(event, route_dir: Path, source: str = "mix", sr: int = 16000) -> Path:
    """Cut [crop_start_ms, crop_end_ms) of the source wav into route_dir/audio/<id>.wav.

    Returns the crop path. source='mix' uses the frozen benchmark audio;
    source='vocals' uses the day1 vocals stem (only for patch11/blind01).
    """
    if source == "vocals":
        if event["source"] == "real05":
            raise ValueError("no vocals stem for real05 range")
        if event["crop_end_ms"] > VOCALS_STEM_END_MS:
            raise ValueError(f"vocals stem does not cover {event['crop_end_ms']} (stem ends {VOCALS_STEM_END_MS})")
        src = str(VOCALS_STEM)
        crop_local = event["crop_start_ms"] - VOCALS_STEM_ORIGIN_MS
        dur = event["crop_end_ms"] - event["crop_start_ms"]
    else:
        src = event["audio"]
        crop_local = event["crop_local_start_ms"]
        dur = event["crop_local_duration_ms"]
    out_dir = route_dir / "audio" / source
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{event['event_id']}.wav"
    if out.exists():
        return out
    cmd = [
        FFMPEG, "-y", "-loglevel", "error",
        "-ss", f"{crop_local / 1000:.3f}", "-t", f"{dur / 1000:.3f}",
        "-i", src, "-ar", str(sr), "-ac", "1", "-c:a", "pcm_s16le", str(out),
    ]
    subprocess.run(cmd, check=True)
    return out


def crop_offset_abs_ms(event, source: str = "mix") -> int:
    """Absolute source-video time of the crop's t=0. Add aligner seconds ONCE."""
    if source == "vocals":
        return event["crop_start_ms"]
    return event["crop_start_ms"]


def to_abs_ms(event, crop_local_seconds: float, source: str = "mix") -> int:
    """Single, testable conversion: crop-local seconds -> absolute ms."""
    return int(round(crop_offset_abs_ms(event, source) + crop_local_seconds * 1000))


def align_text(ja: str) -> str:
    """Alignment representation: join hard newlines with a space (lossless reverse map:
    every ' ' in output was either an original space or a newline)."""
    return " ".join(line.strip() for line in (ja or "").split("\n") if line.strip())


def probe_duration_ms(path: Path) -> int:
    out = subprocess.run(
        ["/opt/homebrew/bin/ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, check=True)
    return int(round(float(out.stdout.strip()) * 1000))
