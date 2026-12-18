#!/usr/bin/env python3
"""ALIGN-01 benchmark freeze.

Freezes the pilot event set from three sources with verified audio:
  real05  : Real05 PreGold candidate (human-accepted text, ASR-derived timing)
  patch11 : frozen cumulative Gold cues inside Batch01 4:37.640-9:37.640
  blind01 : multitrack overlap-window events 65:20.872-70:20.872

Categories per ALIGN-01 §4:
  A = human-confirmed TEXT (timing NOT independently re-measured)
  B = human-confirmed TIME boundary (only 4 known HUMAN6 edits -> anchor list)
  C = historical machine timestamps (existing-system baseline)

Read-only inputs; all outputs under projects/alignment_benchmark_01/.
No model calls, no network.
"""
import hashlib
import json
import re
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "projects/alignment_benchmark_01"
PAD_MS = 2000  # crop padding on both sides for every aligner

SOURCES = {
    "real05": {
        "audio": ROOT / "projects/m2_qa_agent_runs/M2AiFirstPilot20261103Real05/20261103T041152715625Z/review_audio.wav",
        "origin_ms": 4530872,
        "end_ms": 4830872,
        "label": "Real05 PreGold segment 75:30.872-80:30.872",
    },
    "patch11": {
        "audio": ROOT / "work/audio/day1_q1/review_04m37s640_to_09m37s640_16k_mono.wav",
        "origin_ms": 277640,
        "end_ms": 577640,
        "label": "Patch11 Batch01 frozen-gold segment 04:37.640-09:37.640",
    },
    "blind01": {
        "audio": ROOT / "projects/blind_material_confirmation_2026-10-28/blind01_65m20s872-70m20s872_300s.wav",
        "origin_ms": 3920872,
        "end_ms": 4220872,
        "label": "Blind01 multitrack segment 65:20.872-70:20.872",
    },
}


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_srt(p: Path):
    txt = p.read_text(encoding="utf-8-sig")
    cues = []
    for b in re.split(r"\n\s*\n", txt.strip()):
        lines = b.strip().split("\n")
        if len(lines) >= 3:

            def ms(t):
                h, m, s = t.replace(",", ".").split(":")
                return int((int(h) * 3600 + int(m) * 60 + float(s)) * 1000)

            a, z = lines[1].split(" --> ")
            cues.append({"idx": int(lines[0].strip()), "start_ms": ms(a), "end_ms": ms(z), "text": "\n".join(lines[2:])})
    return cues


