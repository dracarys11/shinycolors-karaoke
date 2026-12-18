"""Deterministic overlap-window grouping and strict Patch10 review preflight."""
from __future__ import annotations

import difflib
import unicodedata
from collections import defaultdict


EVENT_IMMUTABLE_FIELDS = ("protected_human", "review_only", "must_review", "sample")
EVENT_ACTIONS = {"keep", "merge_into", "exclude_duplicate", "keep_parallel", "unresolved"}
RELATION_ACTIONS = {"possible_duplicate", "true_parallel", "unresolved"}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(c for c in text if not c.isspace() and unicodedata.category(c)[0] not in "PSZC")


def compute_windows(events: list[dict], source_start_ms: int, source_end_ms: int,
                    *, context_ms: int = 350) -> tuple[list[dict], list[dict]]:
    """Build connected components of strict interval overlaps, preserving each event."""
    by_id = {e["id"]: e for e in events}
    if len(by_id) != len(events):
        raise ValueError("Candidate event IDs must be unique")
    ordered = sorted(events, key=lambda e: (e["start_ms"], e["end_ms"], e["id"]))
    components: list[list[dict]] = []
    current: list[dict] = []
    current_end = -1
    for event in ordered:
        start, end = event.get("start_ms"), event.get("end_ms")
        if not isinstance(start, int) or isinstance(start, bool) or not isinstance(end, int) or isinstance(end, bool) or end <= start:
            raise ValueError(f"Invalid candidate interval: {event.get('id')}")
        if current and start >= current_end:
            components.append(current)
            current = []
            current_end = -1
        current.append(event)
        current_end = max(current_end, end)
    if current:
        components.append(current)

    relations: list[dict] = []
    relation_by_window: dict[int, list[str]] = defaultdict(list)
    event_window: dict[str, int] = {}
    for index, component in enumerate(components, 1):
        for event in component:
            event_window[event["id"]] = index

    # The relation set is independently recomputed from event intervals; it does
    # not trust the old audit's adjacency-only list.
    for i, left in enumerate(ordered):
        for right in ordered[i + 1:]:
            if right["start_ms"] >= left["end_ms"]:
                break
            overlap_ms = min(left["end_ms"], right["end_ms"]) - max(left["start_ms"], right["start_ms"])
            if overlap_ms <= 0:
                continue
            similarity = difflib.SequenceMatcher(None, _norm(left.get("ja", "")), _norm(right.get("ja", "")), autojunk=False).ratio()
            relation_id = f"rel-{len(relations) + 1:03d}"
            hint = ("日文相似，可能重复；仍需听音判断。" if similarity >= 0.8 else
                    "日文不同；可能并行发言、分句或识别分歧，仍需听音判断。")
            relation = {
                "id": relation_id,
                "window_id": f"window-{event_window[left['id']]:03d}",
                "left_id": left["id"], "right_id": right["id"],
                "left_start_ms": left["start_ms"], "left_end_ms": left["end_ms"],
                "right_start_ms": right["start_ms"], "right_end_ms": right["end_ms"],
                "overlap_ms": overlap_ms,
                "text_similarity": round(similarity, 4),
                "hint": hint,
                "initial_classification": "pending_human_review",
            }
            relations.append(relation)
            relation_by_window[event_window[left["id"]]].append(relation_id)

    windows = []
    for index, component in enumerate(components, 1):
        start = min(e["start_ms"] for e in component)
        end = max(e["end_ms"] for e in component)
        windows.append({
            "id": f"window-{index:03d}",
            "start_ms": start,
            "end_ms": end,
            "play_start_ms": max(source_start_ms, start - context_ms),
            "play_end_ms": min(source_end_ms, end + context_ms),
            "event_ids": [e["id"] for e in component],
            "relation_ids": relation_by_window[index],
            "event_count": len(component),
            "overlap_relation_count": len(relation_by_window[index]),
        })
    return windows, relations


