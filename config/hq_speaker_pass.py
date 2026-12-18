"""Fast-to-HQ speaker pass, visual acceptance, and delivery readback."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_VIDEO = "HQ_日中分人观看版.mp4"
WATCH_ASS = "人物分轨_观看轴.ass"
SOURCE_ASS = "人物分轨_原片轴.ass"
REVIEW_SAMPLES = "hq_review_samples.json"
ACCEPTANCE_RECEIPT = "hq_acceptance.json"
READBACK_RECEIPT = "hq_readback.json"

DEFAULT_PROFILE = {
    "resolution": {"width": 1280, "height": 720},
    "fonts": {"ja": "Hiragino Sans", "zh": "PingFang SC"},
    "font_size": {"ja": 29, "zh": 25},
    "outline": {"ja": 2.2, "zh": 2.2},
    "margin_l": 52,
    "margin_r": 52,
    "bottom_margin_v": 28,
    "band_height_v": 110,
}


def resolve_path(root: Path, raw: str | Path) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (root / path)


def load_manifest(manifest_path: Path, root: Path | None = None) -> dict:
    manifest_file = manifest_path.resolve()
    data = json.loads(manifest_file.read_text(encoding="utf-8"))
    base_root = root.resolve() if root else Path.cwd().resolve()
    data["_root"] = base_root
    data["_manifest_path"] = manifest_file
    return data


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_receipt(path: Path, value: dict) -> None:
    with tempfile.TemporaryDirectory(prefix=".hq-receipt-", dir=path.parent) as scratch:
        candidate = Path(scratch) / path.name
        _write_json(candidate, value)
        candidate.replace(path)


def _covered_section(row: dict, ranges: list[tuple[int, int, int]]):
    return next(
        (sec for sec in ranges if sec[0] <= row["start_ms"] < row["end_ms"] <= sec[1]),
        None,
    )


def _ranges_tuples(manifest: dict) -> list[tuple[int, int, int]]:
    return [
        (int(r["source_start_ms"]), int(r["source_end_ms"]), int(r["watch_start_ms"]))
        for r in manifest["ranges"]
    ]


def build_seed_events(manifest: dict) -> tuple[dict[str, dict], list[dict]]:
    root: Path = manifest["_root"]
    base_rows = [
        row
        for rel in manifest["fast_cues"]
        for row in _read_json(resolve_path(root, rel))
    ]
    base = {row["id"]: row for row in base_rows}
    if len(base) != len(base_rows):
        raise ValueError("Duplicate cue id found across fast_cues")

    supplement = manifest.get("supplement_events")
    if supplement:
        sample = _read_json(resolve_path(root, supplement["path"]))
        replace_ids = set(sample.get("existing_fast_rows", []))
        seed = [r for r in base_rows if r["id"] not in replace_ids] + list(sample.get("events", []))
    else:
        seed = list(base_rows)
    seed.sort(key=lambda x: (x["start_ms"], x["end_ms"], x["id"]))
    return base, seed


def _clipped_ranges(rs, lo: int, hi: int):
    merged = []
    for x, y in sorted(rs):
        x, y = max(lo, x), min(hi, y)
        if x >= y:
            continue
        if merged and x <= merged[-1][1] and max(merged[-1][1], y) - merged[-1][0] <= 43000:
            merged[-1] = (merged[-1][0], max(merged[-1][1], y))
        else:
            merged.append((x, y))
    return merged


def run_evidence(manifest: dict, work_dir: Path, evidence_dir: Path) -> dict:
    import numpy as np
    import soundfile as sf

    root: Path = manifest["_root"]
    sid_cfg = manifest["sid_reference"]
    ref_root = resolve_path(root, sid_cfg["root"])
    if str(ref_root) not in sys.path:
        sys.path.insert(0, str(ref_root))
    from common import eres_v2_embedding, load_eres_v2
    from scoring import build_reference, score_vector

    ranges = [(a, b) for a, b, _ in _ranges_tuples(manifest)]
    source_video = resolve_path(root, manifest["source_video"])
    names = manifest["cast"]
    roles = {v: k for k, v in names.items()}

    _, seed = build_seed_events(manifest)
    old_gaps = []
    audit_path = manifest.get("supplement_events", {}).get("audit_path")
    if audit_path:
        audit_data = _read_json(resolve_path(root, audit_path))
        old_gaps = [x for y in audit_data.values() for x in y.get("unreferenced_old", [])]

    focus = {r["id"] for r in seed if r.get("speaker") not in roles}
    for i, r in enumerate(seed):
        for s in seed[i + 1 :]:
            if s["start_ms"] >= r["end_ms"]:
                break
            if min(r["end_ms"], s["end_ms"]) - r["start_ms"] >= 200:
                focus.update((r["id"], s["id"]))

    windows = [(r["start_ms"] - 3200, r["end_ms"] + 3200) for r in seed if r["id"] in focus]
    windows.extend((r["start_ms"] - 2000, r["end_ms"] + 2300) for r in old_gaps)
    checks = [(n, a, b) for n, (lo, hi) in enumerate(ranges) for a, b in _clipped_ranges(windows, lo, hi)]
    focus_exact = {r["id"]: r for r in seed if r["id"] in focus}

    evidence_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    _write_json(evidence_dir / "hq_seed.json", seed)

    ffmpeg = manifest.get("ffmpeg", "ffmpeg")
    start = time.monotonic()
    audio = []
    for i, (a, b) in enumerate(ranges):
        f = work_dir / f"segment-{i}.wav"
        subprocess.run(
            [
                ffmpeg, "-nostdin", "-v", "error", "-y",
                "-ss", str(a / 1000), "-i", str(source_video),
                "-map", "0:a:0", "-t", str((b - a) / 1000),
                "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(f),
            ],
            check=True,
        )
        v, sr = sf.read(f, dtype="float32")
        expected = (b - a) * 16
        assert sr == 16000 and 0 <= expected - len(v) <= 481
        audio.append(np.pad(v, (0, expected - len(v))))
    load_time = time.monotonic() - start

    overlap_cfg = _read_json(resolve_path(root, manifest["overlap_config"]))["diarize"]
    weights = Path(overlap_cfg["model"]["weights_path"])
    if not weights.is_absolute():
        weights = root / weights
    assert hashlib.file_digest(weights.open("rb"), "sha256").hexdigest() == overlap_cfg["model"]["weights_sha256"]
    nemo_bin = resolve_path(root, overlap_cfg["binary"])

    def get_audio(channel: int, a: int, b: int):
        origin, limit = ranges[channel]
        assert origin <= a < b <= limit
        return audio[channel][(a - origin) * 16 : (b - origin) * 16]

    def within(a: int, b: int):
        return [r for r in seed if r["end_ms"] > a and r["start_ms"] < b]

    nemo_out = []
    nemo_seconds = 0.0
    for i, (n, a, b) in enumerate(checks, 1):
        f = work_dir / "nemo" / f"w{i:03}.wav"
        f.parent.mkdir(parents=True, exist_ok=True)
        sf.write(f, get_audio(n, a, b), 16000, subtype="PCM_16")
        j = f.with_suffix(".json")
        ts = time.monotonic()
        proc = subprocess.run(
            [str(nemo_bin), "diarize", str(f), "--model", str(weights), "--device", "cpu", "--offline", "--format", "json", "-o", str(j)],
            capture_output=True, text=True, timeout=100,
        )
        nel = time.monotonic() - ts
        nemo_seconds += nel
        segs = _read_json(j).get("segments", []) if proc.returncode == 0 else []
        timeline = [{"start_ms": a + round(1000 * x["start"]), "end_ms": a + round(1000 * x["end"]), "spk": x["speaker"]} for x in segs]
        nemo_out.append({
            "window": i, "start_ms": a, "end_ms": b, "seconds": round(nel, 3),
            "exit": proc.returncode, "tracks": timeline,
            "error": proc.stderr[-650:] if proc.returncode else None,
        })
    _write_json(evidence_dir / "nemo_windows.json", nemo_out)

    wanted = {r["id"]: r for _, a, b in checks for r in within(a, b) if a <= r["start_ms"] < r["end_ms"] <= b}
    wanted.update(focus_exact)
    t0 = time.monotonic()
    model, marker = load_eres_v2()
    with np.load(ref_root / sid_cfg["cache_path"]) as cache:
        ref_rows = [json.loads(line) for line in (ref_root / sid_cfg["manifest_path"]).open(encoding="utf-8")]
        refs = [r for r in ref_rows if r["enrollment_set_id"] == sid_cfg["enrollment_set_id"] and r["domain"] == sid_cfg["domain"]]
        refs_emb = [(r["person"], cache[f'ENR|{r["id"]}|{r["start_ms"]}|{r["end_ms"]}']) for r in refs]
        banks = {key: build_reference(key, refs_emb) for key in ("centroid", "nn")}
    scores = {}
    for cid, r in wanted.items():
        a, b = r["start_ms"], r["end_ms"]
        if b - a < 850:
            continue
        ch = next(n for n, (lo, hi) in enumerate(ranges) if lo <= a < b <= hi)
        vec = eres_v2_embedding(get_audio(ch, a, b), model)
        scores[cid] = {key: {k: round(val, 5) for k, val in score_vector(key, bank, vec).items()} for key, bank in banks.items()}
    voice_seconds = time.monotonic() - t0

    def ranking(sc):
        if not sc:
            return None
        ranked = [sorted(vals, key=vals.get, reverse=True) for vals in sc.values()]
        top_spk = ranked[0][0]
        if any(o[0] != top_spk for o in ranked):
            return None
        top = min(vals[top_spk] for vals in sc.values())
        margin = min(vals[top_spk] - vals[order[1]] for vals, order in zip(sc.values(), ranked))
        return top_spk, round(top, 4), round(margin, 4)

    def dominant(r, tracks):
        lo, hi = r["start_ms"] + 80, r["end_ms"] - 80
        totals = Counter()
        for t in tracks:
            ov = max(0, min(hi, t["end_ms"]) - max(lo, t["start_ms"]))
            if ov:
                totals[t["spk"]] += ov
        if not totals or hi <= lo:
            return None
        ordered = totals.most_common()
        return ordered[0][0], round(ordered[0][1] / (hi - lo), 3), round(sum(d for _, d in ordered[1:]) / (hi - lo), 3)

    candidates = defaultdict(list)
    for win in nemo_out:
        if win["exit"] != 0:
            continue
        wrows = [r for r in seed if win["start_ms"] <= r["start_ms"] < r["end_ms"] <= win["end_ms"]]
        mapped = defaultdict(list)
        for r in wrows:
            old = roles.get(r.get("speaker"))
            v = ranking(scores.get(r["id"]))
            d = dominant(r, win["tracks"])
            if old and v and v[0] == old and v[1] >= 0.53 and v[2] >= 0.075 and d and d[1] >= 0.69 and d[2] <= 0.18:
                mapped[d[0]].append((old, r["id"]))
        for r in wrows:
            key = r["id"]
            if key not in focus:
                continue
            v = ranking(scores.get(key))
            d = dominant(r, win["tracks"])
            if not (v and v[1] >= 0.50 and v[2] >= 0.075 and d and d[1] >= 0.68 and d[2] <= 0.20):
                continue
            backing = [(label, cid) for label, cid in mapped[d[0]] if cid != key]
            counts = Counter(label for label, _ in backing)
            if len(counts) == 1 and counts[v[0]] >= 2:
                candidates[key].append({
                    "speaker": names[v[0]], "window": win["window"],
                    "support_ids": [cid for _, cid in backing], "score_rank": v, "track": d,
                })

    proposals = [
        {"id": r["id"], "start_ms": r["start_ms"], "end_ms": r["end_ms"], "old": r.get("speaker"),
         "ja": r["ja"], "zh": r["zh"], "candidate_support": candidates[r["id"]]}
        for r in seed if candidates.get(r["id"]) and r.get("speaker") != candidates[r["id"]][0]["speaker"]
    ]
    payload = {
        "runtime": marker,
        "reference_ids": [x["id"] for x in refs],
        "focus_ids": sorted(focus),
        "scores": scores,
        "proposals": proposals,
        "local_media_extract_wall_s": round(load_time, 3),
        "nemo_wall_s": round(nemo_seconds, 3),
        "eres_wall_s": round(voice_seconds, 3),
        "nemo_attempted_audio_s": sum(b - a for _, a, b in checks) / 1000,
    }
    _write_json(evidence_dir / "voice_scores.json", payload)
    return payload


def run_build(manifest: dict, output_dir: Path, evidence_dir: Path) -> dict:
    root: Path = manifest["_root"]
    config_dir = root / "config"
    if str(config_dir) not in sys.path:
        sys.path.insert(0, str(config_dir))
    from multitrack_subtitle import _to_centiseconds, build_multitrack_ass

    ranges = _ranges_tuples(manifest)
    cast = set(manifest["cast"].values())
    base, seed = build_seed_events(manifest)
    seed_file = evidence_dir / "hq_seed.json"
    if seed_file.is_file():
        seed = _read_json(seed_file)
    rows = {row["id"]: dict(row) for row in seed}

    decisions = manifest.get("decisions", {})
    for cue_id, spec in decisions.items():
        if cue_id not in rows:
            raise KeyError(f"Decision cue id missing: {cue_id}")
        row = rows[cue_id]
        row.update({key: spec[key] for key in ("speaker", "ja", "zh", "start_ms", "end_ms") if key in spec})
        row["reason"] = spec["reason"]
        if "speaker" in spec:
            row["identity_status"] = spec.get("identity_status") or (
                "locally_corroborated_candidate" if spec["speaker"] else "conflicting_evidence_unknown"
            )
        elif spec.get("identity_status"):
            row["identity_status"] = spec["identity_status"]

    for reply in manifest.get("replies", []):
        rows[reply["id"]] = {
            "id": reply["id"],
            "start_ms": int(reply["start_ms"]),
            "end_ms": int(reply["end_ms"]),
            "ja": reply["ja"],
            "zh": reply["zh"],
            "speaker": reply.get("speaker"),
            "reason": reply["reason"],
        }

    farewell_cfg = manifest.get("farewell_echo")
    if farewell_cfg:
        farewell = rows[farewell_cfg["target_id"]]
        if farewell.get("speaker") in cast:
            raise ValueError("farewell_echo target must not be cast-assigned")
        farewell.update(display_name=farewell_cfg["primary_name"], reason=farewell_cfg["reason"])
        rows[farewell_cfg["echo_id"]] = {
            **farewell,
            "id": farewell_cfg["echo_id"],
            "parent_id": farewell["id"],
            "display_name": farewell_cfg["echo_name"],
        }

    events = sorted(rows.values(), key=lambda r: (r["start_ms"], r["end_ms"], r["id"]))
    lanes: dict[int, int] = {}
    pairs = []
    active = []
    for row in events:
        if not (_covered_section(row, ranges) and row["ja"] and row["zh"]):
            raise ValueError(f"Invalid or out-of-range event: {row.get('id')}")
        begin, end = _to_centiseconds(row["start_ms"]), _to_centiseconds(row["end_ms"])
        lane = 0
        while lanes.get(lane, -1) > begin:
            lane += 1
        lanes[lane] = end
        row["display_lane"] = lane
        if row.get("speaker") not in cast:
            row["speaker"] = None
        row["display_name"] = row.get("display_name", row["speaker"] or "未知")
        row.setdefault("identity_status", "inherited_candidate" if row["speaker"] else "unknown")
        row.setdefault(
            "reason",
            "沿用生产底稿的候选显示标签和日中字幕。" if row["speaker"] else "保留底稿时码和日中字幕，身份未知。",
        )
        active = [prior for prior in active if _to_centiseconds(prior["end_ms"]) > begin]
        for prior in active:
            assert prior["display_lane"] != lane, (prior, row)
            overlap = min(prior["end_ms"], row["end_ms"]) - row["start_ms"]
            pairs.append({"left": prior["id"], "right": row["id"], "duration_ms": overlap})
        active.append(row)

    colors = {}
    old_ass = resolve_path(root, manifest["old_ass"])
    for line in old_ass.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("Style: "):
            fields = line.removeprefix("Style: ").split(",")
            if fields[0] in cast:
                colors[fields[0]] = (fields[3], fields[5])
    if set(colors) != cast:
        raise ValueError(f"Missing cast colors in {old_ass}: expected {cast}, got {set(colors)}")
    for name in ["未知", "未知声1", "未知声2"]:
        colors[name] = ("&H00FAFAFA", "&H00000000")

    profile = manifest.get("subtitle_profile", DEFAULT_PROFILE)
    title = manifest.get("title", "Day1 HQ 人物分轨候选")

    def profiled_ass(playback_axis: bool) -> str:
        shifted = []
        for row in events:
            source, _, playback = _covered_section(row, ranges)
            offset = source - playback if playback_axis else 0
            shifted.append({
                **row,
                "start_ms": row["start_ms"] - offset,
                "end_ms": row["end_ms"] - offset,
                "ja": row["display_name"] + "｜" + row["ja"],
            })
        rendered = build_multitrack_ass(shifted, profile, title)
        template, header, dialogue = {}, [], []
        for line in rendered["ass"].splitlines():
            if line.startswith("Style: "):
                fields = line.removeprefix("Style: ").split(",")
                template[fields[0]] = fields
            elif line.startswith("Dialogue: "):
                dialogue.append(line)
            else:
                header.append(line)
        insert = header.index("[Events]") - 1
        for lane, name in sorted({(row["display_lane"], row["display_name"]) for row in events}, reverse=True):
            for lang in ("CN", "JP"):
                values = template[f"Lane{lane}{lang}"].copy()
                values[0] = f"{name}{lane}{lang}"
                values[3], values[5] = colors[name]
                header.insert(insert, "Style: " + ",".join(values))
        assert len(dialogue) == len(rendered["events"]) == len(events)
        for line, row in zip(dialogue, rendered["events"], strict=True):
            lane, name = row["display_lane"], row["display_name"]
            parts = line.removeprefix("Dialogue: ").split(",", 9)
            parts[3], parts[4] = f"{name}{lane}JP", name
            for lang in ("JP", "CN"):
                parts[-1] = parts[-1].replace(
                    f"{{\\rLane{lane}{lang}}}", f"{{\\r{name}{lane}{lang}}}", 1
                )
            header.append("Dialogue: " + ",".join(parts))
        return "\n".join(header) + "\n"

    output_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / WATCH_ASS).write_text(profiled_ass(True), encoding="utf-8-sig")
    (output_dir / SOURCE_ASS).write_text(profiled_ass(False), encoding="utf-8-sig")
    _write_json(output_dir / "原片与观看时钟.json", [
        {"source_start_ms": src, "source_end_ms": end, "watch_start_ms": watch, "watch_end_ms": watch + end - src}
        for src, end, watch in ranges
    ])
    _write_json(evidence_dir / "hq_events.json", {"events": events, "overlap_pairs": pairs})

    diff = []
    unchanged_text = 0
    for row in events:
        old = base.get(row.get("parent_id") or row["id"])
        if base.get(row["id"]) and all(row[k] == old[k] for k in ("ja", "zh")):
            unchanged_text += 1
        new_fields = ("id", "start_ms", "end_ms", "ja", "zh")
        same = old and all(row[k] == old[k] for k in new_fields)
        previous_label = old.get("speaker") if old and old.get("speaker") in cast else None
        if not same or row["speaker"] != previous_label or row["display_name"].startswith("未知声"):
            sec = _covered_section(row, ranges)
            diff.append({
                "Fast ID": old["id"] if old else "",
                "HQ ID": row["id"],
                "原片起始毫秒": row["start_ms"],
                "原片结束毫秒": row["end_ms"],
                "观看版起始毫秒": row["start_ms"] - sec[0] + sec[2],
                "Fast 人物": previous_label or "",
                "HQ 显示": row["display_name"],
                "Fast 日文": old["ja"] if old else "",
                "Fast 中文": old["zh"] if old else "",
                "HQ 日文": row["ja"],
                "HQ 中文": row["zh"],
                "依据": row["reason"],
            })
    if diff:
        with (evidence_dir / "逐条增量.csv").open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, list(diff[0]))
            writer.writeheader()
            writer.writerows(diff)

    named_count = sum(row["speaker"] is not None for row in events)
    stats = {
        "fast_events": len(base),
        "fast_named": sum(row.get("speaker") in cast for row in base.values()),
        "hq_events": len(events),
        "hq_named": named_count,
        "hq_unknown": len(events) - named_count,
        "speaker_counts": dict(Counter(row["speaker"] or "未知" for row in events)),
        "fast_ids_retained_with_exact_bilingual_text": unchanged_text,
        "pairs_displayed_after_ass_rounding": len(pairs),
        "pair_duration_at_least_200ms": sum(pair["duration_ms"] >= 200 for pair in pairs),
        "lanes": dict(Counter(row["display_lane"] for row in events)),
        "changed_rows": len(diff),
    }
    _write_json(evidence_dir / "summary.json", stats)
    return stats


def _ass_ms(code: str) -> int:
    h, m, s = re.fullmatch(r"(\d+):(\d\d):(\d\d\.\d\d)", code).groups()
    sec, cs = s.split(".")
    return (int(h) * 3600 + int(m) * 60 + int(sec)) * 1000 + int(cs) * 10


def _probe_hq_media(ffprobe: str, video: Path, expected_s: float) -> dict:
    meta = json.loads(subprocess.check_output([
        ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(video),
    ]))
    codecs = [(s["codec_type"], s["codec_name"]) for s in meta["streams"]]
    if codecs != [("video", "h264"), ("audio", "aac")]:
        raise ValueError("HQ requires an H.264 video stream and an AAC audio stream")
    for track in [meta["format"], *meta["streams"]]:
        duration = float(track["duration"])
        if not abs(duration - expected_s) < .050:
            kind = track.get("codec_type", "container")
            raise ValueError(f"{kind} duration {duration}s, expected {expected_s}s")
    return meta


def _check_source_audio(ffmpeg: str, source: Path, video: Path, ranges: list) -> list[dict]:
    """Use the Day1 HQ replay's 16 kHz correlation and lag limits on each cut."""
    import numpy as np
    from scipy.signal import correlate

    def samples(path, start, seconds):
        pcm = subprocess.check_output([
            ffmpeg, "-nostdin", "-v", "error", "-ss", f"{start:.6f}", "-i", str(path),
            "-map", "0:a:0", "-t", f"{seconds:.6f}", "-ar", "16000", "-ac", "1", "-f", "f32le", "-",
        ])
        return np.frombuffer(pcm, dtype="<f4").astype(float)

    checks = []
    for source_ms, end_ms, watch_ms in ranges:
        length = (end_ms - source_ms) / 1000
        # Keep the full search window inside this cut, including at a splice.
        window, radius = min(.9, length / 2), min(.07, length / 8)
        for fraction in (.1, .5, .9):
            local = radius + fraction * (length - window - 2 * radius)
            source_at, watch_at = source_ms / 1000 + local, watch_ms / 1000 + local
            got = samples(video, watch_at, window)
            ref = samples(source, source_at - radius, window + 2 * radius)
            if abs(len(got) - round(window * 16000)) > 1 or len(ref) < len(got) or not len(got):
                raise ValueError(f"Incomplete audio sample at watch {watch_at:.3f}s")
            got -= got.mean()
            ref -= ref.mean()
            dots = correlate(ref, got, mode="valid", method="fft")
            index = int(np.argmax(dots))
            scale = np.linalg.norm(got) * np.linalg.norm(ref[index:index + len(got)])
            score = float(dots[index] / scale) if scale else 0.0
            lag_ms = (index / 16000 - radius) * 1000
            if not (score >= .96 and abs(lag_ms) <= 35):
                raise ValueError(
                    f"Audio alignment failed at watch {watch_at:.3f}s / source {source_at:.3f}s: "
                    f"correlation {score:.5f}, offset {lag_ms:+.3f}ms"
                )
            checks.append({"watch_s": watch_at, "source_s": source_at,
                           "correlation": round(score, 5), "offset_ms": round(lag_ms, 3)})
    return checks


