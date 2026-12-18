#!/usr/bin/env python3
"""Precompute waveform peaks for review_audio.wav into peaks.json.

Read-only usage: opens the WAV through the existing read-only symlink
(projects/run02_ux_workbench_2026-11-06/review_audio.wav -> run_02/review_audio.wav
-> run_01/review_audio.wav -> 48k stereo source). Never copies, moves or
relinks the media file; output is a compact min/max peak JSON used by the
new workbench timeline (app/timeline.js).

Output format:
  {"sample_rate": <audio Hz>, "points_per_second": 100, "count": N,
   "duration_ms": <int>, "data": "<base64 Int16LE [min0,max0,min1,max1,...]>"}
Values are PCM amplitudes divided by 32767 and scaled to Int16 (-10000..10000
range kept as-is; simply amplitude * 10000).
"""
import array
import base64
import json
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
WAV = HERE / "review_audio.wav"
OUT = HERE / "peaks.json"
POINTS_PER_SECOND = 100


def read_wav_header(f):
    assert f.read(4) == b"RIFF", "not a RIFF file"
    f.read(4)  # riff size
    assert f.read(4) == b"WAVE"
    fmt = None
    data_offset = data_size = None
    while True:
        head = f.read(8)
        if len(head) < 8:
            break
        cid, csize = struct.unpack("<4sI", head)
        if cid == b"fmt ":
            fmt = struct.unpack("<HHIIHH", f.read(16))
            if csize > 16:
                f.seek(csize - 16, 1)
        elif cid == b"data":
            data_offset = f.tell()
            data_size = csize
            f.seek(csize, 1)
        else:
            f.seek(csize + (csize & 1), 1)
        if fmt and data_offset is not None:
            # keep scanning in case of odd padding issues; header fully read
            break
    return fmt, data_offset, data_size


def main():
    with open(WAV, "rb") as f:
        fmt, data_offset, data_size = read_wav_header(f)
        if not fmt:
            print("fmt chunk not found", file=sys.stderr)
            return 2
        audio_format, channels, rate, _, block_align, bits = fmt
        assert audio_format == 1 and bits == 16, f"expected PCM16, got format={audio_format} bits={bits}"
        bytes_per_frame = channels * 2
        total_frames = data_size // bytes_per_frame
        duration_ms = round(total_frames * 1000 / rate)
        frames_per_point = rate // POINTS_PER_SECOND
        count = total_frames // frames_per_point
        print(f"rate={rate} channels={channels} frames={total_frames} points={count} duration_ms={duration_ms}")

        f.seek(data_offset)
        out = array.array("h", bytes(4 * count))  # interleaved min,max
        half = 32767.0
        chunk_frames = 1 << 20
        point = 0
        while point < count:
            n = min(frames_per_point, (count - point) * frames_per_point)
            raw = f.read(n * bytes_per_frame)
            if len(raw) < n * bytes_per_frame:
                count = point
                out = out[: point * 2]
                break
            samples = array.array("h")
            samples.frombytes(raw)
            if channels == 2:
                mn = min(samples[0::2]) if n else 0
                mx = max(samples[0::2]) if n else 0
                mn2 = min(samples[1::2]) if n else 0
                mx2 = max(samples[1::2]) if n else 0
                mn = min(mn, mn2)
                mx = max(mx, mx2)
            else:
                mn = min(samples) if n else 0
                mx = max(samples) if n else 0
            out[point * 2] = int(mn / half * 10000)
            out[point * 2 + 1] = int(mx / half * 10000)
            point += 1
            if point % 50000 == 0:
                print(f"  {point}/{count} points", flush=True)

    data = base64.b64encode(out.tobytes()).decode("ascii")
    OUT.write_text(json.dumps({
        "sample_rate": rate,
        "channels": channels,
        "points_per_second": POINTS_PER_SECOND,
        "count": count,
        "duration_ms": duration_ms,
        "data": data,
    }, separators=(",", ":")))
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
