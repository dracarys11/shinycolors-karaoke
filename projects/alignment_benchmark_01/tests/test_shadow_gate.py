#!/usr/bin/env python3
"""ALIGN-01.2 unified gate regression tests (run: python3 -I tests/test_shadow_gate.py).

Includes:
  R2: adversarial token sequences (user §F) — controlled verdicts, no TypeError.
  R3: legitimate overlaps not rejected wholesale (graded).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shadow_gate import evaluate, token_sequence_check  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def main():
    print("R2: adversarial token sequences (controlled verdicts, no exception)")
    base = {"coarse_start_ms": 102000, "coarse_end_ms": 103500,
            "crop_start_ms": 100000, "crop_end_ms": 106000}
    # mid token beyond crop
    words = [{"text": "あ", "start_s": 2.0, "end_s": 2.4},
             {"text": "い", "start_s": 3.0, "end_s": 7.2},
             {"text": "う", "start_s": 4.0, "end_s": 4.4}]
    st, fl, _ = evaluate(words, 6000, **base)
    check("mid-token beyond crop -> UNALIGNABLE", st == "UNALIGNABLE" and any("OUT_OF_CROP" in f for f in fl), str(fl))
    # mid token time conflict with next (major overlap)
    words = [{"text": "あ", "start_s": 2.0, "end_s": 3.5},
             {"text": "い", "start_s": 2.2, "end_s": 2.8},
             {"text": "う", "start_s": 3.6, "end_s": 4.0}]
    st, fl, _ = evaluate(words, 6000, **base)
    check("major overlap -> UNALIGNABLE", st == "UNALIGNABLE" and any("OVERLAP_MAJOR" in f for f in fl), str(fl))
    # mid token None start / None end must NOT raise
    for bad in ({"text": "x", "start_s": None, "end_s": 2.5}, {"text": "x", "start_s": 2.0, "end_s": None}):
        words = [{"text": "あ", "start_s": 2.0, "end_s": 2.4}, bad]
        try:
            st, fl, _ = evaluate(words, 6000, **base)
            check(f"missing time -> UNALIGNABLE (no TypeError)", st == "UNALIGNABLE" and any("MISSING_TIME" in f for f in fl), str(fl))
        except Exception as ex:
            check(f"missing time -> no exception", False, repr(ex))
    # non-finite
    words = [{"text": "あ", "start_s": float("nan"), "end_s": 2.4}]
    st, fl, _ = evaluate(words, 6000, **base)
    check("NaN -> UNALIGNABLE", st == "UNALIGNABLE", str(fl))
    # end before start
    words = [{"text": "あ", "start_s": 2.6, "end_s": 2.1}]
    st, fl, _ = evaluate(words, 6000, **base)
    check("end<start -> UNALIGNABLE", st == "UNALIGNABLE" and any("END_BEFORE_START" in f for f in fl), str(fl))

    print("R3: legitimate overlap is graded, not wholesale rejected")
    words = [{"text": "あ", "start_s": 2.0, "end_s": 2.35},
             {"text": "い", "start_s": 2.30, "end_s": 2.8}]
    st, fl, sug = evaluate(words, 6000, **base)
    check("50ms overlap (quantization noise) -> no flag, candidate", st == "ACCEPT_CANDIDATE" and not any("OVERLAP" in f for f in fl), str(fl))
    words = [{"text": "あ", "start_s": 2.0, "end_s": 2.45},
             {"text": "い", "start_s": 2.30, "end_s": 2.8}]
    st, fl, sug = evaluate(words, 6000, **base)
    check("150ms overlap -> soft flag, still candidate/review", st in ("ACCEPT_CANDIDATE", "ALIGNMENT_NEEDS_REVIEW") and any("OVERLAP_MINOR" in f for f in fl), str(fl))
    # zero-duration words tolerated as soft when boundaries computable
    words = [{"text": "あ", "start_s": 2.0, "end_s": 2.4},
             {"text": "い", "start_s": 2.5, "end_s": 2.5},
             {"text": "う", "start_s": 2.5, "end_s": 2.9}]
    st, fl, _ = evaluate(words, 6000, **base)
    check("single zero-dur word -> not hard reject", st != "UNALIGNABLE" and any("ZERO_DURATION" in f for f in fl), str(fl))

    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


def s_crop_ms(e, s):
    return s.get("crop_dur_ms") or (e["crop_end_ms"] - e["crop_start_ms"])


if __name__ == "__main__":
    main()
