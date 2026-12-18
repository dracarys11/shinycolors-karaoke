#!/usr/bin/env python3
"""Route B: WhisperX Japanese wav2vec2 forced alignment on frozen events.

Conditions:
  B1 coarse : baseline window given as the alignment segment (crop-relative)
  B2 full   : whole crop as one segment (no coarse axis)
  B3 vocals : vocals stem crop, coarse window (patch11/blind01 only)

Run: <venv-whisperx>/bin/python run_whisperx.py
"""
import json
import sys
import time
from pathlib import Path

import numpy as np

import whisperx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import BENCH, align_text, crop_audio, load_benchmark, probe_duration_ms  # noqa: E402

OUT = BENCH / "runs/whisperx"


def read_wav_float32(path: Path):
    import wave

    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == 16000
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def run_condition(align_model, align_metadata, audio, crop_dur_ms, seg_start_s, seg_end_s, text):
    """Return (words, flags, error). words: crop-local char/word timings."""
    segments = [{"start": seg_start_s, "end": seg_end_s, "text": text}]
    try:
        result = whisperx.align(
            segments, align_model, align_metadata, audio, device="cpu", return_char_alignments=True
        )
        segs = result.get("segments") if isinstance(result, dict) else None
        flags = []
        words = []
        if segs:
            chars = []
            for s in segs:
                chars.extend(s.get("chars") or [])
            words = [
                {"char": c.get("char"), "start_s": c.get("start"), "end_s": c.get("end"), "score": c.get("score")}
                for c in chars
                if c.get("char") and c.get("char") != " "
            ]
        n_none = sum(1 for w in words if w["start_s"] is None or w["end_s"] is None)
        if not words:
            flags.append("NO_ALIGNED_CHARS")
        if n_none:
            flags.append(f"NULL_TIMESTAMPS x{n_none}")
        valid = [w for w in words if w["start_s"] is not None]
        starts = [w["start_s"] for w in valid]
        if any(b < a - 1e-6 for a, b in zip(starts, starts[1:])):
            flags.append("NON_MONOTONIC_STARTS")
        for w in valid:
            if w["start_s"] < -0.02 or w["end_s"] * 1000 > crop_dur_ms + 20:
                flags.append("OUT_OF_CROP_RANGE")
                break
        return words, flags, None
    except Exception as ex:  # noqa: BLE001
        return [], ["RUNTIME_ERROR"], f"{type(ex).__name__}: {str(ex)[:300]}"


def main():
    bench = load_benchmark()
    import whisperx

    t0 = time.time()
    model, metadata = whisperx.load_align_model(language_code="ja", device="cpu")
    load_s = time.time() - t0
    print(f"align model loaded in {load_s:.1f}s: {metadata.get('model_name', metadata)}")

    results = []
    for e in bench["events"]:
        rec = {"event_id": e["event_id"], "source": e["source"], "text": align_text(e["ja"]),
               "model": metadata.get("model_name", str(metadata))}
        for cond, source, coarse in (("b1_coarse_mix", "mix", True), ("b2_full_mix", "mix", False),
                                     ("b3_coarse_vocals", "vocals", True)):
            key = cond
            try:
                crop = crop_audio(e, OUT, source=source)
            except (ValueError, SystemExit):
                rec[key] = {"flags": ["VOCALS_UNAVAILABLE"]}
                continue
            crop_dur_ms = probe_duration_ms(crop)
            audio = read_wav_float32(crop)
            if coarse:
                s0 = (e["start_ms"] - e["crop_start_ms"]) / 1000
                e0 = (e["end_ms"] - e["crop_start_ms"]) / 1000
            else:
                s0, e0 = 0.0, crop_dur_ms / 1000
            t0 = time.time()
            words, flags, err = run_condition(model, metadata, audio, crop_dur_ms, s0, e0, rec["text"])
            sub = {"crop_path": str(crop.relative_to(BENCH)), "crop_dur_ms": crop_dur_ms,
                   "align_seconds": round(time.time() - t0, 2), "flags": flags}
            if err:
                sub["error"] = err
            if words:
                sub["chars_crop_local"] = words
                valid = [w for w in words if w["start_s"] is not None]
                if valid:
                    sub["start_crop_s"] = valid[0]["start_s"]
                    sub["end_crop_s"] = valid[-1]["end_s"]
                    sub["start_abs_ms"] = e["crop_start_ms"] + int(round(valid[0]["start_s"] * 1000))
                    sub["end_abs_ms"] = e["crop_start_ms"] + int(round(valid[-1]["end_s"] * 1000))
                    sub["delta_start_ms"] = sub["start_abs_ms"] - e["start_ms"]
                    sub["delta_end_ms"] = sub["end_abs_ms"] - e["end_ms"]
                    avg = sum(w["score"] for w in valid if w.get("score") is not None) / max(1, sum(1 for w in valid if w.get("score") is not None))
                    sub["avg_char_score"] = round(avg, 3)
            rec[key] = sub
            print(f"{e['event_id']} {key}: flags={flags} d=({sub.get('delta_start_ms')},{sub.get('delta_end_ms')}) score={sub.get('avg_char_score')} {err or ''}")
        results.append(rec)

    (OUT / "raw_results.json").write_text(json.dumps({"model": metadata.get("model_name", str(metadata)), "load_seconds": round(load_s, 1), "results": results}, ensure_ascii=False, indent=1))
    print(f"\ndone -> {OUT/'raw_results.json'}")


if __name__ == "__main__":
    main()
