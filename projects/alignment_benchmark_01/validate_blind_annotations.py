#!/usr/bin/env python3
"""Minimal validator for filled blind annotations (ALIGN-01.2 human timing pilot).

This is NOT gate code and will not be tuned after this round; it only makes
"标注结果能正常导入" a checkable contract.

Usage:
  python3 -I validate_blind_annotations.py \
      --view FINAL_BLIND_ANNOTATION_VIEW.json --response <filled.json>
Exit 0 = valid & complete; 2 = schema/range errors (printed).
"""
import argparse
import json
import sys


def check_range(v, lo=0.0, hi=10000.0):
    """Accept a number or [lo,hi] pair inside the clip."""
    if isinstance(v, list):
        if len(v) != 2 or not all(isinstance(x, (int, float)) for x in v):
            return False
        a, b = v
        return lo <= a <= b <= hi
    return isinstance(v, (int, float)) and lo <= v <= hi


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--view", required=True)
    ap.add_argument("--response", required=True)
    args = ap.parse_args()
    view = json.load(open(args.view, encoding="utf-8"))
    resp = json.load(open(args.response, encoding="utf-8"))
    errors = []
    codes = {e["codename"] for e in view["events"]}
    got = resp.get("annotations") or []
    seen = set()
    for a in got:
        c = a.get("codename")
        if c not in codes:
            errors.append(f"unknown codename {c}")
            continue
        seen.add(c)
        t = a.get("annotation") or {}
        for k in ("vocal_start_clip_ms", "vocal_end_clip_ms",
                  "display_start_clip_ms", "display_end_clip_ms"):
            if t.get(k) is None:
                errors.append(f"{c}.{k} missing (use null only if certain=false with reason)")
            elif not check_range(t[k]):
                errors.append(f"{c}.{k} out of clip range 0..10000ms: {t[k]}")
        vs, ve = t.get("vocal_start_clip_ms"), t.get("vocal_end_clip_ms")
        if check_range(vs) and check_range(ve):
            hi_s = vs[1] if isinstance(vs, list) else vs
            lo_e = ve[0] if isinstance(ve, list) else ve
            if hi_s > lo_e:
                errors.append(f"{c}: vocal_start > vocal_end")
        if t.get("overlap") not in ("no", "yes", "unsure"):
            errors.append(f"{c}.overlap must be no|yes|unsure")
        if t.get("certain") is False and not (t.get("uncertain_reason") or "").strip():
            errors.append(f"{c}: certain=false requires uncertain_reason")
    missing = codes - seen
    if missing:
        errors.append(f"missing codenames: {sorted(missing)}")
    extra = seen - codes
    if extra:
        errors.append(f"unknown extra codenames: {sorted(extra)}")
    if errors:
        print(f"INVALID ({len(errors)} errors):")
        for e in errors:
            print(" -", e)
        sys.exit(2)
    print(f"VALID: {len(got)} annotations cover all {len(codes)} codenames; ranges and enums OK")
    sys.exit(0)


if __name__ == "__main__":
    main()
