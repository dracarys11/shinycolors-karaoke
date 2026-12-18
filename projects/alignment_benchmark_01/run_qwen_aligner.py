#!/usr/bin/env python3
"""Route C: Qwen3-ForcedAligner-0.6B (MLX) on frozen events.

Same audio crops, same confirmed text for every route. Fail-closed checks:
empty words, zero/negative duration, non-monotonic, out-of-crop, placeholder
text probe. Raw word timestamps saved verbatim; conversion to absolute ms is
a single addition (align_common.to_abs_ms).

Run: <venv-qwen>/bin/python run_qwen_aligner.py
"""
import json
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import BENCH, align_text, load_benchmark, to_abs_ms  # noqa: E402

OUT = BENCH / "runs/qwen3_aligner"


def read_wav_float32(path: Path):
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == 16000
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def check_anomalies(words, crop_dur_ms, text):
    flags = []
    if not words:
        flags.append("EMPTY_ALIGNMENT")
    n_zero = sum(1 for w in words if w.end_time - w.start_time <= 0.0)
    if n_zero:
        flags.append(f"ZERO_OR_NEG_DURATION x{n_zero}")
    starts = [w.start_time for w in words]
    if any(b < a - 1e-6 for a, b in zip(starts, starts[1:])):
        flags.append("NON_MONOTONIC_STARTS")
    for w in words:
        if w.start_time < -0.02 or w.end_time * 1000 > crop_dur_ms + 20:
            flags.append("OUT_OF_CROP_RANGE")
            break
    if words and words[-1].end_time * 1000 > crop_dur_ms + 20:
        flags.append("END_BEYOND_CROP")
    return flags


def main():
    bench = load_benchmark()
    from mlx_qwen3_asr.forced_aligner import ForcedAligner

    t0 = time.time()
    aligner = ForcedAligner()  # default Qwen/Qwen3-ForcedAligner-0.6B (local HF cache)
    load_s = time.time() - t0
    print(f"aligner loaded in {load_s:.1f}s")

    results = []
    for e in bench["events"]:
        from align_common import crop_audio, probe_duration_ms

        crop = crop_audio(e, OUT, source="mix")
        crop_dur_ms = probe_duration_ms(crop)
        audio = read_wav_float32(crop)
        text = align_text(e["ja"])
        rec = {
            "event_id": e["event_id"],
            "source": e["source"],
            "crop_path": str(crop.relative_to(BENCH)),
            "crop_dur_ms": crop_dur_ms,
            "text": text,
            "model": "Qwen/Qwen3-ForcedAligner-0.6B",
        }
        t0 = time.time()
        try:
            words = aligner.align(audio, text, "Japanese")
            rec["align_seconds"] = round(time.time() - t0, 3)
            rec["words_crop_local"] = [
                {"text": w.text, "start_s": float(w.start_time), "end_s": float(w.end_time)} for w in words
            ]
            rec["flags"] = check_anomalies(words, crop_dur_ms, text)
            if words and not any("EMPTY" in f for f in rec["flags"]):
                rec["event_start_crop_s"] = float(words[0].start_time)
                rec["event_end_crop_s"] = float(words[-1].end_time)
                rec["aligned_start_abs_ms"] = to_abs_ms(e, words[0].start_time)
                rec["aligned_end_abs_ms"] = to_abs_ms(e, words[-1].end_time)
                rec["delta_start_ms"] = rec["aligned_start_abs_ms"] - e["start_ms"]
                rec["delta_end_ms"] = rec["aligned_end_abs_ms"] - e["end_ms"]
        except Exception as ex:  # noqa: BLE001 - record real failure, continue
            rec["align_seconds"] = round(time.time() - t0, 3)
            rec["flags"] = ["RUNTIME_ERROR"]
            rec["error"] = f"{type(ex).__name__}: {ex}"
        results.append(rec)
        status = rec.get("flags") or ["OK"]
        print(f"{e['event_id']}: {len(rec.get('words_crop_local', []))} words, flags={status}, d=({rec.get('delta_start_ms')},{rec.get('delta_end_ms')})")

    (OUT / "raw_results.json").write_text(json.dumps({"model": "Qwen/Qwen3-ForcedAligner-0.6B", "load_seconds": round(load_s, 1), "results": results}, ensure_ascii=False, indent=1))
    n_ok = sum(1 for r in results if not r.get("flags"))
    print(f"\ndone: {n_ok}/{len(results)} clean, output {OUT/'raw_results.json'}")


if __name__ == "__main__":
    main()
