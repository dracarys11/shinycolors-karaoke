"""SQLite-backed lifecycle and publication contract for QA Agent memory.

SQLite is authoritative for ingestion state and the current JSON snapshot.
The existing JSON file remains the compatibility projection for current
consumers. Candidate knowledge is never returned by ordinary retrieval.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid


CONTRACT_VERSION = "memory-ingestion-contract-1.1"
STATES = {
    "CANDIDATE", "DUPLICATE", "PENDING_CONFLICT", "PENDING_PROVENANCE",
    "APPROVED", "ACTIVE", "SUPERSEDED", "REJECTED",
}


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    payload = value if isinstance(value, (bytes, bytearray)) else canonical_json(value).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def ledger_path(memory_path) -> Path:
    path = Path(memory_path)
    return path.with_name(path.stem + ".ingestion.sqlite3")


def authority_marker_path(memory_path) -> Path:
    """Small tombstone distinguishing an uninitialized legacy JSON from a lost ledger."""
    return Path(str(ledger_path(memory_path)) + ".authoritative")


def _lock_path(memory_path) -> Path:
    return Path(str(ledger_path(memory_path)) + ".lock")


@contextmanager
def _exclusive_lock(memory_path):
    lock_path = _lock_path(memory_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _connect(path, *, write=False):
    connection = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=30000")
    if write:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
    return connection


def _schema_paths():
    config = Path(__file__).resolve().parent
    return (config / "memory_ingestion_contract.sql",)


def _apply_schema(connection):
    for schema_path in _schema_paths():
        connection.executescript(schema_path.read_text(encoding="utf-8"))
    legacy_receipts = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_memory_approval_receipts'"
    ).fetchone()
    if legacy_receipts:
        receipt_count = connection.execute("SELECT count(*) FROM agent_memory_approval_receipts").fetchone()[0]
        if receipt_count == 0:
            connection.execute("DROP TABLE agent_memory_approval_receipts")
    row = connection.execute(
        "SELECT value FROM agent_memory_contract_meta WHERE key='contract_version'"
    ).fetchone()
    if row and row["value"] != CONTRACT_VERSION:
        raise ValueError("Unsupported memory ingestion ledger version: " + row["value"])
    connection.execute(
        "INSERT OR IGNORE INTO agent_memory_contract_meta(key,value) VALUES('contract_version',?)",
        (CONTRACT_VERSION,),
    )


def _source_interval(source):
    """Return a source-relative interval, normalizing clip-local times when possible."""
    start = source.get("absolute_start_ms", source.get("start_ms"))
    end = source.get("absolute_end_ms", source.get("end_ms"))
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in (start, end)):
        return None, None
    if start < 0 or end <= start:
        return None, None
    range_start, range_end = source.get("source_start_ms"), source.get("source_end_ms")
    if all(isinstance(value, int) and not isinstance(value, bool) for value in (range_start, range_end)):
        if range_start <= start < end <= range_end:
            return start, end
        duration = range_end - range_start
        if 0 <= start < end <= duration:
            return range_start + start, range_start + end
    return start, end


def _identity_for_case(case, *, multitrack=False):
    source = case.get("source") or {}
    prior = source.get("source_identity") if isinstance(source.get("source_identity"), dict) else {}
    decision = case.get("decision") or {}
    event_id = (
        prior.get("stable_event_id") or prior.get("event_id")
        or source.get("stable_event_id") or source.get("event_id")
        or source.get("source_event_id") or decision.get("stable_event_id")
    )
    source_id = prior.get("source_id") or prior.get("recording_id") or source.get("source_id") or source.get("recording_id")
    audio_sha256 = (
        prior.get("audio_sha256") or source.get("source_audio_sha256")
        or source.get("input_audio_sha256") or source.get("audio_sha256")
    )
    # Speaker identity may help distinguish parallel events. A display lane is
    # only a layout choice and must never become source identity.
    speaker_id = prior.get("speaker_id") or source.get("speaker_id") or source.get("source_speaker_id")
    display_lane = source.get("display_lane")
    if display_lane is None:
        display_lane = source.get("lane_id")
    track_id = source.get("source_track_id") or source.get("track_id")
    lineage = (
        prior.get("lineage") or source.get("lineage")
        or source.get("parent_event_ids") or source.get("merged_from")
    )
    if isinstance(lineage, list):
        lineage = sorted(set(str(value) for value in lineage))
    elif lineage:
        lineage = [str(lineage)]
    batch = case.get("batch") or source.get("batch")
    run_id = source.get("run_id") or source.get("original_run_id")
    start_ms, end_ms = _source_interval(source)
    explicit_stable_event_id = (
        prior.get("stable_event_id") or source.get("stable_event_id")
        or source.get("origin_event_id")
    )
    is_multitrack = bool(multitrack or source.get("multitrack") or source.get("is_multitrack"))
    identity = {
        "recording_id": source_id,
        "audio_sha256": audio_sha256,
        "source_audio_sha256": source.get("source_audio_sha256") or source.get("input_audio_sha256"),
        "batch": batch,
        "run_id": run_id,
        "stable_event_id": event_id,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "speaker_id": speaker_id,
        "display_lane": display_lane,
        "source_track_id": track_id,
        "lineage": lineage,
        "multitrack": is_multitrack,
    }
    missing = []
    if not (source_id or audio_sha256):
        missing.append("recording_id_or_audio_sha256")
    has_interval = start_ms is not None and end_ms is not None
    if not (lineage or has_interval or explicit_stable_event_id or (event_id and batch)):
        missing.append("stable_event_id_or_source_interval")
    if is_multitrack and not (lineage or explicit_stable_event_id or speaker_id):
        missing.append("speaker_or_lineage_identity")
    if missing:
        return identity, None, missing
    recording = {"recording_id": str(source_id)} if source_id else {}
    if audio_sha256:
        recording["audio_sha256"] = str(audio_sha256)
    source_audio_sha256 = identity.get("source_audio_sha256")
    if source_audio_sha256:
        recording["source_audio_sha256"] = str(source_audio_sha256)
    if lineage:
        event_anchor = {"lineage": lineage}
        identity["identity_basis"] = "recording_and_lineage"
    elif has_interval:
        event_anchor = {"source_interval_ms": [start_ms, end_ms]}
        if is_multitrack:
            if speaker_id is not None:
                event_anchor["speaker_id"] = str(speaker_id)
            elif explicit_stable_event_id:
                event_anchor["stable_event_id"] = str(explicit_stable_event_id)
        identity["identity_basis"] = "recording_and_source_interval"
    elif explicit_stable_event_id:
        event_anchor = {"stable_event_id": str(explicit_stable_event_id)}
        identity["identity_basis"] = "recording_and_explicit_stable_event_id"
    else:
        # Last-resort mapping is intentionally batch-scoped. It can deduplicate
        # a legacy reimport but cannot claim cross-batch identity.
        event_anchor = {"legacy_batch_event_id": [str(batch), str(event_id)]}
        identity["identity_basis"] = "legacy_batch_event_id"
    key_projection = {"recording": recording, "event": event_anchor}
    return identity, digest(key_projection), []


def _revision_projection(case):
    source = case.get("source") or {}
    decision = case.get("decision") or {}
    after = case.get("after") or {}
    start_ms, end_ms = _source_interval(source)
    return {
        "ja": after.get("ja"),
        "zh": after.get("zh"),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "exclude_from_srt": decision.get("type") == "allowed_omission",
        "speaker_id": source.get("speaker_id"),
        "lineage": source.get("lineage") or source.get("parent_event_ids") or source.get("merged_from"),
    }


def _legacy_source_tuple(case):
    source = case.get("source") or {}
    return (
        case.get("batch") or source.get("batch"),
        source.get("event_id") or source.get("source_event_id"),
        source.get("start_ms", source.get("source_start_ms")),
        source.get("end_ms", source.get("source_end_ms")),
        source.get("speaker_id") or source.get("source_speaker_id"),
    )


def _legacy_match(candidate, prior_case):
    c_batch, c_event, c_start, c_end, c_track = _legacy_source_tuple(candidate)
    p_batch, p_event, p_start, p_end, p_track = _legacy_source_tuple(prior_case)
    candidate_source = candidate.get("source") or {}
    prior_source = prior_case.get("source") or {}
    c_identity, _, _ = _identity_for_case(candidate)
    p_identity, _, _ = _identity_for_case(prior_case)
    same_recording = bool(
        (c_identity.get("recording_id") and c_identity.get("recording_id") == p_identity.get("recording_id"))
        or (c_identity.get("audio_sha256") and c_identity.get("audio_sha256") == p_identity.get("audio_sha256"))
        or (c_identity.get("source_audio_sha256") and c_identity.get("source_audio_sha256") == p_identity.get("source_audio_sha256"))
    )
    c_lineage, p_lineage = c_identity.get("lineage"), p_identity.get("lineage")
    if c_lineage and p_lineage and not (set(c_lineage) & set(p_lineage)):
        return None
    if (c_identity.get("multitrack") and p_identity.get("multitrack")
            and c_identity.get("speaker_id") and p_identity.get("speaker_id")
            and c_identity["speaker_id"] != p_identity["speaker_id"]):
        return None
    c_start, c_end = c_identity.get("start_ms"), c_identity.get("end_ms")
    p_start, p_end = p_identity.get("start_ms"), p_identity.get("end_ms")
    interval_match = all(isinstance(v, int) for v in (c_start, c_end, p_start, p_end)) and max(c_start, p_start) < min(c_end, p_end)
    same_batch = bool(c_batch and str(c_batch) == str(p_batch))
    if same_batch and c_track is not None and p_track is not None and str(c_track) != str(p_track):
        return None
    if same_batch and c_event and p_event and str(c_event) == str(p_event):
        reason = "same_batch_stable_event_id_legacy_mapping"
    elif same_batch and interval_match:
        reason = "same_batch_overlapping_interval_possible_lineage"
    elif same_recording and interval_match:
        overlap = min(c_end, p_end) - max(c_start, p_start)
        if overlap / max(1, min(c_end - c_start, p_end - p_start)) < 0.8:
            return None
        reason = "same_recording_resliced_interval_possible_lineage"
    else:
        return None
    diff = _changed_fields(_revision_projection(prior_case), _revision_projection(candidate))
    return {"case_id": prior_case.get("case_id"), "reason": reason, "changed_fields": diff}


def _changed_fields(old, new):
    names = sorted(set(old) | set(new))
    return [
        {"field": name, "old": old.get(name), "new": new.get(name)}
        for name in names if old.get(name) != new.get(name)
    ]


def _atomic_write_text(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def _snapshot_row(connection):
    return connection.execute(
        """SELECT s.snapshot_id,s.sha256,s.memory_json
           FROM agent_memory_current_snapshot c
           JOIN agent_memory_snapshots s ON s.snapshot_id=c.snapshot_id
           WHERE c.singleton=1"""
    ).fetchone()


def _assert_projection_in_sync(memory_path, snapshot):
    path = Path(memory_path)
    if path.exists() and sha_text(path.read_text(encoding="utf-8")) != snapshot["sha256"]:
        raise ValueError("JSON compatibility projection is stale; run recover-json before continuing")


def _insert_audit(connection, *, action, revision_id=None, case_id=None,
                  prior_state=None, new_state=None, detail=None):
    connection.execute(
        """INSERT INTO agent_memory_ingestion_audit
           (audit_id,revision_id,case_id,action,prior_state,new_state,detail_json,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (uuid.uuid4().hex, revision_id, case_id, action, prior_state, new_state,
         canonical_json(detail or {}), now_utc()),
    )


