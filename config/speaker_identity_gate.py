"""Fail-closed checks for speaker enrollment and candidate-name assignment.

This module is a standalone policy helper. It is not yet wired into a diarization
or SRT-generation pipeline. Every required claim must be backed by local files,
structured human review, or recorded held-out trial evidence.
"""
from datetime import datetime
import hashlib
import math
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_HEX = set("0123456789abcdef")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _sha(value):
    return isinstance(value, str) and len(value) == 64 and set(value.lower()) <= _HEX


def _timestamp(value):
    if not _text(value):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _number(value, low=None, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    return (low is None or value >= low) and (high is None or value <= high)


def _verified_file(record, root):
    if not isinstance(record, dict) or not _text(record.get("file")) or not _sha(record.get("sha256")):
        return False
    path = (root / record["file"]).resolve()
    try:
        path.relative_to(root.resolve())
        return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"].lower()
    except (OSError, ValueError):
        return False


def _audio_evidence(record, root):
    if not _verified_file(record, root):
        return False
    start, end = record.get("global_start_seconds"), record.get("global_end_seconds")
    return _number(start, 0) and _number(end, 0) and end > start


def _approved_reference(person, root):
    reasons = []
    acceptance = person.get("acceptance")
    reference = person.get("enrollment_reference")
    if not isinstance(acceptance, dict) or acceptance.get("identity_anchor") != "established_from_self_introduction" or not _text(person.get("identity_evidence")):
        reasons.append("identity anchor is missing or not recorded as direct evidence")
    if not isinstance(reference, dict) or not _audio_evidence({
        "file": reference.get("file"), "sha256": reference.get("sha256"),
        "global_start_seconds": reference.get("global_start_seconds"),
        "global_end_seconds": reference.get("global_end_seconds"),
    }, root):
        reasons.append("reference audio source, time range, or SHA-256 is missing or invalid")

    review = acceptance.get("human_quality_review") if isinstance(acceptance, dict) else None
    if not isinstance(review, dict) or review.get("status") != "approved":
        reasons.append("human acoustic review is not approved")
    else:
        evidence = review.get("audio_evidence")
        if not _audio_evidence(evidence, root):
            reasons.append("human review audio evidence is missing or its local file hash does not match")
        elif not isinstance(reference, dict) or any(evidence.get(k) != reference.get(k) for k in (
            "file", "sha256", "global_start_seconds", "global_end_seconds"
        )):
            reasons.append("human review does not cover the archived reference and exact time range")
        if not _text(review.get("reviewer")) or not _timestamp(review.get("reviewed_at")):
            reasons.append("human reviewer or timezone-aware review timestamp is missing")
        if review.get("target_voice_clear") is not True or review.get("embedding_suitable") is not True:
            reasons.append("review does not affirm clear target speech suitable for an embedding")
        if not isinstance(review.get("other_speaker_present"), bool):
            reasons.append("review does not record whether another speaker is audible")
        if review.get("overlap_assessment") not in ("none_detected", "resolved_target_clear"):
            reasons.append("overlap is unresolved or lacks an approved assessment")
        elif review.get("other_speaker_present") is True and review.get("overlap_assessment") == "none_detected":
            reasons.append("review says another speaker is present but records no overlap assessment")
        if review.get("background_assessment") != "acceptable":
            reasons.append("background audio is not approved")
        crop = review.get("safe_crop")
        if not isinstance(crop, dict) or not _number(crop.get("global_start_seconds"), 0) or not _number(crop.get("global_end_seconds"), 0):
            reasons.append("a safe continuous crop is missing")
        elif not isinstance(reference, dict) or crop["global_end_seconds"] <= crop["global_start_seconds"] or crop["global_start_seconds"] < reference["global_start_seconds"] or crop["global_end_seconds"] > reference["global_end_seconds"]:
            reasons.append("safe crop falls outside the reviewed reference")
    if not isinstance(acceptance, dict) or acceptance.get("eligible_for_enrollment") is not True:
        reasons.append("archive has not explicitly admitted this reference")

    embedding = person.get("voice_embedding")
    if not isinstance(embedding, dict) or not _verified_file(embedding, root):
        reasons.append("profile embedding file or SHA-256 is missing or invalid")
    elif not _text(embedding.get("model_id")) or not _text(embedding.get("revision")) or not isinstance(embedding.get("dimensions"), int):
        reasons.append("profile embedding provenance is incomplete")
    if not isinstance(acceptance, dict) or acceptance.get("embedding_verification") != "verified":
        reasons.append("profile embedding verification has not passed")
    return reasons


def evaluate_auto_assignment(person, candidate, project_root=ROOT):
    """Return (allowed, reasons); absent, stale, or unverifiable evidence denies."""
    if not isinstance(person, dict) or not isinstance(candidate, dict):
        return False, ["profile or candidate record is missing"]
    reasons = _approved_reference(person, Path(project_root))
    profile_id = person.get("person_id")

    audio = candidate.get("audio_evidence")
    if not _audio_evidence(audio, Path(project_root)):
        reasons.append("candidate audio provenance is missing or its local hash does not match")
    embedding = candidate.get("embedding_verification")
    if not isinstance(embedding, dict) or embedding.get("status") != "passed":
        reasons.append("candidate embedding verification has not passed")
    else:
        if not _verified_file(embedding, Path(project_root)):
            reasons.append("candidate embedding file or SHA-256 is missing or invalid")
        if not isinstance(audio, dict) or embedding.get("source_audio_sha256") != audio.get("sha256"):
            reasons.append("candidate embedding is not tied to the supplied audio hash")
        profile_embedding = person.get("voice_embedding") or {}
        if any(embedding.get(k) != profile_embedding.get(k) for k in ("model_id", "revision", "dimensions")):
            reasons.append("candidate and profile embedding provenance does not match")

    overlap = candidate.get("overlap_review")
    if not isinstance(overlap, dict) or overlap.get("status") not in ("none_detected", "resolved_target_clear"):
        reasons.append("candidate overlap is unresolved or unreviewed")
    elif (not _text(overlap.get("reviewer")) or not _timestamp(overlap.get("reviewed_at"))
          or not isinstance(audio, dict) or overlap.get("audio_sha256") != audio.get("sha256")):
        reasons.append("overlap approval lacks reviewer, timestamp, or matching audio provenance")

    calibration = candidate.get("threshold_calibration")
    if not isinstance(calibration, dict) or calibration.get("status") != "validated":
        reasons.append("threshold calibration is missing or not validated")
    else:
        trials = calibration.get("held_out_trials")
        profile_embedding = person.get("voice_embedding") or {}
        if (not _text(calibration.get("calibration_id")) or not _text(calibration.get("scope"))
                or not _text(calibration.get("reviewer")) or not _timestamp(calibration.get("reviewed_at"))
                or not isinstance(trials, list)
                or any(calibration.get(k) != profile_embedding.get(k) for k in ("model_id", "revision"))):
            reasons.append("calibration provenance or held-out trial list is incomplete")
        else:
            labels = {"same_person": 0, "different_person": 0}
            for trial in trials:
                evidence = trial.get("audio_evidence") if isinstance(trial, dict) else None
                label = trial.get("label") if isinstance(trial, dict) else None
                pair_is_valid = (isinstance(evidence, list) and len(evidence) == 2
                                 and all(_audio_evidence(item, Path(project_root)) for item in evidence))
                if (label not in labels or trial.get("manual_verdict") != label or not pair_is_valid
                        or not _text(trial.get("reviewer")) or not _timestamp(trial.get("reviewed_at"))
                        or not _number(trial.get("score"), -1, 1)
                        or any(trial.get(k) != profile_embedding.get(k) for k in ("model_id", "revision"))):
                    reasons.append("held-out calibration trial has missing or unverifiable human/audio evidence")
                    break
                labels[label] += 1
            if not labels["same_person"] or not labels["different_person"]:
                reasons.append("calibration needs at least one reviewed same-person and one different-person trial")
        if not _number(calibration.get("accept_threshold"), -1, 1) or not _number(calibration.get("minimum_margin"), 0, 2):
            reasons.append("calibrated acceptance threshold or score margin is missing")

    match = candidate.get("match")
    if not isinstance(match, dict) or match.get("person_id") != profile_id:
        reasons.append("candidate match does not name this verified profile")
    elif not _number(match.get("score"), -1, 1) or not _number(match.get("runner_up_score"), -1, 1):
        reasons.append("candidate or runner-up similarity score is missing or invalid")
    elif isinstance(calibration, dict):
        threshold, margin = calibration.get("accept_threshold"), calibration.get("minimum_margin")
        if _number(threshold, -1, 1) and match["score"] < threshold:
            reasons.append("candidate score is below the validated acceptance threshold")
        if _number(margin, 0, 2) and match["score"] - match["runner_up_score"] < margin:
            reasons.append("candidate score margin is below the validated minimum")

    allowed = not reasons and isinstance(person.get("acceptance"), dict) and person["acceptance"].get("eligible_for_automatic_name_assignment") is True
    if not allowed and not reasons:
        reasons.append("profile has not been explicitly approved for automatic name assignment")
    return allowed, reasons


def can_auto_assign_name(person, candidate, project_root=ROOT):
    """Boolean convenience wrapper. Missing values and invalid evidence always return False."""
    return evaluate_auto_assignment(person, candidate, project_root)[0]