def run_verify(manifest: dict, output_dir: Path, evidence_dir: Path, no_media: bool = False) -> dict:
    from multitrack_subtitle import _escape_ass_text

    ranges = _ranges_tuples(manifest)
    mapping = _read_json(output_dir / "原片与观看时钟.json")
    expected_ms = 0
    for (source, end, watch), section in zip(ranges, mapping, strict=True):
        if end <= source or watch != expected_ms or section != {
            "source_start_ms": source, "source_end_ms": end,
            "watch_start_ms": watch, "watch_end_ms": watch + end - source,
        }:
            raise ValueError(f"Invalid playback mapping for source {source}..{end}ms")
        expected_ms += end - source
    if not expected_ms:
        raise ValueError("No playback ranges")
    catalogue = _read_json(evidence_dir / "hq_events.json")
    events = catalogue["events"]
    by_id = {row["id"]: row for row in events}

    for playback in (False, True):
        stem = WATCH_ASS if playback else SOURCE_ASS
        lines = (output_dir / stem).read_text(encoding="utf-8-sig").splitlines()
        styles = {
            line.removeprefix("Style: ").split(",")[0]: line.removeprefix("Style: ").split(",")
            for line in lines if line.startswith("Style: ")
        }
        dialogue = [line.removeprefix("Dialogue: ").split(",", 9) for line in lines if line.startswith("Dialogue: ")]
        lane_end: dict[int, int] = {}
        for fields, row in zip(dialogue, events, strict=True):
            section = next(
                sec for sec in mapping
                if sec["source_start_ms"] <= row["start_ms"] < row["end_ms"] <= sec["source_end_ms"]
            )
            offset = section["source_start_ms"] - section["watch_start_ms"] if playback else 0
            name, lane = row["display_name"], row["display_lane"]
            start, end = _ass_ms(fields[1]), _ass_ms(fields[2])
            assert abs(start - row["start_ms"] + offset) <= 5
            assert abs(end - row["end_ms"] + offset) <= 5
            assert lane_end.get(lane, 0) <= start < end
            lane_end[lane] = end
            assert fields[3] == f"{name}{lane}JP" and fields[4] == name
            assert all(f"{name}{lane}{lang}" in styles for lang in ("JP", "CN"))
            jp = _escape_ass_text(name + "｜" + row["ja"])
            cn = _escape_ass_text(row["zh"])
            if fields[9] != f"{{\\r{name}{lane}JP}}{jp}\\N{{\\r{name}{lane}CN}}{cn}":
                raise ValueError(f"{stem}: bilingual text mismatch for event {row['id']}")

    nemo_path = evidence_dir / "nemo_windows.json"
    signal_support = None
    if nemo_path.is_file():
        shortlist = _read_json(nemo_path)
        voice_intersections = [
            (max(left["start_ms"], right["start_ms"]), min(left["end_ms"], right["end_ms"]))
            for window in shortlist for index, left in enumerate(window["tracks"])
            for right in window["tracks"][index + 1 :] if left["spk"] != right["spk"]
        ]
        substantial = [pair for pair in catalogue["overlap_pairs"] if pair["duration_ms"] >= 200]
        signal_support = sum(
            any(
                min(y, min(by_id[p["left"]]["end_ms"], by_id[p["right"]]["end_ms"]))
                - max(x, max(by_id[p["left"]]["start_ms"], by_id[p["right"]]["start_ms"])) >= 200
                for x, y in voice_intersections
            )
            for p in substantial
        )

    result = {
        "hq_events": len(events),
        "hq_named": sum(row["speaker"] is not None for row in events),
        "hq_unknown": sum(row["speaker"] is None for row in events),
        "overlap_pairs": len(catalogue["overlap_pairs"]),
        "overlap_ge_200ms": sum(pair["duration_ms"] >= 200 for pair in catalogue["overlap_pairs"]),
        "nemo_signal_support": signal_support,
        "media_checked": False,
        "expected_duration_s": expected_ms / 1000,
    }
    if not no_media:
        ffprobe = manifest.get("ffprobe", "ffprobe")
        ffmpeg = manifest.get("ffmpeg", "ffmpeg")
        video = output_dir / manifest.get("video_filename", DEFAULT_VIDEO)
        meta = _probe_hq_media(ffprobe, video, expected_ms / 1000)
        progress = subprocess.check_output([
            ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", str(video),
            "-map", "0:v:0", "-map", "0:a:0", "-progress", "pipe:1", "-f", "null", "-",
        ], text=True)
        frames = int(dict(line.split("=", 1) for line in progress.splitlines())["frame"])
        if frames != int(meta["streams"][0]["nb_frames"]):
            raise ValueError(f"Incomplete decode: decoded {frames} video frames")
        result["decoded_video_frames"] = frames
        result["audio_alignment"] = _check_source_audio(
            ffmpeg, resolve_path(manifest["_root"], manifest["source_video"]), video, ranges
        )
        result["media_checked"] = True
        result["duration_s"] = float(meta["format"]["duration"])
    return result