def _insert_snapshot(connection, memory_json, *, parent_id, reason):
    snapshot_hash = sha_text(memory_json)
    snapshot_id = digest({"snapshot_sha256": snapshot_hash, "reason": reason})
    connection.execute(
        """INSERT OR IGNORE INTO agent_memory_snapshots
           (snapshot_id,sha256,parent_snapshot_id,memory_json,created_at,reason)
           VALUES(?,?,?,?,?,?)""",
        (snapshot_id, snapshot_hash, parent_id, memory_json, now_utc(), reason),
    )
    connection.execute(
        """INSERT INTO agent_memory_current_snapshot(singleton,snapshot_id) VALUES(1,?)
           ON CONFLICT(singleton) DO UPDATE SET snapshot_id=excluded.snapshot_id""",
        (snapshot_id,),
    )
    return snapshot_id, snapshot_hash


def _bootstrap(connection, memory_path, memory):
    current = _snapshot_row(connection)
    if current:
        _atomic_write_text(authority_marker_path(memory_path), canonical_json({
            "contract_version": CONTRACT_VERSION,
            "initial_snapshot_id": current["snapshot_id"],
        }) + "\n")
        return current
    path = Path(memory_path)
    if path.exists():
        memory_json = path.read_text(encoding="utf-8")
        baseline = json.loads(memory_json)
    else:
        baseline = memory or {"schema": "m2-qa-agent-memory-1", "cases": []}
        memory_json = json.dumps(baseline, ensure_ascii=False, indent=2) + "\n"
    if baseline.get("schema") != "m2-qa-agent-memory-1" or not isinstance(baseline.get("cases"), list):
        raise ValueError("Unsupported feedback memory; refusing to initialize ingestion ledger")
    snapshot_id, _ = _insert_snapshot(connection, memory_json, parent_id=None, reason="legacy_json_bootstrap")
    by_source = {}
    rows = []
    for case in baseline["cases"]:
        case_id = case.get("case_id")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError("Legacy memory case is missing case_id")
        identity, source_key, missing = _identity_for_case(case)
        projection = _revision_projection(case)
        body_id = digest(projection)
        rows.append((case, case_id, identity, source_key, missing, body_id))
        if source_key:
            by_source.setdefault(source_key, {}).setdefault(body_id, []).append(case_id)
    source_state = {}
    for source_key, revisions in by_source.items():
        source_state[source_key] = "ACTIVE" if len(revisions) == 1 else "PENDING_CONFLICT"
    now = now_utc()
    for case, case_id, identity, source_key, missing, body_id in rows:
        if source_key:
            revision_id = digest({"source_key": source_key, "body_revision_id": body_id})
            state = source_state[source_key]
            provenance_state = "mapped_legacy_identity"
        else:
            revision_id = digest({"legacy_case_id": case_id, "body_revision_id": body_id})
            state = "ACTIVE"
            provenance_state = "legacy_unmapped_read_only"
        existing = connection.execute(
            "SELECT revision_id,state FROM agent_memory_revisions WHERE revision_id=?",
            (revision_id,),
        ).fetchone()
        if not existing:
            connection.execute(
                """INSERT INTO agent_memory_revisions
                   (revision_id,source_key,body_revision_id,state,provenance_state,
                    source_identity_json,payload_json,batch,event_id,start_ms,end_ms,track_identity,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (revision_id, source_key, body_id, state, provenance_state,
                 canonical_json(identity), canonical_json(case), case.get("batch"),
                 identity.get("stable_event_id"), identity.get("start_ms"), identity.get("end_ms"),
                 str(identity.get("speaker_id") or identity.get("source_track_id"))
                 if identity.get("speaker_id") is not None or identity.get("source_track_id") is not None else None,
                 now, now),
            )
        case_state = state
        if source_key and len(by_source[source_key][body_id]) > 1:
            siblings = by_source[source_key][body_id]
            case_state = "ACTIVE" if case_id == siblings[0] and state == "ACTIVE" else "DUPLICATE"
        connection.execute(
            """INSERT OR IGNORE INTO agent_memory_cases(case_id,revision_id,state,payload_json,created_at)
               VALUES(?,?,?,?,?)""",
            (case_id, revision_id, case_state, canonical_json(case), now),
        )
        if state == "PENDING_CONFLICT":
            conflict_id = digest({"legacy_conflict": source_key, "revision_id": revision_id})
            connection.execute(
                """INSERT OR IGNORE INTO agent_memory_conflict_queue
                   (conflict_id,revision_id,state,detail_json,created_at)
                   VALUES(?,?,?,?,?)""",
                (conflict_id, revision_id, state, canonical_json({
                    "kind": "ambiguous_legacy_versions",
                    "source_key": source_key,
                    "body_revision_id": body_id,
                    "legacy_case_ids": by_source[source_key][body_id],
                    "reason": "Legacy cases share a mapped source but have different bodies; no winner was selected.",
                }), now),
            )
    _insert_audit(
        connection, action="legacy_json_bootstrap", detail={
            "snapshot_id": snapshot_id, "case_count": len(rows),
            "unmapped_legacy_cases": sum(not row[3] for row in rows),
            "note": "Bootstrap is a read-only compatibility mapping; missing provenance is not fabricated.",
        },
    )
    snapshot = _snapshot_row(connection)
    _atomic_write_text(authority_marker_path(memory_path), canonical_json({
        "contract_version": CONTRACT_VERSION,
        "initial_snapshot_id": snapshot["snapshot_id"],
    }) + "\n")
    return snapshot


def current_snapshot(memory_path):
    path = ledger_path(memory_path)
    if not path.exists():
        return None
    connection = _connect(path)
    try:
        row = _snapshot_row(connection)
        if not row:
            return None
        if sha_text(row["memory_json"]) != row["sha256"]:
            raise ValueError("SQLite memory snapshot hash mismatch; retrieval blocked")
        return {
            "snapshot_id": row["snapshot_id"],
            "sha256": row["sha256"],
            "memory_json": row["memory_json"],
        }
    finally:
        connection.close()


def active_case_ids(memory_path):
    path = ledger_path(memory_path)
    if not path.exists():
        return None
    connection = _connect(path)
    try:
        return {
            row["case_id"] for row in connection.execute(
                "SELECT case_id FROM agent_memory_cases WHERE state='ACTIVE'"
            )
        }
    finally:
        connection.close()


def sync_json_snapshot(memory_path):
    """Rebuild the compatibility JSON file from the committed SQLite snapshot."""
    snapshot = current_snapshot(memory_path)
    if not snapshot:
        raise ValueError("No committed SQLite Memory snapshot is available")
    _atomic_write_text(memory_path, snapshot["memory_json"])
    return snapshot


def _existing_source_revisions(connection, source_key):
    return list(connection.execute(
        """SELECT r.revision_id,r.body_revision_id,r.state,r.payload_json,c.case_id,c.state AS case_state
           FROM agent_memory_revisions r
           LEFT JOIN agent_memory_cases c ON c.revision_id=r.revision_id
           WHERE r.source_key=? ORDER BY r.created_at,r.revision_id""",
        (source_key,),
    ))


def _legacy_candidates(connection, candidate):
    rows = connection.execute(
        """SELECT c.case_id,c.payload_json
           FROM agent_memory_cases c
           JOIN agent_memory_revisions r ON r.revision_id=c.revision_id
           WHERE r.source_key IS NULL AND r.provenance_state='legacy_unmapped_read_only'"""
    )
    matches = []
    for row in rows:
        prior = json.loads(row["payload_json"])
        match = _legacy_match(candidate, prior)
        if match:
            matches.append(match)
    return matches


def _possible_resliced_matches(connection, candidate, source_key):
    """Conservatively find same-recording interval overlaps after a re-slice.

    These are provenance warnings, never automatic duplicates: shifted times or
    changed event IDs need an explicit mapping before approval.
    """
    rows = connection.execute(
        """SELECT r.source_key,c.case_id,c.payload_json
           FROM agent_memory_revisions r
           JOIN agent_memory_cases c ON c.revision_id=r.revision_id
           WHERE r.source_key IS NOT NULL AND c.state IN ('ACTIVE','APPROVED','CANDIDATE',
                 'PENDING_CONFLICT','PENDING_PROVENANCE')"""
    )
    matches = []
    for row in rows:
        if row["source_key"] == source_key:
            continue
        prior = json.loads(row["payload_json"])
        match = _legacy_match(candidate, prior)
        if match and match["reason"] == "same_recording_resliced_interval_possible_lineage":
            matches.append(match)
    return matches


def _quality_observation(connection, case, source_key, revision_id, case_id):
    label = case.get("review_quality_label", "unjudged")
    if label not in {"unjudged", "no_material_error", "material_error", "severe_error"}:
        raise ValueError("Unsupported review quality label: " + str(label))
    if label == "unjudged" and not case.get("notes"):
        return False
    observation = {
        "quality_label": label,
        "event_id": (case.get("source") or {}).get("event_id"),
        "review_sha256": (case.get("source") or {}).get("review_sha256"),
        "notes": case.get("notes"),
        "changed_fields": case.get("changed_fields", []),
    }
    observation_id = digest({
        "source_key": source_key,
        "revision_id": revision_id,
        "quality_label": label,
        "notes": observation["notes"],
    })
    cursor = connection.execute(
        """INSERT OR IGNORE INTO agent_memory_quality_observations
           (observation_id,source_key,revision_id,case_id,quality_label,evidence_json,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (observation_id, source_key, revision_id, case_id, label, canonical_json(observation), now_utc()),
    )
    return cursor.rowcount == 1


def ingest_candidates(memory_path, *, initial_memory, additions, raw_feedback_sha256,
                      canonical_submission, publication=None, failure_hook=None):
    """Durably stage validated cases without promoting them into retrieval."""
    path = ledger_path(memory_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if failure_hook:
        failure_hook("before_sqlite_open")
    with _exclusive_lock(memory_path):
        connection = _connect(path, write=True)
        try:
            _apply_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            current = _bootstrap(connection, memory_path, initial_memory)
            _assert_projection_in_sync(memory_path, current)
            if failure_hook:
                failure_hook("after_bootstrap")
            submission_hash = digest(canonical_submission)
            submission_id = digest({"contract": CONTRACT_VERSION, "submission": submission_hash})
            connection.execute(
                """INSERT OR IGNORE INTO agent_memory_submissions
                   (submission_id,canonical_sha256,created_at,summary_json)
                   VALUES(?,?,?,?)""",
                (submission_id, submission_hash, now_utc(), canonical_json({"case_count": len(additions)})),
            )
            result = {
                "submission_id": submission_id,
                "submission_sha256": submission_hash,
                "raw_feedback_sha256": raw_feedback_sha256,
                "candidate_case_ids": [],
                "duplicates": [],
                "conflicts": [],
                "pending_provenance": [],
                "quality_observations_added": 0,
                "active_case_count": connection.execute(
                    "SELECT COUNT(*) AS n FROM agent_memory_cases WHERE state='ACTIVE'"
                ).fetchone()["n"],
            }
            for original_case in additions:
                case = json.loads(canonical_json(original_case))
                identity, source_key, missing = _identity_for_case(
                    case, multitrack=bool(case.get("source", {}).get("multitrack"))
                )
                identity["source_key"] = source_key
                case.setdefault("source", {})["source_identity"] = identity
                body = _revision_projection(case)
                body_id = digest(body)
                if source_key:
                    revision_id = digest({"source_key": source_key, "body_revision_id": body_id})
                else:
                    revision_id = digest({
                        "unmapped_source_hint": _legacy_source_tuple(case),
                        "body_revision_id": body_id,
                    })
                case_id = digest({"contract": CONTRACT_VERSION, "revision_id": revision_id})
                case["case_id"] = case_id
                existing_same = connection.execute(
                    "SELECT revision_id,state,payload_json FROM agent_memory_revisions WHERE revision_id=?",
                    (revision_id,),
                ).fetchone()
                if existing_same:
                    prior_state = existing_same["state"]
                    if prior_state in {"SUPERSEDED", "REJECTED"}:
                        state = "REJECTED"
                        detail = {
                            "reason": "superseded_or_rejected_revision_reimported",
                            "existing_revision_id": revision_id,
                            "prior_state": prior_state,
                        }
                        result["conflicts"].append({"status": state, "revision_id": revision_id, **detail})
                    else:
                        state = "DUPLICATE"
                        detail = {
                            "reason": "canonical_source_and_revision_already_registered",
                            "existing_revision_id": revision_id,
                            "prior_state": prior_state,
                        }
                        result["duplicates"].append({"status": state, "revision_id": revision_id, **detail})
                    if _quality_observation(connection, case, source_key, revision_id, case_id):
                        result["quality_observations_added"] += 1
                    _insert_audit(
                        connection, action="duplicate_or_stale_reimport", revision_id=revision_id,
                        case_id=case_id, prior_state=prior_state, new_state=state, detail=detail,
                    )
                    continue
                prior_rows = _existing_source_revisions(connection, source_key) if source_key else []
                legacy_matches = _legacy_candidates(connection, case)
                resliced_matches = _possible_resliced_matches(connection, case, source_key)
                if source_key and prior_rows:
                    state = "PENDING_CONFLICT"
                    comparisons = []
                    seen = set()
                    for prior in prior_rows:
                        if prior["revision_id"] in seen:
                            continue
                        seen.add(prior["revision_id"])
                        previous = json.loads(prior["payload_json"])
                        comparisons.append({
                            "revision_id": prior["revision_id"],
                            "case_id": prior["case_id"],
                            "prior_state": prior["state"],
                            "changed_fields": _changed_fields(_revision_projection(previous), body),
                            "prior": _revision_projection(previous),
                            "proposed": body,
                        })
                    detail = {
                        "reason": "same_source_different_revision",
                        "source_key": source_key,
                        "compared_revisions": comparisons,
                        "possible_legacy_matches": legacy_matches + resliced_matches,
                        "proposed_revision_id": revision_id,
                        "proposed_case_id": case_id,
                    }
                    result["conflicts"].append({"status": state, **detail})
                else:
                    if missing or legacy_matches or resliced_matches:
                        state = "PENDING_PROVENANCE"
                        detail = {
                            "reason": ("incomplete_source_identity" if missing else
                                       "possible_legacy_source_mapping" if legacy_matches else
                                       "possible_resliced_source_mapping"),
                            "missing_identity_fields": missing,
                            "possible_legacy_matches": legacy_matches + resliced_matches,
                            "source_identity": identity,
                            "provisional_conflict": bool((legacy_matches + resliced_matches)
                                and any(m["changed_fields"] for m in legacy_matches + resliced_matches)),
                        }
                        result["pending_provenance"].append({
                            "status": state, "revision_id": revision_id, "case_id": case_id, **detail,
                        })
                    else:
                        state = "CANDIDATE"
                        detail = {
                            "reason": "new_version_waiting_for_local_publication",
                            "source_identity": identity,
                            "body_revision_id": body_id,
                        }
                        result["candidate_case_ids"].append(case_id)
                now = now_utc()
                connection.execute(
                    """INSERT INTO agent_memory_revisions
                       (revision_id,source_key,body_revision_id,state,provenance_state,
                        source_identity_json,payload_json,batch,event_id,start_ms,end_ms,track_identity,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (revision_id, source_key, body_id, state,
                     "complete" if not missing else "missing:" + ",".join(missing),
                     canonical_json(identity), canonical_json(case), case.get("batch"),
                     identity.get("stable_event_id"), identity.get("start_ms"), identity.get("end_ms"),
                     str(identity.get("speaker_id") or identity.get("source_track_id"))
                     if identity.get("speaker_id") is not None or identity.get("source_track_id") is not None else None,
                     now, now),
                )
                connection.execute(
                    """INSERT INTO agent_memory_cases(case_id,revision_id,state,payload_json,created_at)
                       VALUES(?,?,?,?,?)""",
                    (case_id, revision_id, state, canonical_json(case), now),
                )
                if state in {"PENDING_CONFLICT", "PENDING_PROVENANCE"}:
                    conflict_id = digest({"revision_id": revision_id, "queue_state": state})
                    connection.execute(
                        """INSERT INTO agent_memory_conflict_queue
                           (conflict_id,revision_id,state,detail_json,created_at)
                           VALUES(?,?,?,?,?)""",
                        (conflict_id, revision_id, state, canonical_json(detail), now),
                    )
                if _quality_observation(connection, case, source_key, revision_id, case_id):
                    result["quality_observations_added"] += 1
                _insert_audit(
                    connection, action="candidate_staged", revision_id=revision_id,
                    case_id=case_id, new_state=state, detail=detail,
                )
            result["candidate_case_count"] = len(result["candidate_case_ids"])
            result["duplicate_count"] = len(result["duplicates"])
            result["pending_conflict_count"] = len(result["conflicts"])
            result["pending_provenance_count"] = len(result["pending_provenance"])
            attempt_id = uuid.uuid4().hex
            result["attempt_id"] = attempt_id
            connection.execute(
                """INSERT INTO agent_memory_submission_attempts
                   (attempt_id,submission_id,raw_feedback_sha256,created_at,result_json)
                   VALUES(?,?,?,?,?)""",
                (attempt_id, submission_id, raw_feedback_sha256, now_utc(), canonical_json(result)),
            )
            if publication is not None:
                staging = Path(publication["staging_path"]).resolve()
                final = Path(publication["final_path"]).resolve()
                srt_path = str(publication["srt_path"])
                if staging.parent != final.parent or not staging.name.startswith(".") or Path(srt_path).is_absolute() or ".." in Path(srt_path).parts:
                    raise ValueError("Unsafe learning publication paths")
                connection.execute(
                    """INSERT INTO agent_memory_publications
                       (attempt_id,state,staging_path,final_path,srt_path,srt_sha256,
                        artifact_hashes_json,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (attempt_id, "PREPARING", str(staging), str(final), srt_path,
                     publication.get("srt_sha256"), "{}", now_utc()),
                )
            if failure_hook:
                failure_hook("before_sqlite_commit")
            connection.commit()
            if failure_hook:
                failure_hook("after_sqlite_commit")
            return result
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


def _publication_row(connection, attempt_id):
    row = connection.execute(
        """SELECT p.*,a.submission_id,a.raw_feedback_sha256
           FROM agent_memory_publications p
           JOIN agent_memory_submission_attempts a ON a.attempt_id=p.attempt_id
           WHERE p.attempt_id=?""",
        (attempt_id,),
    ).fetchone()
    return None if row is None else dict(row)


def _safe_artifact_hashes(value):
    if not isinstance(value, dict) or not value:
        raise ValueError("Publication must register at least one artifact")
    normalized = {}
    for name, checksum in value.items():
        rel = Path(name)
        if rel.is_absolute() or not rel.parts or ".." in rel.parts or not isinstance(checksum, str) or len(checksum) != 64:
            raise ValueError("Invalid learning artifact hash manifest")
        normalized[rel.as_posix()] = checksum
    return normalized


def prepare_publication(memory_path, attempt_id, artifact_hashes):
    """Record complete staging files before exposing their output directory."""
    hashes = _safe_artifact_hashes(artifact_hashes)
    path = ledger_path(memory_path)
    with _exclusive_lock(memory_path):
        connection = _connect(path, write=True)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = _publication_row(connection, attempt_id)
            if not row or row["state"] != "PREPARING":
                raise ValueError("Learning publication is not in PREPARING state")
            if row["srt_path"] and (row["srt_path"] not in hashes or hashes[row["srt_path"]] != row["srt_sha256"]):
                raise ValueError("Registered SRT does not match the validated learning projection")
            connection.execute(
                """UPDATE agent_memory_publications
                   SET state='READY_TO_PUBLISH',artifact_hashes_json=?,updated_at=?
                   WHERE attempt_id=?""",
                (canonical_json(hashes), now_utc(), attempt_id),
            )
            _insert_audit(connection, action="learning_artifacts_prepared",
                           detail={"attempt_id": attempt_id, "artifact_hashes": hashes})
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
    return hashes


def _verify_artifact_set(directory, hashes):
    directory = Path(directory)
    if not directory.is_dir():
        return False
    observed = {
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file() and path.name != "publication_manifest.json"
    }
    if observed != set(hashes):
        return False
    for name, expected in hashes.items():
        path = directory / name
        if not path.is_file() or digest(path.read_bytes()) != expected:
            return False
    return True


def _publication_manifest(row, hashes, state):
    return {
        "schema": "memory-learning-publication-1",
        "state": state,
        "attempt_id": row["attempt_id"],
        "submission_id": row["submission_id"],
        "feedback_sha256": row["raw_feedback_sha256"],
        "srt_path": row["srt_path"],
        "srt_sha256": row["srt_sha256"],
        "artifacts": hashes,
        "staging_path": row["staging_path"],
        "final_path": row["final_path"],
        "memory_effect": "candidate_ledger_only; no active Memory or Gold publication",
    }


def recover_publications(memory_path, *, attempt_id=None):
    """Reconcile candidate package directories against their SQLite journal.

    This only publishes validated candidate artifacts. It never activates a
    Memory revision or edits the JSON compatibility snapshot.
    """
    path = ledger_path(memory_path)
    if not path.exists():
        return []
    results = []
    with _exclusive_lock(memory_path):
        connection = _connect(path, write=True)
        try:
            _apply_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            query = "SELECT attempt_id FROM agent_memory_publications"
            params = ()
            if attempt_id:
                query += " WHERE attempt_id=?"
                params = (attempt_id,)
            query += " ORDER BY updated_at,attempt_id"
            ids = [row["attempt_id"] for row in connection.execute(query, params)]
            for current_id in ids:
                row = _publication_row(connection, current_id)
                state = row["state"]
                hashes = json.loads(row["artifact_hashes_json"] or "{}")
                staging = Path(row["staging_path"])
                final = Path(row["final_path"])
                if state == "PREPARING":
                    next_state = "ARTIFACTS_INCOMPLETE"
                    reason = "candidate ledger committed before artifact manifest was prepared"
                elif state in {"READY_TO_PUBLISH", "PUBLISHED"}:
                    target = final if final.exists() else staging
                    verified = _verify_artifact_set(target, hashes)
                    if verified and target == staging:
                        if final.exists():
                            verified = False
                        else:
                            os.replace(staging, final)
                            parent_fd = os.open(final.parent, os.O_RDONLY)
                            try:
                                os.fsync(parent_fd)
                            finally:
                                os.close(parent_fd)
                            target = final
                    if verified:
                        manifest = _publication_manifest(row, hashes, "PUBLISHED")
                        _atomic_write_text(target / "publication_manifest.json",
                                           json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
                        next_state = "PUBLISHED"
                        reason = "all registered artifact hashes verified"
                    else:
                        next_state = "ARTIFACTS_INCOMPLETE"
                        reason = "staging/final artifacts missing or do not match the prepared hashes"
                else:
                    next_state = state
                    reason = "publication requires manual artifact recovery"
                if next_state != state:
                    connection.execute(
                        "UPDATE agent_memory_publications SET state=?,updated_at=? WHERE attempt_id=?",
                        (next_state, now_utc(), current_id),
                    )
                    _insert_audit(connection, action="learning_publication_reconciled",
                                   prior_state=state, new_state=next_state,
                                   detail={"attempt_id": current_id, "reason": reason})
                results.append({"attempt_id": current_id, "prior_state": state,
                                "state": next_state, "reason": reason,
                                "output_path": str(final) if next_state == "PUBLISHED" else None})
            connection.commit()
            return results
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


def pending_items(memory_path):
    path = ledger_path(memory_path)
    if not path.exists():
        return []
    connection = _connect(path)
    try:
        rows = connection.execute(
            """SELECT r.revision_id,r.state,r.source_key,r.source_identity_json,r.payload_json,
                      r.created_at,q.detail_json
               FROM agent_memory_revisions r
               LEFT JOIN agent_memory_conflict_queue q ON q.revision_id=r.revision_id
                 AND q.state IN ('PENDING_CONFLICT','PENDING_PROVENANCE')
               WHERE r.state IN ('CANDIDATE','PENDING_CONFLICT','PENDING_PROVENANCE')
               ORDER BY r.created_at,r.revision_id"""
        )
        return [{
            "revision_id": row["revision_id"],
            "state": row["state"],
            "source_key": row["source_key"],
            "source_identity": json.loads(row["source_identity_json"]) if row["source_identity_json"] else None,
            "case": json.loads(row["payload_json"]),
            "detail": json.loads(row["detail_json"]) if row["detail_json"] else None,
            "created_at": row["created_at"],
        } for row in rows]
    finally:
        connection.close()


def audit_events(memory_path, *, revision_id=None):
    path = ledger_path(memory_path)
    if not path.exists():
        return []
    connection = _connect(path)
    try:
        if revision_id:
            rows = connection.execute(
                "SELECT * FROM agent_memory_ingestion_audit WHERE revision_id=? ORDER BY created_at,audit_id",
                (revision_id,),
            )
        else:
            rows = connection.execute(
                "SELECT * FROM agent_memory_ingestion_audit ORDER BY created_at,audit_id"
            )
        return [{
            "audit_id": row["audit_id"], "revision_id": row["revision_id"],
            "case_id": row["case_id"], "action": row["action"],
            "prior_state": row["prior_state"], "new_state": row["new_state"],
            "detail": json.loads(row["detail_json"]), "created_at": row["created_at"],
        } for row in rows]
    finally:
        connection.close()


def _activate_revision(connection, item, *, failure_hook=None):
    """Activate one exact revision inside a local publication transaction."""
    revision_id = item.get("revision_id")
    revision = connection.execute(
        "SELECT * FROM agent_memory_revisions WHERE revision_id=?",
        (revision_id,),
    ).fetchone()
    if not revision or revision["state"] not in {"CANDIDATE", "PENDING_CONFLICT", "PENDING_PROVENANCE"}:
        raise ValueError("Revision is not eligible for publication")
    if not revision["source_key"]:
        raise ValueError("Revision still lacks a reliable source identity; map provenance before publication")
    queue_rows = connection.execute(
        """SELECT detail_json FROM agent_memory_conflict_queue
           WHERE revision_id=? AND state IN ('PENDING_CONFLICT','PENDING_PROVENANCE')""",
        (revision_id,),
    )
    expected_provenance_ids = set()
    for row in queue_rows:
        detail = json.loads(row["detail_json"])
        expected_provenance_ids.update(
            entry["case_id"] for entry in detail.get("possible_legacy_matches", []) if entry.get("case_id")
        )
    confirmed = set(item.get("confirm_provenance_case_ids", []))
    if expected_provenance_ids and confirmed != expected_provenance_ids:
        raise PermissionError("Publication request must resolve every possible legacy source mapping")
    active_rows = list(connection.execute(
        """SELECT c.case_id,r.revision_id
           FROM agent_memory_revisions r JOIN agent_memory_cases c ON c.revision_id=r.revision_id
           WHERE r.source_key=? AND c.state='ACTIVE'""",
        (revision["source_key"],),
    ).fetchall())
    if confirmed:
        placeholders = ",".join("?" for _ in confirmed)
        mapped_rows = connection.execute(
            f"""SELECT c.case_id,r.revision_id
                FROM agent_memory_cases c
                JOIN agent_memory_revisions r ON r.revision_id=c.revision_id
                WHERE c.state='ACTIVE' AND c.case_id IN ({placeholders})""",
            tuple(sorted(confirmed)),
        ).fetchall()
        if {row["case_id"] for row in mapped_rows} != confirmed:
            raise PermissionError("Provenance mapping names missing or inactive legacy cases")
        active_rows.extend(row for row in mapped_rows
                           if row["case_id"] not in {active["case_id"] for active in active_rows})
    expected_superseded = {row["case_id"] for row in active_rows}
    superseded = set(item.get("supersede_case_ids", []))
    if superseded != expected_superseded:
        raise PermissionError("Publication request must name the exact active source versions to supersede")
    if failure_hook:
        failure_hook("before_activation")
    for old in active_rows:
        connection.execute("UPDATE agent_memory_cases SET state='SUPERSEDED' WHERE case_id=?", (old["case_id"],))
        still_active = connection.execute(
            "SELECT 1 FROM agent_memory_cases WHERE revision_id=? AND state='ACTIVE' LIMIT 1",
            (old["revision_id"],),
        ).fetchone()
        if not still_active:
            connection.execute(
                "UPDATE agent_memory_revisions SET state='SUPERSEDED',updated_at=? WHERE revision_id=?",
                (now_utc(), old["revision_id"]),
            )
        _insert_audit(
            connection, action="superseded_by_local_publication",
            revision_id=old["revision_id"], case_id=old["case_id"],
            prior_state="ACTIVE", new_state="SUPERSEDED",
            detail={"replacement_revision_id": revision_id},
        )
    connection.execute(
        "UPDATE agent_memory_revisions SET state='ACTIVE',updated_at=? WHERE revision_id=?",
        (now_utc(), revision_id),
    )
    connection.execute("UPDATE agent_memory_cases SET state='ACTIVE' WHERE revision_id=?", (revision_id,))
    _insert_audit(
        connection, action="revision_activated", revision_id=revision_id,
        prior_state=revision["state"], new_state="ACTIVE", detail={},
    )
    for row in connection.execute(
        """SELECT conflict_id FROM agent_memory_conflict_queue
           WHERE revision_id=? AND state IN ('PENDING_CONFLICT','PENDING_PROVENANCE')""",
        (revision_id,),
    ).fetchall():
        connection.execute(
            "UPDATE agent_memory_conflict_queue SET state='RESOLVED',resolved_at=? WHERE conflict_id=?",
            (now_utc(), row["conflict_id"]),
        )
    case_rows = connection.execute(
        "SELECT payload_json,case_id FROM agent_memory_cases WHERE revision_id=?",
        (revision_id,),
    ).fetchall()
    for row in case_rows:
        candidate_payload = json.loads(row["payload_json"])
        if candidate_payload.get("synthetic_offline_test") is True or \
                (candidate_payload.get("source") or {}).get("synthetic_offline_test") is True:
            raise PermissionError("Synthetic offline fixtures can never be published to Memory")
    return case_rows[0]


def apply_local_publication(memory_path, request, *, failure_hook=None):
    """Apply an unsigned exact-scope request after one local user confirmation.

    The caller presents the request summary and collects the confirmation.
    Version, provenance, conflict, integrity, transaction, snapshot and
    projection checks remain; signer identities, keys, signatures and approval
    receipts are not part of this local workflow.
    """
    if not isinstance(request, dict) or request.get("schema") != "memory-ingestion-approval-1":
        raise ValueError("Unsupported local publication request schema")
    target = request.get("memory_path")
    if target and Path(target).resolve() != Path(memory_path).resolve():
        raise ValueError("Local publication request targets a different Memory file")
    action = request.get("action")
    if action not in {"activate_revision", "activate_revisions", "restore_snapshot"}:
        raise ValueError("Unsupported local publication action")
    path = ledger_path(memory_path)
    if not path.exists():
        raise ValueError("No ingestion ledger exists for this Memory file")
    if action == "activate_revision":
        items = [request]
    elif action == "activate_revisions":
        items = request.get("revisions")
        if not isinstance(items, list) or not items or any(
            not isinstance(item, dict) or not item.get("revision_id") for item in items
        ):
            raise ValueError("A publication batch must name its exact revisions")
        if len({item["revision_id"] for item in items}) != len(items):
            raise ValueError("Duplicate revision in publication batch")
    else:
        items = []

    with _exclusive_lock(memory_path):
        connection = _connect(path, write=True)
        try:
            _apply_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            current = _snapshot_row(connection)
            if not current or current["sha256"] != request.get("expected_memory_sha256"):
                raise ValueError("Memory changed after the publication request was prepared; refresh the request")
            _assert_projection_in_sync(memory_path, current)
            if action in {"activate_revision", "activate_revisions"}:
                for item in items:
                    _activate_revision(connection, item, failure_hook=failure_hook)
                memory = json.loads(current["memory_json"])
                memory["cases"] = [json.loads(row["payload_json"]) for row in connection.execute(
                    "SELECT payload_json FROM agent_memory_cases WHERE state='ACTIVE' ORDER BY case_id")]
                if any(c.get("synthetic_offline_test") or (c.get("source") or {}).get("synthetic_offline_test")
                       for c in memory["cases"]):
                    raise PermissionError("Synthetic offline fixtures can never be published to Memory")
                memory_json = json.dumps(memory, ensure_ascii=False, indent=2) + "\n"
                reason = "local_revision_publication" if action == "activate_revision" else "local_batch_publication"
                snapshot_id, snapshot_hash = _insert_snapshot(
                    connection, memory_json, parent_id=current["snapshot_id"], reason=reason)
            else:
                target_snapshot = connection.execute(
                    "SELECT * FROM agent_memory_snapshots WHERE snapshot_id=?",
                    (request.get("target_snapshot_id"),),
                ).fetchone()
                if not target_snapshot:
                    raise ValueError("Unknown rollback snapshot")
                memory_json = target_snapshot["memory_json"]
                snapshot_id, snapshot_hash = target_snapshot["snapshot_id"], target_snapshot["sha256"]
                target_cases = json.loads(memory_json)["cases"]
                if any(c.get("synthetic_offline_test") or (c.get("source") or {}).get("synthetic_offline_test")
                       for c in target_cases):
                    raise PermissionError("Synthetic offline fixtures can never be published to Memory")
                rows = []
                for case_item in target_cases:
                    row = connection.execute(
                        """SELECT c.case_id,c.revision_id,r.source_key FROM agent_memory_cases c
                           JOIN agent_memory_revisions r ON r.revision_id=c.revision_id WHERE c.case_id=?""",
                        (case_item["case_id"],),
                    ).fetchone()
                    if not row:
                        raise ValueError("Rollback snapshot contains an unregistered case")
                    rows.append(row)
                by_source = {}
                for row in rows:
                    if row["source_key"]:
                        by_source.setdefault(row["source_key"], set()).add(row["revision_id"])
                chosen, seen = [], set()
                for row in rows:
                    if row["revision_id"] in seen or (row["source_key"] and len(by_source[row["source_key"]]) > 1):
                        continue
                    seen.add(row["revision_id"])
                    chosen.append(row)
                if not connection.execute("SELECT revision_id FROM agent_memory_revisions LIMIT 1").fetchone():
                    raise ValueError("No registered revision to restore")
                connection.execute("UPDATE agent_memory_cases SET state='SUPERSEDED' WHERE state='ACTIVE'")
                connection.execute(
                    "UPDATE agent_memory_revisions SET state='SUPERSEDED',updated_at=? WHERE state='ACTIVE'",
                    (now_utc(),))
                for row in chosen:
                    connection.execute("UPDATE agent_memory_cases SET state='ACTIVE' WHERE case_id=?", (row["case_id"],))
                    connection.execute(
                        "UPDATE agent_memory_revisions SET state='ACTIVE',updated_at=? WHERE revision_id=?",
                        (now_utc(), row["revision_id"]))
                connection.execute(
                    "UPDATE agent_memory_current_snapshot SET snapshot_id=? WHERE singleton=1", (snapshot_id,))
            active_ids = sorted(row["case_id"] for row in connection.execute(
                "SELECT case_id FROM agent_memory_cases WHERE state='ACTIVE'"))
            revision_ids = [item["revision_id"] for item in items]
            _insert_audit(connection, action=action, detail={
                "prior_snapshot_id": current["snapshot_id"], "snapshot_id": snapshot_id,
                "revision_ids": revision_ids,
                "target_snapshot_id": request.get("target_snapshot_id") if action == "restore_snapshot" else None,
            })
            if failure_hook:
                failure_hook("before_sqlite_commit")
            connection.commit()
            if failure_hook:
                failure_hook("after_sqlite_commit")
            if failure_hook:
                failure_hook("before_json_projection")
            _atomic_write_text(memory_path, memory_json)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
    return {
        "action": action, "snapshot_id": snapshot_id, "memory_sha256": snapshot_hash,
        "active_case_ids": active_ids, "revision_ids": revision_ids,
    }

def snapshot_info(memory_path):
    snapshot = current_snapshot(memory_path)
    return None if not snapshot else {k: snapshot[k] for k in ("snapshot_id", "sha256")}
