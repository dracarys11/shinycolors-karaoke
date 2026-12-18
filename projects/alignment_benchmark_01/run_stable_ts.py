#!/usr/bin/env python3
"""Route D: stable-ts (whisperless 2.19.1, faster-whisper backend) local refine/align.

Two conditions per event on the SAME crop:
  D1 align  : given text only, no coarse axis (whole crop searched)
  D2 refine : existing baseline window refined against audio (coarse axis)

Run: <venv-fw>/bin/python run_stable_ts.py
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import BENCH, align_text, crop_audio, load_benchmark, probe_duration_ms  # noqa: E402

OUT = BENCH / "runs/stable_ts"
MODEL_PATH = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"  # already cached locally


def result_dict(r):
    if r is None:
        return None
    d = r.to_dict()
    return d


def event_from_dict(d):
    """First segment start/end + first/last word of aligned/refined result (crop-local s)."""
    if d is None:
        return None, None, None
    segs = d.get("segments") or []
    if not segs:
        return None, None, None
    words = [w for s in segs for w in (s.get("words") or [])]
    return float(segs[0]["start"]), float(segs[-1]["end"]), words


def main():
    bench = load_benchmark()
    import stable_whisper

    t0 = time.time()
    model = stable_whisper.load_faster_whisper(MODEL_PATH, device="cpu", compute_type="int8")
    load_s = time.time() - t0
    print(f"model loaded in {load_s:.1f}s")

    results = []
    for e in bench["events"]:
        crop = crop_audio(e, OUT, source="mix")
        crop_dur_ms = probe_duration_ms(crop)
        text = align_text(e["ja"])
        rec = {
            "event_id": e["event_id"],
            "source": e["source"],
            "crop_path": str(crop.relative_to(BENCH)),
            "crop_dur_ms": crop_dur_ms,
            "text": text,
            "model": MODEL_PATH,
            "mode": "whisperless-2.19.1 faster-whisper backend",
        }

        # D1: align from text only
        t0 = time.time()
        try:
            r = model.align(str(crop), text=text, language="ja")
            rec["align_seconds"] = round(time.time() - t0, 2)
            d = result_dict(r)
            rec["align_raw"] = d
            s, en, words = event_from_dict(d)
            if s is not None:
                rec["align_start_crop_s"] = s
                rec["align_end_crop_s"] = en
                rec["align_start_abs_ms"] = e["crop_start_ms"] + int(round(s * 1000))
                rec["align_end_abs_ms"] = e["crop_start_ms"] + int(round(en * 1000))
                rec["align_delta_start_ms"] = rec["align_start_abs_ms"] - e["start_ms"]
                rec["align_delta_end_ms"] = rec["align_end_abs_ms"] - e["end_ms"]
                rec["align_flags"] = check_flags(d, crop_dur_ms)
            else:
                rec["align_flags"] = ["NO_SEGMENTS"]
        except Exception as ex:  # noqa: BLE001
            rec["align_seconds"] = round(time.time() - t0, 2)
            rec["align_flags"] = ["RUNTIME_ERROR"]
            rec["align_error"] = f"{type(ex).__name__}: {str(ex)[:300]}"
        print(f"{e['event_id']} align: flags={rec.get('align_flags')} d=({rec.get('align_delta_start_ms')},{rec.get('align_delta_end_ms')}) {rec.get('align_error','')}")

        # D2: refine the existing baseline window
        t0 = time.time()
        try:
            # refine() needs word timings; synthesize an even split across the baseline
            # window as a TEMPORARY alignment rep (reversible: word text list == tokenizer split)
            # NOTE: coordinates must be CROP-relative (crop t=0 == crop_start_ms),
            # not source-file local — this was caught by the OUT_OF_CROP_RANGE flag.
            base_start_s = (e["start_ms"] - e["crop_start_ms"]) / 1000
            base_end_s = (e["end_ms"] - e["crop_start_ms"]) / 1000
            base = {
                "language": "ja",
                "segments": [
                    {
                        "start": base_start_s,
                        "end": base_end_s,
                        "text": text,
                        "words": even_split_words(text, base_start_s, base_end_s),
                    }
                ],
            }
            r2 = model.refine(str(crop), stable_whisper.WhisperResult(base))
            rec["refine_seconds"] = round(time.time() - t0, 2)
            d2 = result_dict(r2)
            rec["refine_raw"] = d2
            s2, en2, words2 = event_from_dict(d2)
            if s2 is not None:
                rec["refine_start_crop_s"] = s2
                rec["refine_end_crop_s"] = en2
                rec["refine_start_abs_ms"] = e["crop_start_ms"] + int(round(s2 * 1000))
                rec["refine_end_abs_ms"] = e["crop_start_ms"] + int(round(en2 * 1000))
                rec["refine_delta_start_ms"] = rec["refine_start_abs_ms"] - e["start_ms"]
                rec["refine_delta_end_ms"] = rec["refine_end_abs_ms"] - e["end_ms"]
                rec["refine_flags"] = check_flags(d2, crop_dur_ms)
            else:
                rec["refine_flags"] = ["NO_SEGMENTS"]
        except Exception as ex:  # noqa: BLE001
            rec["refine_seconds"] = round(time.time() - t0, 2)
            rec["refine_flags"] = ["RUNTIME_ERROR"]
            rec["refine_error"] = f"{type(ex).__name__}: {str(ex)[:300]}"
        print(f"{e['event_id']} refine: flags={rec.get('refine_flags')} d=({rec.get('refine_delta_start_ms')},{rec.get('refine_delta_end_ms')}) {rec.get('refine_error','')}")

        results.append(rec)

    (OUT / "raw_results.json").write_text(json.dumps({"model": MODEL_PATH, "load_seconds": round(load_s, 1), "results": results}, ensure_ascii=False, indent=1))
    print(f"\ndone -> {OUT/'raw_results.json'}")


def even_split_words(text, start_s, end_s):
    toks = [t for t in text.replace(" ", "")]  # char-level temporary rep
    n = max(1, len(toks))
    dur = (end_s - start_s) / n
    return [
        {"word": t, "start": round(start_s + i * dur, 4), "end": round(start_s + (i + 1) * dur, 4), "probability": 0.9}
        for i, t in enumerate(toks)
    ]


def check_flags(d, crop_dur_ms):
    flags = []
    words = [w for s in (d.get("segments") or []) for w in (s.get("words") or [])]
    if not words:
        flags.append("NO_WORDS")
    zero = [w for w in words if float(w["end"]) - float(w["start"]) <= 1e-9]
    if zero:
        flags.append(f"ZERO_OR_NEG_DURATION x{len(zero)}")
    starts = [float(w["start"]) for w in words]
    if any(b < a - 1e-6 for a, b in zip(starts, starts[1:])):
        flags.append("NON_MONOTONIC_STARTS")
    for w in words:
        if float(w["start"]) < -0.02 or float(w["end"]) * 1000 > crop_dur_ms + 20:
            flags.append("OUT_OF_CROP_RANGE")
            break
    return flags


if __name__ == "__main__":
    main()