def _release_files(manifest: dict) -> dict[str, str]:
    video = manifest.get("video_filename", DEFAULT_VIDEO)
    if Path(video).name != video or not video.lower().endswith(".mp4") or video.lower().endswith(".smoke.mp4"):
        raise ValueError("HQ delivery requires a formal MP4 filename")
    return {"mp4": video, "watch_ass": WATCH_ASS, "source_ass": SOURCE_ASS}


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _release_digests(files: dict[str, str], directory: Path) -> dict[str, dict]:
    return {
        role: {"name": name, "sha256": _sha256(directory / name)}
        for role, name in files.items()
    }


def run_review(manifest: dict, output_dir: Path, evidence_dir: Path, watch_times: list[float]) -> dict:
    expected_s = sum(end - start for start, end, _ in _ranges_tuples(manifest)) / 1000
    if not all(math.isfinite(at) and 0 <= at < expected_s for at in watch_times):
        raise ValueError(f"Review times must be inside the {expected_s:g}s playback range")
    files = _release_files(manifest)
    before = _release_digests(files, output_dir)
    video = output_dir / files["mp4"]
    evidence_dir.mkdir(parents=True, exist_ok=True)
    review_file = evidence_dir / REVIEW_SAMPLES
    frames = Path(tempfile.mkdtemp(prefix="hq-review-", dir=evidence_dir))
    try:
        samples = []
        for index, at in enumerate(sorted(set(watch_times)), 1):
            png = frames / f"{index:02d}.png"
            frame = subprocess.check_output([
                manifest.get("ffmpeg", "ffmpeg"), "-nostdin", "-v", "error", "-xerror",
                "-ss", f"{at:.6f}", "-i", str(video), "-map", "0:v:0", "-frames:v", "1",
                "-c:v", "png", "-f", "image2pipe", "-",
            ])
            if not frame:
                raise ValueError(f"No video frame at playback time {at:g}s")
            png.write_bytes(frame)
            samples.append({"watch_s": at, "png": str(png.relative_to(evidence_dir)),
                            "sha256": hashlib.sha256(frame).hexdigest()})
        if before != _release_digests(files, output_dir):
            raise ValueError("HQ files changed during frame extraction; run review again")
        _write_receipt(review_file, {"files": before, "samples": samples})
    except (OSError, ValueError, subprocess.SubprocessError):
        shutil.rmtree(frames)
        raise
    return {"review_samples": str(review_file), "frames": [
        {"watch_s": sample["watch_s"], "png": str(evidence_dir / sample["png"])} for sample in samples
    ]}


