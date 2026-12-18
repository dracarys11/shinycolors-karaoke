#!/usr/bin/env python3
"""ALIGN-01.1 §1: condition-level success/fallback/error accounting with uniform denominators.

Definitions (fixed for all routes/conditions):
  ALIGNED_OUTPUT   : route returned at least one word/char with a timestamp
  WINDOW_FALLBACK  : WhisperX output start==segment start AND end==segment end
                     (cannot be distinguished from refusal without listening)
  SUCCESS          : ALIGNED_OUTPUT and not WINDOW_FALLBACK and not error
  ERROR            : runtime error or no output

All deltas vs EXISTING baseline timestamps = agreement, NOT accuracy (no human timing gold).
Outputs results/condition_counts.json (additive; original receipts untouched).
"""
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import BENCH, load_benchmark  # noqa: E402


def load(p):
    return json.loads((BENCH / p).read_text(encoding="utf-8"))


def main():
    bench = load_benchmark()
    by_id = {e["event_id"]: e for e in bench["events"]}
    out = {"definitions": __doc__.split("Definitions (fixed")[1].split('"""')[0].strip(),
           "note": "deltas vs existing baseline = agreement, NOT accuracy",
           "conditions": {}}

    def acc(name, rows):
        n = len(rows)
        n_out = sum(1 for r in rows if r.get("has_output"))
        n_fb = sum(1 for r in rows if r.get("fallback"))
        n_err = n - n_out
        succ = [r for r in rows if r.get("has_output") and not r.get("fallback")]
        ds = [abs(r["delta_start_ms"]) for r in succ if "delta_start_ms" in r]
        de = [abs(r["delta_end_ms"]) for r in succ if "delta_end_ms" in r]
        out["conditions"][name] = {
            "n_events": n,
            "n_aligned_output": n_out,
            "n_window_fallback": n_fb,
            "n_error_no_output": n_err,
            "n_success": len(succ),
            "success_rate": round(len(succ) / n, 3) if n else None,
            "fallback_rate": round(n_fb / n, 3) if n else None,
            "success_median_abs_delta_start_ms": statistics.median(ds) if ds else None,
            "success_p90_abs_delta_start_ms": sorted(ds)[max(0, int(len(ds) * 0.9) - 1)] if ds else None,
            "success_median_abs_delta_end_ms": statistics.median(de) if de else None,
            "success_pct_both_within_300": round(sum(1 for r in succ if "delta_start_ms" in r and abs(r["delta_start_ms"]) <= 300 and abs(r.get("delta_end_ms", 0)) <= 300) / len(succ), 3) if succ else None,
            "success_pct_start_within_100": round(sum(1 for r in succ if "delta_start_ms" in r and abs(r["delta_start_ms"]) <= 100) / len(succ), 3) if succ else None,
        }

    wx = load("runs/whisperx/raw_results.json")
    for cond in ("b1_coarse_mix", "b2_full_mix", "b3_coarse_vocals"):
        rows = []
        for r in wx["results"]:
            e = by_id[r["event_id"]]
            sub = r.get(cond)
            if not sub:
                rows.append({"event_id": r["event_id"], "has_output": False})
                continue
            if "start_abs_ms" in sub:
                seg_s = (e["start_ms"] - e["crop_start_ms"]) / 1000 if cond != "b2_full_mix" else 0.0
                seg_e = (e["end_ms"] - e["crop_start_ms"]) / 1000 if cond != "b2_full_mix" else sub["crop_dur_ms"] / 1000
                fb = abs(sub["start_crop_s"] - seg_s) < 1e-3 and abs(sub["end_crop_s"] - seg_e) < 1e-3
                rows.append({"event_id": r["event_id"], "has_output": True, "fallback": fb,
                             "delta_start_ms": sub["delta_start_ms"], "delta_end_ms": sub["delta_end_ms"],
                             "score": sub.get("avg_char_score")})
            else:
                rows.append({"event_id": r["event_id"], "has_output": False, "unavailable": sub.get("flags")})
        acc(f"whisperx|{cond}", rows)

    qw = load("runs/qwen3_aligner/raw_results.json")
    qrows = []
    total_zero_words = 0
    events_with_zero = 0
    boundary_moves = []
    for r in qw["results"]:
        e = by_id[r["event_id"]]
        words = r.get("words_crop_local") or []
        zero = [w for w in words if w["end_s"] - w["start_s"] <= 0]
        total_zero_words += len(zero)
        has_zero = len(zero) > 0
        events_with_zero += 1 if has_zero else 0
        rec = {"event_id": r["event_id"], "has_output": "aligned_start_abs_ms" in r,
               "zero_words": len(zero), "n_words": len(words)}
        if "aligned_start_abs_ms" in r:
            rec["delta_start_ms"] = r["delta_start_ms"]
            rec["delta_end_ms"] = r["delta_end_ms"]
            # sentence-level boundary validity: recompute with zero-dur words dropped
            nz = [w for w in words if w["end_s"] - w["start_s"] > 0]
            if nz:
                alt_s = e["crop_start_ms"] + int(round(nz[0]["start_s"] * 1000))
                alt_e = e["crop_start_ms"] + int(round(nz[-1]["end_s"] * 1000))
                rec["boundary_shift_if_zero_dropped_ms"] = [alt_s - r["aligned_start_abs_ms"], alt_e - r["aligned_end_abs_ms"]]
                boundary_moves.append(rec["boundary_shift_if_zero_dropped_ms"])
            # crop-start snap detector
            rec["snaps_crop_start"] = abs(r["aligned_start_abs_ms"] - e["crop_start_ms"]) <= 150
        qrows.append(rec)
    acc("qwen3_fa|full_crop_no_coarse", qrows)
    out["conditions"]["qwen3_fa|full_crop_no_coarse"].update({
        "total_zero_duration_words": total_zero_words,
        "events_with_zero_duration_words": events_with_zero,
        "events_first_word_snaps_crop_start": sum(1 for r in qrows if r.get("snaps_crop_start")),
        "sentence_boundary_shift_if_zero_words_dropped_ms_median": statistics.median([abs(m[0]) for m in boundary_moves]) if boundary_moves else None,
        "sentence_boundary_shift_if_zero_words_dropped_ms_p90": sorted(abs(m[0]) for m in boundary_moves)[max(0, int(len(boundary_moves) * 0.9) - 1)] if boundary_moves else None,
    })

    st = load("runs/stable_ts/raw_results.json")
    srows = []
    for r in st["results"]:
        rec = {"event_id": r["event_id"], "has_output": r.get("align_start_abs_ms") is not None}
        if rec["has_output"]:
            rec["delta_start_ms"] = r["align_delta_start_ms"]
            rec["delta_end_ms"] = r["align_delta_end_ms"]
            rec["zero_words"] = len([1 for f in (r.get("align_flags") or []) if "ZERO" in f])  # flag-level only
        srows.append(rec)
    acc("stable_ts_align|full_crop_no_coarse", srows)
    rrows = [{"event_id": r["event_id"], "has_output": r.get("refine_start_abs_ms") is not None,
              "moved": bool(r.get("refine_delta_start_ms") or r.get("refine_delta_end_ms"))}
             for r in st["results"]]
    acc("stable_ts_refine|coarse_window", rrows)
    out["conditions"]["stable_ts_refine|coarse_window"].update({
        "moved_at_all": sum(1 for r in rrows if r.get("moved")),
        "caveat": "refine ran with synthetic probabilities (0.9); result shows the CURRENT WIRING is inert, not that refine is worthless with real token probabilities",
    })

    (BENCH / "results/condition_counts.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    for k, v in out["conditions"].items():
        print(k, {kk: v[kk] for kk in ("n_events", "n_success", "n_window_fallback", "n_error_no_output", "success_median_abs_delta_start_ms") if kk in v})
    print("qwen zero words total:", total_zero_words, "events:", events_with_zero,
          "| boundary shift med/p90 if dropped:",
          out["conditions"]["qwen3_fa|full_crop_no_coarse"]["sentence_boundary_shift_if_zero_words_dropped_ms_median"],
          out["conditions"]["qwen3_fa|full_crop_no_coarse"]["sentence_boundary_shift_if_zero_words_dropped_ms_p90"])


if __name__ == "__main__":
    main()
