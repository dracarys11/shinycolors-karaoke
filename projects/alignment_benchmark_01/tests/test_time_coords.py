#!/usr/bin/env python3
"""ALIGN-01 time-coordinate unit tests (task §5).

Run: python3 -I tests/test_time_coords.py  (exit 0 = PASS)
Guards against double origin addition, which this project hit before
(config/production_fast_draft.py lacks receipt-origin binding).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from align_common import to_abs_ms, crop_offset_abs_ms, align_text  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def main():
    ev = {
        "source": "patch11",
        "audio_origin_ms": 277640,
        "crop_start_ms": 280000,
        "crop_end_ms": 284000,
    }
    # 1. crop t=0 maps exactly to crop_start_ms (single addition)
    check("crop t=0 -> crop_start_abs", to_abs_ms(ev, 0.0) == 280000, to_abs_ms(ev, 0.0))
    # 2. double-add detector: known wrong chain (origin + crop_start + t) must differ
    wrong = 277640 + 280000 + 0
    check("double-add is detectably different", to_abs_ms(ev, 0.0) != wrong)
    # 3. mid-crop conversion
    check("t=1.5s -> 281500", to_abs_ms(ev, 1.5) == 281500, to_abs_ms(ev, 1.5))
    # 4. roundtrip: abs - offset = t*1000
    a = to_abs_ms(ev, 2.25)
    check("roundtrip", a - crop_offset_abs_ms(ev) == 2250)
    # 5. float-second aligner output never re-scaled twice
    t = 3.333
    check("second->ms rounding stable", to_abs_ms(ev, t) == int(round(280000 + t * 1000)))
    # 6. align_text losslessness: newline->space join is whitespace-only transform
    ja = "完璧  完璧\nこのなんか、この図もい"
    at = align_text(ja)
    check("align_text no content loss", at.replace(" ", "") == ja.replace(" ", "").replace("\n", ""))
    check("align_text preserves chars", len(at.replace(" ", "")) == len(ja.replace(" ", "").replace("\n", "")))
    # 7. vocals-stem crop uses the SAME abs window (crop_start), origin only for source wavs
    ev_b = dict(ev, source="blind01")
    check("vocals crop_offset == crop_start", crop_offset_abs_ms(ev_b, "vocals") == crop_offset_abs_ms(ev_b, "mix"))
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
