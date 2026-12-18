#!/usr/bin/env python3
"""ALIGN-01 unified metrics + failure atlas + review queue.

Semantics (IMPORTANT): no human timing Gold exists in this pilot. All boundary
deltas are measured against the EXISTING system's timestamps (baseline), i.e.
agreement, not accuracy-vs-truth. VAD plausibility and mechanical anomalies are
reported separately. Categories follow the task §4/§6.

Run: python3 -I compute_metrics.py
"""
import csv
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import BENCH, load_benchmark  # noqa: E402

RES = BENCH / "results"


def load(path):
    p = BENCH / path
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def vad_coverage(vad, a, b):
    cov = sum(min(b, g["end_ms"]) - max(a, g["start_ms"]) for g in vad if min(b, g["end_ms"]) > max(a, g["start_ms"]))
    return cov / max(1, b - a)


def main():
    bench = load_benchmark()
    by_id = {e["event_id"]: e for e in bench["events"]}
    vad = load("runs/baseline/vad_intervals_abs.json")
    rows = []

    def add_row(e, route, cond, aligned_start, aligned_end, flags, extra=None):
        ds = aligned_start - e["start_ms"]
        de = aligned_end - e["end_ms"]
        r = {
            "event_id": e["event_id"],
            "source": e["source"],
            "kind": e["kind"],
            "difficulty_tags": ";".join(e["difficulty_tags"]),
            "human_accepted_text": e["human_accepted"],
            "baseline_start_ms": e["start_ms"],
            "baseline_end_ms": e["end_ms"],
            "baseline_dur_ms": e["end_ms"] - e["start_ms"],
            "route": route,
            "condition": cond,
            "aligned_start_abs_ms": aligned_start,
            "aligned_end_abs_ms": aligned_end,
            "delta_start_ms": ds,
            "delta_end_ms": de,
            "abs_delta_start_ms": abs(ds),
            "abs_delta_end_ms": abs(de),
            "start_within_100ms": abs(ds) <= 100,
            "start_within_200ms": abs(ds) <= 200,
            "start_within_300ms": abs(ds) <= 300,
            "end_within_100ms": abs(de) <= 100,
            "end_within_200ms": abs(de) <= 200,
            "end_within_300ms": abs(de) <= 300,
            "both_within_300ms": abs(ds) <= 300 and abs(de) <= 300,
            "aligned_window_vad_coverage": round(vad_coverage(vad[e["source"]], aligned_start, aligned_end), 3),
            "baseline_window_vad_coverage": round(vad_coverage(vad[e["source"]], e["start_ms"], e["end_ms"]), 3),
            "flags": ";".join(flags) if flags else "",
        }
        if extra:
            r.update(extra)
        rows.append(r)

    # ---- Route A: VAD boundary correction candidates (report only; no auto-shift accepted) ----
    vads = load("runs/baseline/baseline_vad_checks.json") or []
    for r in vads:
        e = by_id[r["event_id"]]
        add_row(
            e, "A_vad_baseline", "existing_ts",
            e["start_ms"], e["end_ms"],
            (["fully_in_silence"] if r["fully_in_silence"] else [])
            + (["vad_could_shift_start"] if r["vad_could_shift_start"] else [])
            + (["vad_could_shift_end"] if r["vad_could_shift_end"] else []),
            {"vad_tail_silence_ms": r["baseline_tail_in_silence_ms"]},
        )

    # ---- Route C: Qwen ----
    q = load("runs/qwen3_aligner/raw_results.json")
    if q:
        for r in q["results"]:
            e = by_id[r["event_id"]]
            if "aligned_start_abs_ms" in r:
                add_row(e, "C_qwen3_forcedaligner", "full_crop_no_coarse",
                        r["aligned_start_abs_ms"], r["aligned_end_abs_ms"], r["flags"],
                        {"align_seconds": r.get("align_seconds")})
            else:
                add_row(e, "C_qwen3_forcedaligner", "full_crop_no_coarse",
                        e["start_ms"], e["end_ms"], r["flags"] + ["NO_ALIGNED_OUTPUT"],
                        {"error": r.get("error", "")})

    # ---- Route D: stable-ts ----
    s = load("runs/stable_ts/raw_results.json")
    if s:
        for r in s["results"]:
            e = by_id[r["event_id"]]
            if r.get("align_start_abs_ms") is not None:
                add_row(e, "D_stable_ts_align", "full_crop_no_coarse",
                        r["align_start_abs_ms"], r["align_end_abs_ms"], r.get("align_flags", []),
                        {"align_seconds": r.get("align_seconds")})
            else:
                add_row(e, "D_stable_ts_align", "full_crop_no_coarse",
                        e["start_ms"], e["end_ms"], r.get("align_flags", []) + ["NO_ALIGNED_OUTPUT"],
                        {"error": r.get("align_error", "")})
            if r.get("refine_start_abs_ms") is not None:
                add_row(e, "D_stable_ts_refine", "coarse_window",
                        r["refine_start_abs_ms"], r["refine_end_abs_ms"], r.get("refine_flags", []),
                        {"refine_seconds": r.get("refine_seconds")})
            else:
                add_row(e, "D_stable_ts_refine", "coarse_window",
                        e["start_ms"], e["end_ms"], r.get("refine_flags", []) + ["NO_ALIGNED_OUTPUT"],
                        {"error": r.get("refine_error", "")})

    # ---- Route B: WhisperX ----
    w = load("runs/whisperx/raw_results.json")
    if w:
        for r in w["results"]:
            e = by_id[r["event_id"]]
            for cond in ("b1_coarse_mix", "b2_full_mix", "b3_coarse_vocals"):
                sub = r.get(cond)
                if not sub:
                    continue
                if "start_abs_ms" in sub:
                    flags = list(sub.get("flags", []))
                    seg_s = (e["start_ms"] - e["crop_start_ms"]) / 1000 if cond != "b2_full_mix" else 0.0
                    seg_e = (e["end_ms"] - e["crop_start_ms"]) / 1000 if cond != "b2_full_mix" else sub["crop_dur_ms"] / 1000
                    if abs(sub["start_crop_s"] - seg_s) < 1e-3 and abs(sub["end_crop_s"] - seg_e) < 1e-3:
                        flags.append("WINDOW_EDGE_FALLBACK")
                    add_row(e, "B_whisperx", cond, sub["start_abs_ms"], sub["end_abs_ms"], flags,
                            {"avg_char_score": sub.get("avg_char_score"), "align_seconds": sub.get("align_seconds")})
                else:
                    add_row(e, "B_whisperx", cond, e["start_ms"], e["end_ms"], sub.get("flags", []) + ["NO_ALIGNED_OUTPUT"],
                            {"error": sub.get("error", "")})

    RES.mkdir(exist_ok=True)
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    with open(RES / "per_event_alignment.csv", "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols)
        wr.writeheader()
        wr.writerows(rows)

    # ---- aggregates per route/condition ----
    agg = {}
    for rc in sorted({(r["route"], r["condition"]) for r in rows}):
        sub = [r for r in rows if (r["route"], r["condition"]) == rc]
        ex_sub = [r for r in sub if "NO_ALIGNED_OUTPUT" not in r["flags"]]
        def pct(vals, tol):
            return round(sum(v <= tol for v in vals) / max(1, len(vals)), 3)
        ds = [r["abs_delta_start_ms"] for r in ex_sub]
        de = [r["abs_delta_end_ms"] for r in ex_sub]
        n_zero_dur = sum(1 for r in ex_sub if r["aligned_end_abs_ms"] <= r["aligned_start_abs_ms"])
        agg[f"{rc[0]}|{rc[1]}"] = {
            "n_events": len(sub),
            "n_with_aligned_output": len(ex_sub),
            "n_no_aligned_output": len(sub) - len(ex_sub),
            "median_abs_delta_start_ms": statistics.median(ds) if ds else None,
            "p90_abs_delta_start_ms": sorted(ds)[int(len(ds) * 0.9) - 1] if ds else None,
            "median_abs_delta_end_ms": statistics.median(de) if de else None,
            "p90_abs_delta_end_ms": sorted(de)[int(len(de) * 0.9) - 1] if de else None,
            "pct_start_within_100": pct(ds, 100),
            "pct_start_within_200": pct(ds, 200),
            "pct_start_within_300": pct(ds, 300),
            "pct_end_within_100": pct(de, 100),
            "pct_end_within_200": pct(de, 200),
            "pct_end_within_300": pct(de, 300),
            "pct_both_within_300": round(sum(r["both_within_300ms"] for r in ex_sub) / max(1, len(ex_sub)), 3),
            "n_zero_or_neg_duration": n_zero_dur,
            "n_any_flag": sum(1 for r in sub if r["flags"]),
            "total_align_seconds": round(sum(r.get("align_seconds", 0) or 0 for r in sub), 1),
        }
    # RTF per route: align_seconds / aligned audio seconds
    crop_secs = {e["event_id"]: e["crop_local_duration_ms"] / 1000 for e in bench["events"]}
    for key, a in agg.items():
        route = key.split("|")[0]
        ev_rows = [r for r in rows if r["route"] == route]
        audio_s = sum(crop_secs[r["event_id"]] for r in ev_rows)
        if audio_s:
            a["realtime_factor"] = round(a["total_align_seconds"] / audio_s, 3)
    boundary = {
        "semantics": "deltas are vs EXISTING baseline timestamps (agreement, NOT accuracy vs human gold); no human timing gold exists in pilot",
        "routes": agg,
        "baseline_vad_findings": {
            "events": len(vads),
            "vad_could_shift_start": sum(r["vad_could_shift_start"] for r in vads),
            "vad_could_shift_end": sum(r["vad_could_shift_end"] for r in vads),
            "median_tail_silence_ms": statistics.median([r["baseline_tail_in_silence_ms"] for r in vads]),
            "p90_tail_silence_ms": sorted(r["baseline_tail_in_silence_ms"] for r in vads)[int(len(vads) * 0.9) - 1],
        },
    }
    (RES / "boundary_metrics.json").write_text(json.dumps(boundary, ensure_ascii=False, indent=1))

    # ---- failure atlas ----
    failures = []
    for r in rows:
        ev = by_id[r["event_id"]]
        if "NO_ALIGNED_OUTPUT" in r["flags"]:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "ALIGNER_REFUSED_OR_CRASHED", "detail": r.get("error", "")})
        if "ZERO_OR_NEG_DURATION" in r["flags"]:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "ZERO_DURATION_WORD (issue #197 class)", "detail": ""})
        if "NON_MONOTONIC_STARTS" in r["flags"]:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "NON_MONOTONIC_TIMESTAMPS", "detail": ""})
        if "WINDOW_EDGE_FALLBACK" in r["flags"]:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "CLAMPED_TO_COARSE_WINDOW (no confident alignment inside)", "detail": f"score={r.get('avg_char_score')}"})
        if ev["kind"] == "reconstructed_block" and r["route"] == "C_qwen3_forcedaligner" and abs(r["delta_start_ms"]) > 300:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "PARENT_CHILD_BLOCK_SHIFT", "detail": f"delta_start={r['delta_start_ms']}"})
        if ev["kind"] == "reconstructed_block" and ev["event_id"].endswith("block-11") and "NO_ALIGNED_OUTPUT" not in r["flags"] and abs(r["delta_start_ms"]) > 300:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "SOURCE_TEXT_MISMATCH_NOT_REJECTED (placeholder text aligned anyway)", "detail": ""})
        if "overlap_window" in ev["difficulty_tags"] and abs(r["delta_start_ms"]) > 800:
            failures.append({"event_id": r["event_id"], "route": r["route"], "mechanism": "OVERLAP_MATCH_SHIFT (matched other speaker's speech in padding)", "detail": f"delta_start={r['delta_start_ms']}"})
    (RES / "failure_cases.json").write_text(json.dumps(failures, ensure_ascii=False, indent=1))

    # ---- review queue (needs human listening) ----
    queue = []
    seen = set()
    for r in rows:
        ev = by_id[r["event_id"]]
        reasons = []
        if r["route"] == "A_vad_baseline":
            continue  # Route A row is diagnostic, not a candidate
        if r["abs_delta_start_ms"] > 300 or r["abs_delta_end_ms"] > 300:
            reasons.append(f"disagrees_with_baseline>300ms (d=({r['delta_start_ms']},{r['delta_end_ms']}))")
        if r["flags"]:
            reasons.append("flags:" + r["flags"])
        if ev["kind"] == "reconstructed_block":
            reasons.append("parent_child_block")
        if "overlap_window" in ev["difficulty_tags"]:
            reasons.append("overlap_window")
        if not reasons:
            continue
        key = ev["event_id"]
        entry = next((x for x in queue if x["event_id"] == key), None)
        if entry is None:
            entry = {
                "event_id": key,
                "source": ev["source"],
                "ja": ev["ja"],
                "zh": ev["zh"],
                "baseline_start_ms": ev["start_ms"],
                "baseline_end_ms": ev["end_ms"],
                "human_accepted_text": ev["human_accepted"],
                "difficulty_tags": ev["difficulty_tags"],
                "route_reports": [],
            }
            queue.append(entry)
        entry["route_reports"].append({"route": r["route"], "condition": r["condition"], "aligned": [r["aligned_start_abs_ms"], r["aligned_end_abs_ms"]], "delta": [r["delta_start_ms"], r["delta_end_ms"]], "reasons": reasons})
    (BENCH / "REVIEW_QUEUE.json").write_text(json.dumps({"schema": "align01-review-queue-v1", "n_events": len(queue), "events": queue}, ensure_ascii=False, indent=1))

    print(f"rows={len(rows)} routes={sorted({r['route'] for r in rows})}")
    print(f"failure cases={len(failures)}; review queue events={len(queue)}")
    for k, a in agg.items():
        print(f"{k}: n={a['n_events']} med_dstart={a['median_abs_delta_start_ms']} p90_dstart={a['p90_abs_delta_start_ms']} both300={a['pct_both_within_300']} flags={a['n_any_flag']} rtf={a.get('realtime_factor')}")


if __name__ == "__main__":
    main()