def global_timeline_issues(base: dict, events: list[dict]) -> list[str]:
    """Mirror the project freeze contract and report every selected overlap pair."""
    issues: list[str] = []
    original = {e["id"]: e for e in base.get("events", [])}
    ids = [e.get("id") for e in events]
    if len(events) != len(original) or len(set(ids)) != len(ids) or set(ids) != set(original):
        return ["字幕事件ID缺失、重复或与原始189条不一致。"]
    start_bound, end_bound = base["source_start_ms"], base["source_end_ms"]
    selected = []
    for event in events:
        old = original[event["id"]]
        if any(event.get(k) != old.get(k) for k in EVENT_IMMUTABLE_FIELDS):
            issues.append(f"{event['id']}：不可变审核字段被修改。")
        if event.get("audio_verification"):
            issues.append(f"{event['id']}：本审核页不得生成 AudioVerified。")
        if (old.get("must_review") or old.get("sample")) and (event.get("acceptance") != "HumanAccepted" or not event.get("review_confirmed_at")):
            issues.append(f"{event['id']}：必审/抽检项尚未由人工确认。")
        valid_interval = True
        for field in ("start_ms", "end_ms"):
            value = event.get(field)
            if not isinstance(value, int) or isinstance(value, bool):
                issues.append(f"{event['id']}：{field} 必须是整数毫秒。")
                valid_interval = False
                break
        else:
            if not (start_bound <= event["start_ms"] < event["end_ms"] <= end_bound):
                issues.append(f"{event['id']}：时间超出音频范围或时长非正。")
                valid_interval = False
        if event.get("review_only") or event.get("exclude_from_srt"):
            continue
        if not str(event.get("ja", "")).strip() or not str(event.get("zh", "")).strip():
            issues.append(f"{event['id']}：正式字幕缺少日文或中文。")
        if event.get("acceptance") != "HumanAccepted" or not event.get("review_confirmed_at"):
            issues.append(f"{event['id']}：尚未由人工确认。")
        if valid_interval:
            selected.append(event)

    selected.sort(key=lambda e: (e.get("start_ms", -1), e.get("end_ms", -1), e["id"]))
    active: list[dict] = []
    for event in selected:
        start = event.get("start_ms")
        if not isinstance(start, int) or isinstance(start, bool):
            continue
        active = [other for other in active if other.get("end_ms", -1) > start]
        for other in active:
            issues.append(f"全局时间重叠：{other['id']} ({other['start_ms']}–{other['end_ms']}) 与 {event['id']} ({event['start_ms']}–{event['end_ms']})。")
        active.append(event)
    return issues


def review_state_issues(base: dict, events: list[dict], windows: list[dict], window_reviews: dict) -> list[str]:
    """Check explicit window dispositions before allowing production feedback export."""
    issues = global_timeline_issues(base, events)
    event_by_id = {e["id"]: e for e in events}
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
            if action not in EVENT_ACTIONS - {"unresolved"}:
                issues.append(f"{event_id}：未完成处置或仍标为无法裁定。")
                continue
            reason = str(decision.get("reason", "")).strip()
            event = event_by_id[event_id]
            if action in {"exclude_duplicate", "merge_into"} and not reason:
                issues.append(f"{event_id}：合并或排除必须记录原因。")
            if action == "exclude_duplicate" and not event.get("exclude_from_srt"):
                issues.append(f"{event_id}：排除重复的处置与SRT选择不一致。")
            if action in {"keep", "keep_parallel"} and event.get("exclude_from_srt"):
                issues.append(f"{event_id}：保留字幕的处置与SRT选择不一致。")
            if action == "merge_into":
                target_id = decision.get("merge_into")
                target = event_by_id.get(target_id)
                target_decision = decisions.get(target_id, {})
                if target_id not in window["event_ids"] or target is None or target_id == event_id:
                    issues.append(f"{event_id}：合并目标必须是同一窗口中的另一条候选。")
                elif target_decision.get("action") not in {"keep", "keep_parallel"} or target.get("exclude_from_srt"):
                    issues.append(f"{event_id}：合并目标必须保留为字幕。")
                if not decision.get("merge_content_confirmed"):
                    issues.append(f"{event_id}：请确认已手工把要保留的内容并入目标双语正文。")
                if not event.get("exclude_from_srt"):
                    issues.append(f"{event_id}：合并来源必须从SRT排除，同时保留事件记录。")

        relations = state.get("relations", {})
        for relation_id in window["relation_ids"]:
            classification = relations.get(relation_id, {}).get("classification")
            reason = str(relations.get(relation_id, {}).get("reason", "")).strip()
            if classification not in RELATION_ACTIONS:
                issues.append(f"{relation_id}：重叠关系尚未分类。")
            elif classification == "unresolved" and not reason:
                issues.append(f"{relation_id}：无法裁定的重叠关系需要记录原因。")
    return issues
