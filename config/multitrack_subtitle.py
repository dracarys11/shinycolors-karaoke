"""Multi-lane bilingual subtitles for human-confirmed parallel speech.

Design contract (PROJECT_HARNESS §6/§7, Patch10 multitrack task 2026-10-28):

- Internal subtitle events stay the authoritative representation of each
  independent utterance: stable ID, ms interval, ja, zh, evidence. Nothing in
  this module merges two speakers into one utterance, trims a short aizuchi,
  shifts/shortens timing to remove overlap, or drops events.
- ``display_lane`` is a display position (0=upper, 1=lower, default lower);
  ``speaker_hint`` is a provisional human label. They are independent fields.
- A time overlap between two kept events is allowed only when the human
  classified the relation as ``true_parallel`` AND the two events sit in
  different lanes. Same-lane collisions, unadjudicated overlaps and confirmed
  duplicates that were not excluded remain blocking issues.
- ASS is the official multi-lane rendering: per lane a pair of styles
  (Lane<L>JP / Lane<L>CN) whose vertical position comes from MarginV bands.
  The ASS ``Layer`` field is used only as z-order, never as a coordinate.
- SRT is a compatibility projection: time-sliced, globally non-overlapping
  blocks that display all simultaneous speeches. The projection never
  rewrites internal event times or lane structure; the freeze contract
  (freeze_m2_v2) keeps validating the projection unchanged.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

LANE_UPPER = 0
LANE_LOWER = 1
SIDECAR_SCHEMA = "blind01-multitrack-sidecar-v1"
SYNTHETIC_RECORD_TYPES = {"OFFLINE_SYNTHETIC_FIXTURE"}
SYNTHETIC_REJECTION = (
    "离线合成验收夹具（synthetic 标记）被拒绝：该记录不是人工审核产物，"
    "不得生成正式多轨产物、写入学习记忆或冻结 Gold。"
)


def is_synthetic_record(record: dict) -> bool:
    """Machine-readable provenance check. Never relies on file names or reviewer strings."""
    return bool(record) and (
        record.get("synthetic") is True or record.get("record_type") in SYNTHETIC_RECORD_TYPES
    )

DEFAULT_MULTITRACK_STYLE = {
    "resolution": {"width": 1920, "height": 1080},
    "fonts": {"ja": "Noto Sans CJK JP Medium", "zh": "Noto Sans CJK SC Medium"},
    "font_size": {"ja": 46, "zh": 30},
    "primary_color": {"ja": "&H00FFFFFF", "zh": "&H00A0E5FF"},
    "outline_color": "&H00000000",
    "back_color": "&HFF000000",
    "outline": {"ja": 2.2, "zh": 2.0},
    "shadow": 0,
    "margin_l": 90,
    "margin_r": 90,
    "bottom_margin_v": 26,
    "band_height_v": 150,
}

ASS_STYLE_FORMAT = (
    "Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
    "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
)
ASS_EVENT_FORMAT = "Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"


def _has_explicit_lane(event: dict) -> bool:
    lane = event.get("display_lane")
    return isinstance(lane, int) and not isinstance(lane, bool) and lane >= 0


def effective_lane(event: dict) -> int:
    lane = event.get("display_lane")
    if lane is None:
        return LANE_LOWER
    if not isinstance(lane, int) or isinstance(lane, bool) or lane < 0:
        raise ValueError(f"{event.get('id')}: display_lane 必须是非负整数或留空")
    return lane


def lane_stack_index(lane: int) -> int:
    """Vertical stacking order measured from the frame bottom (z-order for Layer)."""
    if lane == LANE_LOWER:
        return 0
    if lane == LANE_UPPER:
        return 1
    return lane


def kept_events(events: list[dict]) -> list[dict]:
    return [e for e in events if not e.get("review_only") and not e.get("exclude_from_srt")]


def overlap_ms(left: dict, right: dict) -> int:
    return min(left["end_ms"], right["end_ms"]) - max(left["start_ms"], right["start_ms"])


def _relation_lookup(relations: list[dict]) -> dict[tuple[str, str], dict]:
    return {tuple(sorted((r["left_id"], r["right_id"]))): r for r in relations}


def multitrack_issues(
    events: list[dict], relations: list[dict], relation_decisions: dict
) -> tuple[list[str], list[str]]:
    """Lane-aware rules for kept events. Returns (blocking issues, warnings).

    ``relation_decisions`` maps relation id -> {"classification": ...} as filled
    by a human in the review page (true_parallel / possible_duplicate /
    unresolved). Missing or pending decisions block their overlap pair.
    """
    issues: list[str] = []
    warnings: list[str] = []
    by_rel = _relation_lookup(relations)
    sel = sorted(kept_events(events), key=lambda e: (e["start_ms"], e["end_ms"], e["id"]))

    for event in sel:
        try:
            lane = effective_lane(event)
        except ValueError as exc:
            issues.append(str(exc))
            continue
        if lane >= 2:
            warnings.append(f"{event['id']}: 第{lane + 1}轨为临时排版，ASS已保留该事件但需人工复核排版。")

    for i, left in enumerate(sel):
        for right in sel[i + 1:]:
            if right["start_ms"] >= left["end_ms"]:
                break
            if overlap_ms(left, right) <= 0:
                continue
            relation = by_rel.get(tuple(sorted((left["id"], right["id"]))))
            if relation is None:
                issues.append(f"重叠关系缺失记录：{left['id']} ↔ {right['id']}。")
                continue
            decision = relation_decisions.get(relation["id"], {})
            classification = decision.get("classification")
            if classification != "true_parallel":
                detail = {
                    "possible_duplicate": "已判可能重复但未排除其中一条",
                    "unresolved": "重叠关系仍为无法裁定",
                    None: "重叠关系未经人工分类",
                }.get(classification, f"重叠关系分类为 {classification!r}，不构成并行许可")
                issues.append(
                    f"重叠未经真实并行确认：{left['id']} ↔ {right['id']}（{relation['id']}：{detail}）。"
                )
                continue
            lanes = []
            for event in (left, right):
                try:
                    lanes.append(effective_lane(event))
                except ValueError as exc:
                    issues.append(str(exc))
                    lanes.append(None)
            if lanes[0] is not None and lanes[0] == lanes[1]:
                if lanes[0] >= 2:
                    warnings.append(
                        f"同轨重叠（第{lanes[0] + 1}轨临时区）：{left['id']} 与 {right['id']}，"
                        "已保留全部事件，需人工排版。"
                    )
                else:
                    issues.append(
                        f"同轨冲突：{left['id']}（轨{lanes[0]}）与 {right['id']}（轨{lanes[1]}）时间重叠且同轨。"
                    )
            hints = [str(e.get("speaker_hint") or "").strip() for e in (left, right)]
            if hints[0] and hints[0] == hints[1]:
                warnings.append(
                    f"同一临时说话人标记“{hints[0]}”同时出现在并行发言 {left['id']} 与 {right['id']}，请人工复核标记。"
                )

    # Instant-level concurrency among kept events: >2 simultaneous needs manual layout.
    boundaries = sorted({e["start_ms"] for e in sel} | {e["end_ms"] for e in sel})
    for start, end in zip(boundaries, boundaries[1:]):
        active = [e for e in sel if e["start_ms"] <= start and e["end_ms"] >= end]
        if len(active) > 2:
            warnings.append(
                f"同一时刻 {len(active)} 条并行发言（{', '.join(e['id'] for e in active)}），已保留全部事件，需人工排版。"
            )
    return issues, warnings


def suggest_lanes(
    events: list[dict], relations: list[dict], relation_decisions: dict
) -> dict[str, int | None]:
    """Greedy two-colouring PROPOSAL over human-confirmed true_parallel pairs.

    Earliest-start event of each component defaults to the lower lane. This is
    a suggestion only; the review page still requires the human window confirm.
    """
    by_rel = _relation_lookup(relations)
    kept_ids = {e["id"] for e in kept_events(events)}
    adj: dict[str, set[str]] = {}
    for (a, b), relation in by_rel.items():
        if relation_decisions.get(relation["id"], {}).get("classification") == "true_parallel":
            if a in kept_ids and b in kept_ids:
                adj.setdefault(a, set()).add(b)
                adj.setdefault(b, set()).add(a)
    suggestion: dict[str, int | None] = {e["id"]: None for e in kept_events(events)}
    visited: set[str] = set()
    for seed in sorted(adj):
        if seed in visited or seed not in kept_ids:
            continue
        component = sorted(
            {n for n in adj if n in kept_ids and _connected(adj, seed, n)} | {seed}
        )
        seed_event = min(component, key=lambda eid: _start_of(events, eid))
        queue = [(seed_event, LANE_LOWER)]
        assigned: dict[str, int] = {}
        while queue:
            node, lane = queue.pop(0)
            if node in assigned:
                if assigned[node] != lane:
                    for member in component:
                        suggestion[member] = 2  # non-bipartite: provisional third lane
                    break
                continue
            assigned[node] = lane
            for neighbour in sorted(adj.get(node, ())):
                if neighbour in kept_ids:
                    queue.append((neighbour, LANE_UPPER if lane == LANE_LOWER else LANE_LOWER))
        else:
            for member, lane in assigned.items():
                suggestion[member] = lane
        visited |= set(component)
    return suggestion


def _connected(adj: dict[str, set[str]], start: str, target: str) -> bool:
    seen, stack = {start}, [start]
    while stack:
        node = stack.pop()
        if node == target:
            return True
        for nxt in adj.get(node, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return False


def _start_of(events: list[dict], event_id: str) -> int:
    for event in events:
        if event["id"] == event_id:
            return event["start_ms"]
    raise KeyError(event_id)


def global_timeline_issues_v2(
    base: dict,
    events: list[dict],
    windows: list[dict],
    window_reviews: dict,
    relations: list[dict],
) -> tuple[list[str], list[str]]:
    """Full production preflight for the multitrack page (v2 of the v1 checks).

    Keeps every v1 guarantee (immutable fields, no AudioVerified from the page,
    human confirmation of every disposition, bilingual text, in-range integer
    intervals, reasons for merge/exclude) and replaces the blanket
    "all overlaps are errors" rule with the lane-aware rules above.
    """
    issues: list[str] = []
    original = {e["id"]: e for e in base.get("events", [])}
    ids = [e.get("id") for e in events]
    if len(events) != len(original) or len(set(ids)) != len(ids) or set(ids) != set(original):
        return ["字幕事件ID缺失、重复或与原始候选不一致。"], []
    start_bound, end_bound = base["source_start_ms"], base["source_end_ms"]

    for event in events:
        old = original[event["id"]]
        for field in ("protected_human", "review_only", "must_review", "sample"):
            if event.get(field) != old.get(field):
                issues.append(f"{event['id']}：不可变审核字段被修改。")
        if event.get("audio_verification"):
            issues.append(f"{event['id']}：审核页不得声明 AudioVerified。")
        if (old.get("must_review") or old.get("sample")) and (
            event.get("acceptance") != "HumanAccepted" or not event.get("review_confirmed_at")
        ):
            issues.append(f"{event['id']}：必审/抽检项尚未由人工确认。")
        for field in ("start_ms", "end_ms"):
            value = event.get(field)
            if not isinstance(value, int) or isinstance(value, bool):
                issues.append(f"{event['id']}：{field} 必须是整数毫秒。")
        else:
            if not (
                isinstance(event.get("start_ms"), int)
                and isinstance(event.get("end_ms"), int)
                and start_bound <= event["start_ms"] < event["end_ms"] <= end_bound
            ):
                issues.append(f"{event['id']}：时间超出音频范围、结束早于起点或时长非正。")
        if event.get("review_only") or event.get("exclude_from_srt"):
            continue
        if not str(event.get("ja", "")).strip() or not str(event.get("zh", "")).strip():
            issues.append(f"{event['id']}：正式字幕缺少日文或中文。")
        if event.get("acceptance") != "HumanAccepted" or not event.get("review_confirmed_at"):
            issues.append(f"{event['id']}：尚未由人工确认。")

    kept_ids = {e["id"] for e in kept_events(events)}
    kept_by_id = {e["id"]: e for e in kept_events(events)}
    event_by_id = {e["id"]: e for e in events}
    relation_decisions: dict[str, dict] = {}
    for window in windows:
        state = window_reviews.get(window["id"], {})
        if not state.get("played_full"):
            issues.append(f"{window['id']}：尚未勾选已完整听完连续窗口。")
        if not state.get("confirmed_at"):
            issues.append(f"{window['id']}：窗口处置尚未由人工确认。")
        decisions = state.get("event_decisions", {})
        for event_id in window["event_ids"]:
            decision = decisions.get(event_id, {})
            action = decision.get("action")
            if action not in {"keep", "keep_parallel", "merge_into", "exclude_duplicate"}:
                issues.append(f"{event_id}：处置未完成或仍无法裁定。")
                continue
            reason = str(decision.get("reason", "")).strip()
            event = event_by_id.get(event_id)
            if action in {"merge_into", "exclude_duplicate"} and not reason:
                issues.append(f"{event_id}：合并或排除必须记录原因。")
            if action == "exclude_duplicate" and not event.get("exclude_from_srt"):
                issues.append(f"{event_id}：排除重复的处置与SRT选择不一致。")
            if action in {"keep", "keep_parallel"} and event.get("exclude_from_srt"):
                issues.append(f"{event_id}：保留字幕的处置与SRT选择不一致。")
            if action == "keep_parallel" and not _has_explicit_lane(event):
                issues.append(f"{event_id}：确认并行发言的事件必须分配明确的显示轨道。")
            if action == "merge_into":
                target_id = decision.get("merge_into")
                target = event_by_id.get(target_id)
                target_decision = decisions.get(target_id, {})
                if target_id not in window["event_ids"] or target is None or target_id == event_id:
                    issues.append(f"{event_id}：合并目标必须是同一窗口中的另一条候选。")
                elif target_decision.get("action") not in {"keep", "keep_parallel"} or target.get(
                    "exclude_from_srt"
                ):
                    issues.append(f"{event_id}：合并目标必须保留为字幕。")
                if not decision.get("merge_content_confirmed"):
                    issues.append(f"{event_id}：请确认已手工把要保留的内容并入目标双语正文。")
                if not event.get("exclude_from_srt"):
                    issues.append(f"{event_id}：合并来源必须从SRT排除，同时保留事件记录。")
        for relation_id in window["relation_ids"]:
            decision = state.get("relations", {}).get(relation_id, {})
            classification = decision.get("classification")
            reason = str(decision.get("reason", "")).strip()
            if classification not in {"possible_duplicate", "true_parallel", "unresolved"}:
                issues.append(f"{relation_id}：重叠关系尚未分类。")
            elif classification == "unresolved" and not reason:
                issues.append(f"{relation_id}：无法裁定的重叠关系需要记录原因。")
            relation_decisions[relation_id] = decision

    # Any kept event that overlaps another kept event needs an explicit lane,
    # even when the reviewer chose plain "keep" for it.
    sel = sorted(kept_events(events), key=lambda e: (e["start_ms"], e["end_ms"], e["id"]))
    for i, left in enumerate(sel):
        for right in sel[i + 1:]:
            if right["start_ms"] >= left["end_ms"]:
                break
            if overlap_ms(left, right) <= 0:
                continue
            for event in (left, right):
                if not _has_explicit_lane(event):
                    issues.append(
                        f"{event['id']}：与其他保留字幕时间重叠，必须分配明确轨道后才能并行。"
                    )

    track_issues, warnings = multitrack_issues(events, relations, relation_decisions)
    return issues + track_issues, warnings


# ---------------------------------------------------------------- ASS export

def _to_centiseconds(milliseconds: int) -> int:
    return (milliseconds + 5) // 10


def format_ass_time(milliseconds: int) -> str:
    centiseconds = _to_centiseconds(milliseconds)
    hours, rem = divmod(centiseconds, 360_000)
    minutes, rem = divmod(rem, 6_000)
    seconds, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02}:{seconds:02}.{cs:02}"


def _escape_ass_text(line: str) -> str:
    return line.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def lane_margin_v(lane: int, style: dict) -> int:
    return style["bottom_margin_v"] + style["band_height_v"] * lane_stack_index(lane)


def build_multitrack_ass(events: list[dict], style: dict | None = None, title: str = "Blind01 multi-lane ja/zh") -> dict:
    """Render kept events as lane-positioned bilingual ASS.

    Returns {"ass": text, "events": kept list, "lanes": {lane: count},
             "dialogue_count": n}. Vertical position uses per-lane MarginV on
    bottom-anchored styles; Layer carries z-order only.
    """
    style = {**DEFAULT_MULTITRACK_STYLE, **(style or {})}
    sel = sorted(kept_events(events), key=lambda e: (e["start_ms"], e["end_ms"], e["id"]))
    if not sel:
        raise ValueError("没有可输出的保留字幕事件。")
    resolution = style["resolution"]
    rows = [
        "[Script Info]",
        f"Title: {title}",
        "ScriptType: v4.00+",
        f"PlayResX: {resolution['width']}",
        f"PlayResY: {resolution['height']}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        f"Format: {ASS_STYLE_FORMAT}",
    ]
    lanes = sorted({effective_lane(e) for e in sel})
    for lane in lanes:
        margin_v = lane_margin_v(lane, style)
        for lang in ("ja", "zh"):
            rows.append(
                "Style: Lane{lane}{Lang},{font},{size},{primary},&H000000FF,{outline_colour},"
                "{back_colour},0,0,0,0,100,100,0,0,1,{outline},{shadow},2,{margin_l},{margin_r},"
                "{margin_v},1".format(
                    lane=lane,
                    Lang="JP" if lang == "ja" else "CN",
                    font=style["fonts"][lang],
                    size=style["font_size"][lang],
                    primary=style["primary_color"][lang],
                    outline_colour=style["outline_color"],
                    back_colour=style["back_color"],
                    outline=style["outline"][lang],
                    shadow=style["shadow"],
                    margin_l=style["margin_l"],
                    margin_r=style["margin_r"],
                    margin_v=margin_v,
                )
            )
    rows.extend(("", "[Events]", f"Format: {ASS_EVENT_FORMAT}"))
    lane_counts: dict[int, int] = {}
    for event in sel:
        if _to_centiseconds(event["end_ms"]) <= _to_centiseconds(event["start_ms"]):
            raise ValueError(f"{event['id']} 在ASS厘秒量化后时长为零。")
        lane = effective_lane(event)
        lane_counts[lane] = lane_counts.get(lane, 0) + 1
        stack = lane_stack_index(lane)
        text = (
            "{\\rLane%dJP}%s\\N{\\rLane%dCN}%s"
            % (lane, _escape_ass_text(str(event["ja"])), lane, _escape_ass_text(str(event["zh"])))
        )
        rows.append(
            f"Dialogue: {stack},{format_ass_time(event['start_ms'])},{format_ass_time(event['end_ms'])},"
            f"Lane{lane}JP,,0,0,0,,{text}"
        )
    return {
        "ass": "\n".join(rows) + "\n",
        "events": sel,
        "lanes": lane_counts,
        "dialogue_count": len(sel),
    }


# ------------------------------------------------------------- SRT projection

def project_srt(events: list[dict]) -> dict:
    """Compatibility projection: non-overlapping SRT blocks via time slicing.

    Simultaneous speeches share one block (upper lane lines first). Internal
    events keep their own intervals; the projection only reorganises display.
    """
    sel = sorted(kept_events(events), key=lambda e: (e["start_ms"], e["end_ms"], e["id"]))
    boundaries = sorted({e["start_ms"] for e in sel} | {e["end_ms"] for e in sel})
    cues: list[dict] = []
    for start, end in zip(boundaries, boundaries[1:]):
        if end <= start:
            continue
        active = [e for e in sel if e["start_ms"] <= start and e["end_ms"] >= end]
        if not active:
            continue
        active.sort(key=lambda e: (-lane_stack_index(effective_lane(e)), e["start_ms"], e["id"]))
        lines: list[str] = []
        for event in active:
            lines.extend([str(event["ja"]), str(event["zh"])])
        cues.append(
            {
                "start_ms": start,
                "end_ms": end,
                "lines": lines,
                "source_event_ids": [e["id"] for e in active],
                "ja": " ／ ".join(str(e["ja"]) for e in active),
                "zh": " ／ ".join(str(e["zh"]) for e in active),
            }
        )
    text_parts = []
    for index, cue in enumerate(cues, 1):
        stamp = f"{_fmt_srt_time(cue['start_ms'])} --> {_fmt_srt_time(cue['end_ms'])}"
        text_parts.append(f"{index}\n{stamp}\n" + "\n".join(cue["lines"]))
    projected_events = [
        {
            "id": f"mt-proj-{index:03d}",
            "start_ms": cue["start_ms"],
            "end_ms": cue["end_ms"],
            "ja": cue["ja"],
            "zh": cue["zh"],
            "protected_human": False,
            "review_only": False,
            "exclude_from_srt": False,
            "source_event_ids": cue["source_event_ids"],
        }
        for index, cue in enumerate(cues, 1)
    ]
    return {"cues": cues, "srt": "\n\n".join(text_parts) + "\n", "projected_events": projected_events}


def _fmt_srt_time(milliseconds: int) -> str:
    hours, rem = divmod(milliseconds, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, ms = divmod(rem, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


# ------------------------------------------------------------------- sidecar

def build_sidecar(
    base: dict,
    events: list[dict],
    relations: list[dict],
    relation_decisions: dict,
    *,
    ass_sha256: str | None = None,
    mode: str = "production",
    notes: list[str] | None = None,
) -> dict:
    """Traceability sidecar binding lanes/speaker hints to one human decision set."""
    from m2_v2_core import version as body_version

    by_rel = _relation_lookup(relations)
    kept = kept_events(events)
    kept_ids = {e["id"] for e in kept}
    sidecar_events = []
    for event in kept:
        parallel_relations = []
        for (a, b), relation in by_rel.items():
            if event["id"] not in (a, b):
                continue
            other = b if event["id"] == a else a
            if other in kept_ids and relation_decisions.get(relation["id"], {}).get(
                "classification"
            ) == "true_parallel":
                parallel_relations.append(relation["id"])
        sidecar_events.append(
            {
                "id": event["id"],
                "display_lane": effective_lane(event),
                "speaker_hint": str(event.get("speaker_hint") or "") or None,
                "parallel_relation_ids": sorted(parallel_relations),
                "disposition": event.get("disposition"),
                "review_confirmed_at": event.get("review_confirmed_at"),
            }
        )
    _, warnings = multitrack_issues(events, relations, relation_decisions)
    boundaries = sorted({e["start_ms"] for e in kept} | {e["end_ms"] for e in kept})
    manual_layout = []
    for start, end in zip(boundaries, boundaries[1:]):
        active = [e for e in kept if e["start_ms"] <= start and e["end_ms"] >= end]
        if len(active) > 2:
            manual_layout.append({"instant_ms": start, "event_ids": [e["id"] for e in active]})
    return {
        "schema": SIDECAR_SCHEMA,
        "mode": mode,
        "batch": base.get("batch"),
        "run_id": base.get("run_id"),
        "base_version": base.get("version"),
        "audio_sha256": base.get("audio_sha256"),
        "source_range_ms": [base.get("source_start_ms"), base.get("source_end_ms")],
        "feedback_body_hash": body_version(events),
        "ass_sha256": ass_sha256,
        "authoritative_representation": "internal per-utterance events; ASS is the multi-lane rendering; SRT is a time-sliced compatibility projection",
        "events": sidecar_events,
        "needs_manual_layout": manual_layout,
        "warnings": warnings,
        "notes": notes or [],
        "audio_verified_claimed": False,
    }


# ----------------------------------------------------------------------- CLI

def export_multitrack(base: dict, record: dict, out_dir: Path, *, mode: str = "production",
                      allow_synthetic: bool = False) -> dict:
    """Internal entry used by the CLI and by offline tests.

    ``allow_synthetic`` is a keyword-only function parameter on purpose: the
    public CLI NEVER sets it, so self-declared synthetic fixtures are rejected
    by the CLI regardless of any argument. Only test code importing this
    module can pass ``allow_synthetic=True`` for clearly marked offline runs.
    """
    out_dir = Path(out_dir)
    record_dict, window_reviews, relation_decisions = _load_record_dict(record)
    events = record_dict["events"]
    synthetic_input = is_synthetic_record(record_dict)
    # Synthetic fixtures are never accepted through the public CLI in any mode.
    # Only direct test-helper calls may opt into an explicitly marked fixture.
    if synthetic_input and not allow_synthetic:
        raise ValueError(SYNTHETIC_REJECTION)
    if out_dir.exists():
        raise ValueError("输出目录已存在；请选择新目录。")

    import hashlib

    from blind01_grouped_review import compute_windows

    windows, relations = compute_windows(base["events"], base["source_start_ms"], base["source_end_ms"])
    issues, warnings = global_timeline_issues_v2(base, events, windows, window_reviews, relations)
    if mode == "production" and issues:
        raise ValueError("production 模式存在阻断问题，未生成产物：\n" + "\n".join(issues[:40]))
    kept = kept_events(events)
    if not kept:
        raise ValueError("记录中没有保留为字幕的事件。")
    ass_result = build_multitrack_ass(kept)
    projection = project_srt(kept)
    sidecar = build_sidecar(
        base, events, relations, relation_decisions, mode=mode,
        notes=(["preview 模式：存在未完成的人工处置，产物仅供预览，不可冻结或学习。"] if issues else [])
        + (["输入记录声明 synthetic=true：离线合成夹具，仅供预览，不可冻结或学习。"] if synthetic_input else []),
    )
    sidecar["synthetic_input"] = synthetic_input
    out_dir.mkdir(parents=True)
    ass_path = out_dir / "multitrack.ass"
    srt_path = out_dir / "multitrack_compatibility.srt"
    ass_path.write_text(ass_result["ass"], encoding="utf-8")
    srt_path.write_text(projection["srt"], encoding="utf-8")
    sidecar["ass_sha256"] = hashlib.sha256(ass_path.read_bytes()).hexdigest()
    (out_dir / "multitrack_sidecar.json").write_text(
        json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = {
        "mode": mode,
        "synthetic_input": synthetic_input,
        "blocking_issues": issues,
        "warnings": warnings,
        "kept_events": len(kept),
        "ass": {"path": str(ass_path), "dialogue_count": ass_result["dialogue_count"], "lanes": ass_result["lanes"]},
        "srt_projection": {"path": str(srt_path), "cue_count": len(projection["cues"])},
        "sidecar": str(out_dir / "multitrack_sidecar.json"),
        "model_calls": 0,
    }
    (out_dir / "multitrack_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def _load_record_dict(record: dict) -> tuple[dict, dict, dict]:
    grouped = record.get("grouped_review") or {}
    window_reviews = grouped.get("window_reviews") or {}
    relation_decisions = {
        rel_id: state for wr in window_reviews.values() for rel_id, state in (wr.get("relations") or {}).items()
    }
    return record, window_reviews, relation_decisions


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="review_base.json of the run")
    parser.add_argument("--record", type=Path, required=True, help="page export (progress or formal feedback)")
    parser.add_argument("--out-dir", type=Path, required=True, help="new output directory (never overwritten)")
    parser.add_argument("--mode", choices=("production", "preview"), default="production")
    args = parser.parse_args()
    # No synthetic bypass exists on the CLI. Self-declared synthetic records
    # are rejected in every mode; offline tests import the helper directly.
    base = json.loads(args.base.read_text(encoding="utf-8"))
    record = json.loads(args.record.read_text(encoding="utf-8"))
    report = export_multitrack(base, record, args.out_dir, mode=args.mode)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