def run_acceptance(manifest: dict, output_dir: Path, evidence_dir: Path) -> dict:
    review = _read_json(evidence_dir / REVIEW_SAMPLES)
    files = _release_files(manifest)
    before = _release_digests(files, output_dir)
    if before != review["files"]:
        raise ValueError("HQ files differ from the sampled version; run review again")
    samples = review["samples"]
    if not samples or any(_sha256(evidence_dir / s["png"]) != s["sha256"] for s in samples):
        raise ValueError("HQ review frames are missing or changed; run review again")
    result = run_verify(manifest, output_dir, evidence_dir)
    if before != _release_digests(files, output_dir):
        raise ValueError("HQ files changed during verify; run review again")
    receipt = evidence_dir / ACCEPTANCE_RECEIPT
    _write_receipt(receipt, {
        "accepted_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": before, "reviewed_samples": samples, "verify": result,
    })
    return {**result, "acceptance_receipt": str(receipt)}


def run_readback(manifest: dict, delivery_dir: Path, evidence_dir: Path, *, record: bool = True) -> dict:
    receipt = evidence_dir / ACCEPTANCE_RECEIPT
    accepted = _read_json(receipt)
    files = _release_files(manifest)
    if not accepted["verify"]["media_checked"] or not accepted["reviewed_samples"] or {
        role: record["name"] for role, record in accepted["files"].items()
    } != files:
        raise ValueError("HQ acceptance receipt does not match this delivery")
    checked = {}
    for role, name in files.items():
        expected = accepted["files"][role]["sha256"]
        try:
            actual = _sha256(delivery_dir / name)
        except FileNotFoundError:
            actual = None
        checked[role] = {"name": name, "expected_sha256": expected,
                         "actual_sha256": actual, "matches": actual == expected}
    result = {
        "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "delivery_dir": str(delivery_dir), "acceptance_receipt": str(receipt),
        "status": "matched" if all(part["matches"] for part in checked.values()) else "mismatch",
        "files": checked,
    }
    if record:
        _write_receipt(evidence_dir / READBACK_RECEIPT, result)
    return result


