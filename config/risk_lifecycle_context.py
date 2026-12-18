"""Normalize saved QA, Supervisor, remedy, and seam evidence for risk triage.

This adapter is shared by production Editorial and offline replay. It only
attaches traceable context; issue decisions remain in
``post_editorial_review_triage.apply_post_editorial_triage``.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

from post_editorial_review_triage import load_saved_lifecycle_evidence


def seam_index(transcript_path: Path) -> dict[str, dict]:
    if not transcript_path.is_file():
        return {}
    transcript = json.loads(transcript_path.read_text(encoding="utf-8"))
    result = {}
    seam_audit = transcript.get("seam_audit") or {}
    for seam in seam_audit.get("seams") or []:
        seam_number = int(seam.get("seam_index", 0))
        for item_number, item in enumerate(seam.get("pending_seam_items") or [], 1):
            seam_id = f"seam-{seam_number:02d}-{item_number:02d}"
            a = item.get("candidate_a") or {}
            b = item.get("candidate_b") or {}
            result[seam_id] = dict(
                seam_id=seam_id,
                status=item.get("status"),
                reason=item.get("reason"),
                candidate_a=dict(part=a.get("part"), index=a.get("index"), ja=a.get("ja")),
                candidate_b=dict(part=b.get("part"), index=b.get("index"), ja=b.get("ja")),
                overlap_window_seconds=seam.get("overlap_window_seconds"),
                summary=(f"{a.get('ja', '')} ⇄ {b.get('ja', '')}；{item.get('reason', '')}"),
                evidence_ref=("agy_scribe_transcript.json#/seam_audit/seams/"
                              f"{seam_number}/pending_seam_items/{item_number - 1}"),
            )
    return result


def enrich_triage_context(base: dict, inputs: dict, routing: dict, remedies: list[dict],
                          seam_lookup: dict[str, dict]) -> None:
    input_tasks = {str(item.get("id")): item for item in inputs.get("tasks", [])}
    routes = routing.get("event_disposition") or {}
    remedy_by_event = {str(item.get("event_id")): item for item in remedies}
    for event in base.get("events", []):
        event_id = str(event["id"])
        task = input_tasks.get(event_id, {})
        route = routes.get(event_id, {})
        remedy = remedy_by_event.get(event_id, {})
        seam_ids = list(task.get("pending_seam_items") or [])
        event["triage_context"] = dict(
            boundary_truncated=bool(task.get("boundary_truncated")),
            has_substantive_seam=bool(task.get("has_substantive_seam")),
            source_precision=copy.deepcopy(task.get("source_precision") or {}),
            pending_seam_items=seam_ids,
            seam_details=[copy.deepcopy(seam_lookup[sid]) for sid in seam_ids if sid in seam_lookup],
            route_action=route.get("disposition"),
            route_reason=route.get("reason"),
            event_disposition=route.get("status"),
            remedy_status=remedy.get("status"),
            remedy_window_id=(remedy.get("window_id")
                              or (event.get("post_remedy_coverage") or {}).get("window", {}).get("window_id")),
            remedy_request=dict(requested_action=remedy.get("requested_action"),
                                reason=remedy.get("reason"), start_ms=remedy.get("start_ms"),
                                end_ms=remedy.get("end_ms"), provider=remedy.get("provider")),
            trace_refs=[
                f"inputs.json#/tasks[id={event_id}]",
                f"supervisor_routing.json#/event_disposition/{event_id}",
                f"editorial_result.json#/machine_updates/{event_id}",
                f"editorial_result.json#/remaining_human_questions/{event_id}",
                f"remedies.json#/event_id={event_id}",
            ],
        )

    load_saved_lifecycle_evidence(base, inputs)
