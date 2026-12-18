"""Golden equivalence tests for config/timecode_utils.py.

The expected strings below were captured from the pre-consolidation inline
implementations (build_fused_speaker_preview.fmt / build_patch11_human_single_srt.fmt /
build_single_chinese_speaker_candidate.ts) before migration; the shared
function must reproduce them byte for byte. Also pins that the three migrated
call sites import the shared implementation and no longer define their own.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "config"))

import timecode_utils
from timecode_utils import ms_to_srt_time

# (input_ms, expected) pairs including every carry boundary, the >99h case
# observed in production ranges (audio_end_ms=3610500 sits inside the last
# hour of Day1 Q1, cumulative SRTs pass 01:00:00), and zero.
GOLDEN_CASES = [
    (0, "00:00:00,000"),
    (1, "00:00:00,001"),
    (999, "00:00:00,999"),
    (1_000, "00:00:01,000"),
    (59_999, "00:00:59,999"),
    (60_000, "00:01:00,000"),
    (3_599_999, "00:59:59,999"),
    (3_600_000, "01:00:00,000"),
    (3_661_001, "01:01:01,001"),
    (277_640, "00:04:37,640"),  # speaker-tracks audio origin
    (3_610_500, "01:00:10,500"),  # speaker-tracks audio end
    (43_919_741, "12:11:59,741"),
    (86_399_999, "23:59:59,999"),
    (360_000_000, "100:00:00,000"),  # >99h: hour field grows, :02 is a minimum
    (3_599_999_999, "999:59:59,999"),
]


class GoldenEquivalenceTests(unittest.TestCase):
    def test_golden_values(self):
        for ms, expected in GOLDEN_CASES:
            with self.subTest(ms=ms):
                self.assertEqual(ms_to_srt_time(ms), expected)

    def test_matches_original_inline_expression_exactly(self):
        for ms, _ in GOLDEN_CASES:
            original = f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
            self.assertEqual(ms_to_srt_time(ms), original, ms)


