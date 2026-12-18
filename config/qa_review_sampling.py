"""Shared deterministic policy for independent low-risk QA sampling."""
from __future__ import annotations

import hashlib
import json
import math
import random
import unicodedata

POLICY_VERSION = "qa-low-risk-sample-v1"
MINIMUM_SAMPLE_SIZE = 10
SAMPLE_FRACTION = 0.10
SAMPLING_STATES = {
    "sampling_disabled",
    "sampling_unconfigured",
    "sampling_enabled_but_empty",
    "sampling_enabled",
}


def sample_target(population: int) -> int:
    """Match the production QA rule: at least 10 or 10%, capped at population."""
    size = max(0, int(population))
    return min(size, max(MINIMUM_SAMPLE_SIZE, math.ceil(size * SAMPLE_FRACTION))) if size else 0


def upstream_sampling_state(metadata) -> str:
    """Classify old and new QA receipts without treating an empty set as disabled."""
    if not isinstance(metadata, dict):
        return "sampling_unconfigured"
    if metadata.get("enabled") is False:
        return "sampling_disabled"
    stated = metadata.get("status") or metadata.get("sampling_status")
    if stated in SAMPLING_STATES:
        return stated
    ids = metadata.get("sampled_event_ids")
    if isinstance(ids, list) and ids:
        return "sampling_enabled"
    if any(key in metadata for key in (
            "sampled_event_ids", "selected_count", "sample_size_requested", "population")):
        return "sampling_enabled_but_empty"
    return "sampling_unconfigured"


def stable_event_key(event: dict) -> str:
    """Identity used for selection, deliberately independent of run/event IDs."""
    payload = {
        "start_ms": int(event.get("start_ms", 0)),
        "end_ms": int(event.get("end_ms", 0)),
        "review_only": bool(event.get("review_only", event.get("exclude_from_srt", False))),
        "ja": unicodedata.normalize("NFKC", str(event.get("ja") or "")).strip(),
        "zh": unicodedata.normalize("NFKC", str(event.get("zh") or "")).strip(),
        "exclude_from_srt": bool(event.get("exclude_from_srt", False)),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_seed(seed_material: str) -> str:
    return hashlib.sha256(f"{POLICY_VERSION}|{seed_material}".encode("utf-8")).hexdigest()


def select_sample(events: list[dict], target: int, seed_material: str) -> list[dict]:
    """Choose by stable event content so input order and remapped IDs do not matter."""
    ordered = sorted(events, key=stable_event_key)
    seed = stable_seed(seed_material)
    return random.Random(seed).sample(ordered, min(max(0, int(target)), len(ordered)))