def run_render(manifest: dict, output_dir: Path, smoke_seconds: float | None = None) -> Path:
    root: Path = manifest["_root"]
    ffmpeg = manifest.get("ffmpeg", "ffmpeg")
    source_video = resolve_path(root, manifest["source_video"])
    ranges = _ranges_tuples(manifest)
    ass_path = output_dir / WATCH_ASS
    out_mp4 = output_dir / manifest.get("video_filename", DEFAULT_VIDEO)

    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning", "-nostats", "-y", "-xerror"]
    if smoke_seconds is not None:
        if not math.isfinite(smoke_seconds) or smoke_seconds <= 0:
            raise ValueError("smoke_seconds must be finite and positive")
        out_mp4 = out_mp4.with_suffix(".smoke.mp4")
        src_start = ranges[0][0] / 1000
        duration = min(smoke_seconds, (ranges[0][1] - ranges[0][0]) / 1000)
        cmd.extend(["-ss", f"{src_start:.3f}", "-t", f"{duration:.3f}", "-i", str(source_video)])
        vf = f"[0:v]setpts=PTS-STARTPTS,scale=1280:720,ass={ass_path}[v]"
        af = "[0:a]asetpts=PTS-STARTPTS[a]"
        cmd.extend(["-filter_complex", f"{vf};{af}", "-map", "[v]", "-map", "[a]"])
    else:
        duration = sum(end - src for src, end, _ in ranges) / 1000
        for src, end, _ in ranges:
            cmd.extend(["-threads", "4", "-ss", f"{src / 1000:.3f}", "-t", f"{(end - src) / 1000:.3f}", "-i", str(source_video)])
        n = len(ranges)
        prep = "".join(f"[{i}:v]setpts=PTS-STARTPTS[v{i}];[{i}:a]asetpts=PTS-STARTPTS[a{i}];" for i in range(n))
        concat_in = "".join(f"[v{i}][a{i}]" for i in range(n))
        fc = f"{prep}{concat_in}concat=n={n}:v=1:a=1[vc][a];[vc]scale=1280:720,ass={ass_path}[v]"
        cmd.extend(["-filter_complex_threads", "3", "-filter_complex", fc, "-map", "[v]", "-map", "[a]"])

    with tempfile.TemporaryDirectory(prefix=".hq-render-", dir=out_mp4.parent) as work:
        tmp_mp4 = Path(work) / "render.mp4"
        cmd.extend([
            "-c:v", "libx264", "-preset", "veryfast", "-threads", "5", "-crf", "21",
            "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", "30",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(tmp_mp4),
        ])
        subprocess.run(cmd, check=True)
        _probe_hq_media(manifest.get("ffprobe", "ffprobe"), tmp_mp4, duration)
        tmp_mp4.replace(out_mp4)
    return out_mp4


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("evidence", "build", "render", "review", "verify", "readback"):
        p = sub.add_parser(name)
        p.add_argument("--manifest", type=Path, required=True)
        p.add_argument("--root", type=Path, default=None)
        p.add_argument("--output-dir", type=Path, default=None)
        p.add_argument("--evidence-dir", type=Path, default=None)
        if name == "evidence":
            p.add_argument("--work-dir", type=Path, default=None)
        if name == "review":
            p.add_argument("--at", type=float, action="append", required=True,
                           help="playback time in seconds; repeat for each frame")
        if name == "verify":
            mode = p.add_mutually_exclusive_group()
            mode.add_argument("--no-media", action="store_true")
            mode.add_argument("--reviewed", action="store_true",
                              help="confirm the extracted frames were visually approved and write the acceptance receipt")
        if name == "readback":
            p.add_argument("--delivery-dir", type=Path, required=True,
                           help="directory containing the actual delivered MP4 and ASS files")
        if name == "render":
            p.add_argument("--smoke-seconds", type=float, default=None)

    args = parser.parse_args()
    manifest = load_manifest(args.manifest, args.root)
    root: Path = manifest["_root"]
    output_dir = args.output_dir.resolve() if args.output_dir else resolve_path(root, manifest["output_dir"])
    evidence_dir = args.evidence_dir.resolve() if args.evidence_dir else resolve_path(root, manifest["evidence_dir"])

    if args.command == "evidence":
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = args.work_dir.resolve() if args.work_dir else Path(tmp)
            result = run_evidence(manifest, work_dir, evidence_dir)
    elif args.command == "build":
        result = run_build(manifest, output_dir, evidence_dir)
    elif args.command == "render":
        out_mp4 = run_render(manifest, output_dir, smoke_seconds=args.smoke_seconds)
        result = {"rendered": str(out_mp4), "smoke_seconds": args.smoke_seconds}
    elif args.command == "review":
        result = run_review(manifest, output_dir, evidence_dir, args.at)
    elif args.command == "verify":
        if args.reviewed:
            result = run_acceptance(manifest, output_dir, evidence_dir)
        else:
            result = run_verify(manifest, output_dir, evidence_dir, no_media=args.no_media)
    else:
        result = run_readback(manifest, args.delivery_dir.resolve(), evidence_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "readback" and result["status"] != "matched":
        sys.exit(1)


if __name__ == "__main__":
    main()
