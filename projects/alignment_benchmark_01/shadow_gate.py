#!/usr/bin/env python3
"""ALIGN-01.2: unified Shadow Gate (merges package-1 precheck + package-2 lessons).

Design rules (from user reconciliation §E/§F and task §1/§2):
  - Full window-edge fallback (output == crop edges OR == coarse window edges)
    is a REFUSAL: status WINDOW_EDGE_FALLBACK, suggestion=None (never applicable).
  - Every token is validated: missing/non-finite start/end, start>end,
    out-of-crop, order inversion, overlap (graded: minor soft, major hard).
    All malformed inputs return controlled verdicts; no exceptions.
  - Text-side rejection unchanged from precheck.text_precheck.
  - Verdicts are experiment quality labels, never acceptance marks.
"""
import math

from precheck import text_precheck  # noqa: F401  (re-exported for single import)

FALLBACK_EPS_S = 1e-3       # equality tolerance for window-edge detection
CROP_EDGE_TOL_S = 0.02      # out-of-crop tolerance
OVERLAP_MINOR_S = 0.10      # consecutive overlap <= this is tolerated (flag only)
OVERLAP_MAJOR_S = 0.30      # consecutive overlap > this is a hard anomaly
ZERO_DUR_EPS_S = 1e-9


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def token_sequence_check(words, crop_dur_ms):
    """Validate every token. Returns (hard_flags, soft_flags) — lists of strings."""
    hard, soft = [], []
    if not words:
        return ["NO_ALIGNED_WORDS"], soft
    for i, w in enumerate(words):
        tag = f"token[{i}]"
        s, e = w.get("start_s"), w.get("end_s")
        if s is None or e is None:
            hard.append(f"TOKEN_MISSING_TIME {tag}")
            continue
        if not _finite(s) or not _finite(e):
            hard.append(f"TOKEN_NON_FINITE {tag}")
            continue
        if e < s - ZERO_DUR_EPS_S:
            hard.append(f"TOKEN_END_BEFORE_START {tag}")
        elif e - s <= ZERO_DUR_EPS_S:
            soft.append(f"ZERO_DURATION {tag}")
        if s < -CROP_EDGE_TOL_S or e * 1000 > crop_dur_ms + CROP_EDGE_TOL_S * 1000:
            hard.append(f"TOKEN_OUT_OF_CROP {tag} [{s},{e}]s crop={crop_dur_ms / 1000:.2f}s")
    # order inversion: a token starts before the previous token starts
    valid = [(w.get("start_s"), w.get("end_s")) for w in words]
    valid = [(s, e) for s, e in valid if _finite(s) and _finite(e)]
    for a, b in zip(valid, valid[1:]):
        if b[0] < a[0] - ZERO_DUR_EPS_S:
            hard.append(f"TOKEN_ORDER_INVERSION {a}->{b}")
        ov = a[1] - b[0]
        if ov > OVERLAP_MAJOR_S:
            hard.append(f"TOKEN_OVERLAP_MAJOR {ov:.2f}s at {a}->{b}")
        elif ov > OVERLAP_MINOR_S:
            soft.append(f"TOKEN_OVERLAP_MINOR {ov:.2f}s at {a}->{b}")
    # interpolation signature: >=3 consecutive identical non-zero spans
    spans = [(round(s, 3), round(e, 3)) for s, e in valid if e - s > ZERO_DUR_EPS_S]
    run = 1
    for a, b in zip(spans, spans[1:]):
        run = run + 1 if a == b else 1
        if run >= 3:
            soft.append("POSSIBLE_INTERPOLATED_FALLBACK")
            break
    return hard, soft


def full_fallback_check(words, crop_start_s, crop_end_s, coarse_start_s, coarse_end_s):
    """True when the aligned span equals the whole crop OR the whole coarse window."""
    if not words:
        return False
    valid = [(w.get("start_s"), w.get("end_s")) for w in words]
    valid = [(s, e) for s, e in valid if _finite(s) and _finite(e)]
    if not valid:
        return False
    s0, e0 = valid[0][0], valid[-1][1]
    full_crop = abs(s0 - crop_start_s) < FALLBACK_EPS_S and abs(e0 - crop_end_s) < FALLBACK_EPS_S
    full_coarse = abs(s0 - coarse_start_s) < FALLBACK_EPS_S and abs(e0 - coarse_end_s) < FALLBACK_EPS_S
    return bool(full_crop or full_coarse)


def evaluate(words, crop_dur_ms, coarse_start_ms, coarse_end_ms, crop_start_ms,
             crop_end_ms, vad_intervals=None, source_audio_end_ms=None):
    """Unified gate. Returns (status, flags, suggestion|None).

    suggestion is None for every non-ACCEPT/REVIEW status and for ALL fallbacks.
    """
    from precheck import acoustic_precheck  # local import to avoid cycle

    flags = []
    # full fallback first: it overrides everything acoustic
    is_fb = full_fallback_check(
        words,
        crop_start_s=0.0,
        crop_end_s=crop_dur_ms / 1000,
        coarse_start_s=(coarse_start_ms - crop_start_ms) / 1000,
        coarse_end_s=(coarse_end_ms - crop_start_ms) / 1000,
    )
    hard, soft = token_sequence_check(words, crop_dur_ms)
    flags.extend(hard + soft)
    if is_fb:
        return "WINDOW_EDGE_FALLBACK", flags, None
    if hard:
        return "UNALIGNABLE", flags, None
    status, aflags, sug = acoustic_precheck(
        words, crop_dur_ms, coarse_start_ms, coarse_end_ms,
        crop_start_ms, crop_end_ms, vad_intervals=vad_intervals,
        source_audio_end_ms=source_audio_end_ms)
    flags.extend(aflags)
    if status == "UNALIGNABLE":
        return "UNALIGNABLE", flags, None
    if status == "ALIGNMENT_NEEDS_REVIEW":
        return "ALIGNMENT_NEEDS_REVIEW", flags, sug
    return "ACCEPT_CANDIDATE", flags, sug