def main():
    events = []
    audios = {}

    # ---- real05 ----
    src = SOURCES["real05"]
    preg = json.loads((ROOT / "projects/real05_human_work_preservation_20261105/pregold_final/Real05_PreGold_5min.candidate.json").read_text())
    evs = preg["events"]
    subs = [e for e in evs if e.get("kind") == "subtitle"]
    acc = [e for e in subs if (e.get("original_human_record") or {}).get("human_accepted")]

    def dur(e):
        return (e["end_ms"] - e["start_ms"]) / 1000

    def cps(e):  # chars per second (normalized ja: drop spaces/punct)
        ja = e.get("ja") or ""
        n = len([c for c in ja if not c.isspace()])
        d = dur(e)
        return n / d if d > 0.05 else 99.0

    # stratified: 3 short (<0.8s), 3 normal (1-2.5s), 1 long (>4s), 1 fast (>=6 cps)
    shorts = sorted([e for e in acc if dur(e) < 0.8], key=dur)[:3]
    normals_pool = sorted([e for e in acc if 1.0 <= dur(e) <= 2.5], key=dur)
    normals = normals_pool[len(normals_pool) // 2 : len(normals_pool) // 2 + 3] or normals_pool[:3]
    longs = sorted([e for e in acc if dur(e) > 4.0], key=dur, reverse=True)[:1]
    fasts = sorted([e for e in acc if dur(e) >= 1.0], key=cps, reverse=True)[:1]
    chosen_real05 = {e["event_id"] for e in shorts + normals + longs + fasts}
    tags_real05 = {}
    for e in shorts:
        tags_real05[e["event_id"]] = ["short_response"]
    for e in normals:
        tags_real05[e["event_id"]] = ["normal_sentence"]
    for e in longs:
        tags_real05[e["event_id"]] = ["long_sentence"]
    for e in fasts:
        tags_real05[e["event_id"]] = ["fast_speech"]

    # candidate (non-accepted) contrast events: 2 medium-duration
    cands = [e for e in subs if e["event_id"] not in chosen_real05 and 1.0 <= dur(e) <= 3.0]
    cands = cands[len(cands) // 3 : len(cands) // 3 + 2]
    for e in cands:
        chosen_real05.add(e["event_id"])
        tags_real05[e["event_id"]] = ["candidate_not_human_accepted"]

    # AGY seam zone (Fast-JA/QA remedy 10s windows) - mark real05 events overlapping
    # known AGY audio evidence windows if present in review_base
    rb = json.loads((ROOT / "projects/m2_qa_agent_runs/M2AiFirstPilot20261103Real05/20261103T041152715625Z/review_base.json").read_text())
    agy_windows = []
    for e in rb.get("events", []):
        for k, v in (e.get("evidence") or {}).items():
            if "agy" in k:
                for m in re.finditer(r"\[(\d+)[–-](\d+)", str(v)):
                    agy_windows.append((int(m.group(1)), int(m.group(2))))
    for e in subs:
        if e["event_id"] not in chosen_real05:
            continue
        for a, b in agy_windows:
            if e["start_ms"] < b and e["end_ms"] > a:
                tags_real05.setdefault(e["event_id"], []).append("agy_window_zone")
                break

    # parent-child blocks of #046
    blocks = [e for e in evs if e.get("kind") == "reconstructed_block"]
    for e in blocks:
        chosen_real05.add(e["event_id"])
        tags_real05[e["event_id"]] = ["parent_child_block"]
        if e["event_id"].endswith("-046-block-11"):
            tags_real05[e["event_id"]].append("placeholder_probe")

    for e in sorted(chosen_real05):
        pass
    by_id = {e["event_id"]: e for e in evs}
    for eid in sorted(chosen_real05):
        e = by_id[eid]
        hr = e.get("original_human_record") or {}
        events.append(
            {
                "event_id": eid,
                "source": "real05",
                "kind": e.get("kind"),
                "start_ms": e["start_ms"],
                "end_ms": e["end_ms"],
                "ja": e.get("ja"),
                "zh": e.get("zh"),
                "text_category": "A" if hr.get("human_accepted") else ("A?" if e.get("kind") == "subtitle" else "PROBE"),
                "timing_category": "C",
                "baseline_provenance": "real05 pregold candidate (ASR-derived; human accepted text, timing not re-measured)"
                if e.get("kind") == "subtitle"
                else "real05 reconstructed block (human restructured)",
                "human_accepted": bool(hr.get("human_accepted")),
                "difficulty_tags": tags_real05.get(eid, []),
                "notes": hr.get("notes", ""),
            }
        )

    # ---- patch11 (frozen gold cues) ----
    src = SOURCES["patch11"]
    cues = [c for c in parse_srt(ROOT / "deliverables/day1_q1_m2_2026-10-25/batch_08_frozen_2026-10-27/Day1_Q1_cumulative_HumanAccepted.srt") if src["origin_ms"] <= c["start_ms"] < src["end_ms"]]
    step = max(1, len(cues) // 6)
    picks = cues[::step][:6]
    # add one short and one long
    shorts = sorted([c for c in cues if (c["end_ms"] - c["start_ms"]) < 800], key=lambda c: c["end_ms"] - c["start_ms"])[:1]
    longs = sorted([c for c in cues if (c["end_ms"] - c["start_ms"]) > 4500], key=lambda c: c["end_ms"] - c["start_ms"], reverse=True)[:1]
    for c in shorts + longs:
        if c not in picks:
            picks.append(c)
    for c in picks:
        tags = ["frozen_gold_baseline"]
        d = (c["end_ms"] - c["start_ms"]) / 1000
        if d < 0.8:
            tags.append("short_response")
        if d > 4.5:
            tags.append("long_sentence")
        events.append(
            {
                "event_id": f"gold-{c['idx']}",
                "source": "patch11",
                "kind": "subtitle",
                "start_ms": c["start_ms"],
                "end_ms": c["end_ms"],
                "ja": c["text"].split("\n")[0],
                "zh": c["text"].split("\n")[1] if len(c["text"].split("\n")) > 1 else "",
                "text_category": "A",
                "timing_category": "C",
                "baseline_provenance": "frozen cumulative Gold 8c51d792 (human-accepted production; timing from ASR, human accepted via review, not boundary re-measured)",
                "human_accepted": True,
                "difficulty_tags": tags,
                "notes": "",
            }
        )

    # ---- blind01 (overlap windows) ----
    src = SOURCES["blind01"]
    wins = json.loads((ROOT / "projects/m2_qa_agent_runs/Blind01/patch10_grouped_review_02_multitrack/待核重叠组与关系清单.json").read_text())["windows"]
    rb01 = json.loads((ROOT / "projects/m2_qa_agent_runs/Blind01/patch10_grouped_review_02_multitrack/review_base.json").read_text())
    ev01 = {e["id"]: e for e in rb01["events"]}
    overlap_wins = [w for w in wins if w.get("overlap_relation_count", 0) >= 2][:3]
    if len(overlap_wins) < 3:
        overlap_wins = [w for w in wins if w.get("overlap_relation_count", 0) >= 1][:3]
    for w in overlap_wins:
        for eid in w["event_ids"]:
            e = ev01.get(eid)
            if not e:
                continue
            tags = ["overlap_window"]
            if e.get("timing_precision") == "agy_estimated_sentence_time":
                tags.append("agy_estimated_timing")
            events.append(
                {
                    "event_id": eid,
                    "source": "blind01",
                    "kind": "subtitle",
                    "start_ms": e["start_ms"],
                    "end_ms": e["end_ms"],
                    "ja": e.get("ja"),
                    "zh": e.get("zh"),
                    "text_category": "A?",  # candidate text, not human accepted
                    "timing_category": "C",
                    "baseline_provenance": f"Blind01 candidate (timing_precision={e.get('timing_precision')})",
                    "human_accepted": False,
                    "difficulty_tags": tags,
                    "notes": "",
                }
            )

    # finalize: add crops + local times + hashes
    for sname, s in SOURCES.items():
        audios[sname] = {"path": str(s["audio"]), "origin_ms": s["origin_ms"], "end_ms": s["end_ms"], "label": s["label"]}

    for e in events:
        s = SOURCES[e["source"]]
        e["audio"] = str(s["audio"])
        e["audio_origin_ms"] = s["origin_ms"]
        e["local_start_ms"] = e["start_ms"] - s["origin_ms"]
        e["local_end_ms"] = e["end_ms"] - s["origin_ms"]
        e["crop_start_ms"] = max(s["origin_ms"], e["start_ms"] - PAD_MS)
        e["crop_end_ms"] = min(s["end_ms"], e["end_ms"] + PAD_MS)
        e["crop_local_start_ms"] = e["crop_start_ms"] - s["origin_ms"]
        e["crop_local_end_ms"] = e["crop_end_ms"] - s["origin_ms"]
        e["crop_local_duration_ms"] = e["crop_end_ms"] - e["crop_start_ms"]
        e["ja_sha256"] = hashlib.sha256((e["ja"] or "").encode("utf-8")).hexdigest()
        e["baseline_duration_ms"] = e["end_ms"] - e["start_ms"]

    for sname, s in SOURCES.items():
        assert s["audio"].exists(), s["audio"]
        audios[sname]["sha256"] = sha256_file(s["audio"])

    frozen = {
        "schema": "align01-frozen-benchmark-v1",
        "frozen_at": "2026-11-08",
        "pad_ms": PAD_MS,
        "time_coordinate_contract": {
            "absolute_ms": "source-video absolute time (canonical)",
            "local_ms": "absolute_ms - audio_origin_ms (position inside the 300s source wav)",
            "crop_local_ms": "position inside a per-event crop wav cut at [crop_start_ms, crop_end_ms)",
            "rule": "every aligner must return crop-local times; convert once via abs = audio_origin_ms + crop_local_ms; double-add is a bug (see tests/test_time_coords.py)",
        },
        "categories": {
            "A": "human-confirmed Japanese text (timing not independently re-measured)",
            "C": "historical machine timestamps used as existing-system baseline only",
            "B": "human-confirmed time boundary - see TIME_ANCHORS_PENDING.json (only 4 HUMAN6 edits exist in repo)",
        },
        "audio_sources": audios,
        "counts": {
            "total": len(events),
            "by_source": {s: sum(1 for e in events if e["source"] == s) for s in SOURCES},
            "human_accepted_text": sum(1 for e in events if e["human_accepted"]),
        },
        "events": events,
    }
    (OUT / "FROZEN_BENCHMARK.json").write_text(json.dumps(frozen, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(OUT / "benchmark_manifest.jsonl", "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n")

    durs = [e["baseline_duration_ms"] / 1000 for e in events if e["kind"] == "subtitle"]
    print(f"frozen {len(events)} events; sources={frozen['counts']['by_source']}; human_accepted_text={frozen['counts']['human_accepted_text']}")
    print(f"subtitle dur median={statistics.median(durs):.2f}s min={min(durs):.2f} max={max(durs):.2f}")
    for a, v in audios.items():
        print(f"  audio[{a}] sha256={v['sha256'][:16]}... origin={v['origin_ms']}")


if __name__ == "__main__":
    main()
