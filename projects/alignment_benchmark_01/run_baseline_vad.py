#!/usr/bin/env python3
"""Route A baseline: existing timestamps + silero VAD boundary diagnostics.

No aligner: checks each frozen event's baseline window against VAD speech
intervals computed on the SAME 16k mono source audio. Produces per-event
boundary plausibility flags and the VAD reference used by later routes.

Run: <venv-fw>/bin/python run_baseline_vad.py
"""
import json
import sys
import wave
from pathlib import Path

import numpy as np
from faster_whisper.vad import VadOptions, get_speech_timestamps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import BENCH, load_benchmark  # noqa: E402

OUT = BENCH / "runs/baseline"


def load_wav_ms(path: Path):
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        assert sr == 16000, sr
        assert w.getnchannels() == 1
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def main():
    bench = load_benchmark()
    OUT.mkdir(parents=True, exist_ok=True)
    vad_abs = {}
    srcs = {}
    for sname, s in bench["audio_sources"].items():
        audio, sr = load_wav_ms_path(Path(s["path"]))
        # NOTE: get_speech_timestamps returns FILE-LOCAL sample times -> convert ONCE
        # to absolute video time via origin (double-add guard: see tests/test_time_coords.py)
        opts = VadOptions(min_silence_duration_ms=300, speech_pad_ms=60)
        speech = get_speech_timestamps(audio, vad_options=opts, sampling_rate=16000)
        vad_abs[sname] = [
            {"start_ms": s["origin_ms"] + int(a["start"] / 16), "end_ms": s["origin_ms"] + int(a["end"] / 16)}
            for a in speech
        ]
        print(f"VAD {sname}: {len(speech)} speech segments")
    (OUT / "vad_intervals_abs.json").write_text(json.dumps(vad_abs, ensure_ascii=False, indent=1))

    results = []
    for e in bench["events"]:
        src = e["source"]
        s, t = e["start_ms"], e["end_ms"]
        segs = vad_abs[src]
        # merge into a speech mask over [s,t]
        cov = 0
        for g in segs:
            ov = min(t, g["end_ms"]) - max(s, g["start_ms"])
            if ov > 0:
                cov += ov
        dur = max(1, t - s)
        # nearest speech boundary distances
        d_start = min((abs(s - g["start_ms"]) for g in segs), default=None)
        d_start_end = min((abs(s - g["end_ms"]) for g in segs), default=None)
        d_end = min((abs(t - g["end_ms"]) for g in segs), default=None)
        d_end_start = min((abs(t - g["start_ms"]) for g in segs), default=None)
        # tail inside silence: from last speech overlap end to baseline end
        speech_overlap_ends = [min(t, g["end_ms"]) for g in segs if min(t, g["end_ms"]) > max(s, g["start_ms"])]
        tail_silence_ms = t - max(speech_overlap_ends) if speech_overlap_ends else dur
        results.append(
            {
                "event_id": e["event_id"],
                "source": src,
                "start_ms": s,
                "end_ms": t,
                "duration_ms": dur,
                "vad_speech_coverage": round(cov / dur, 3),
                "fully_in_silence": cov / dur < 0.05,
                "nearest_speech_start_to_baseline_start_ms": d_start,
                "nearest_speech_end_to_baseline_start_ms": d_start_end,
                "nearest_speech_end_to_baseline_end_ms": d_end,
                "nearest_speech_start_to_baseline_end_ms": d_end_start,
                "baseline_tail_in_silence_ms": max(0, tail_silence_ms),
                "baseline_start_before_first_speech": s < (segs[0]["start_ms"] if segs else 10**9),
                "vad_could_shift_start": d_start is not None and d_start > 300 and d_start < d_start_end,
                "vad_could_shift_end": d_end is not None and d_end > 300 and d_end < d_end_start,
            }
        )
    (OUT / "baseline_vad_checks.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))
    n_sil = sum(r["fully_in_silence"] for r in results)
    n_start_shift = sum(r["vad_could_shift_start"] for r in results)
    n_end_shift = sum(r["vad_could_shift_end"] for r in results)
    tails = sorted(r["baseline_tail_in_silence_ms"] for r in results)
    print(f"events={len(results)} fully_in_silence={n_sil} vad_could_shift_start={n_start_shift} vad_could_shift_end={n_end_shift}")
    print(f"tail-in-silence median={tails[len(tails)//2]}ms p90={tails[int(len(tails)*0.9)]}ms")


def load_wav_ms_path(path: Path):
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0, sr


if __name__ == "__main__":
    main()
