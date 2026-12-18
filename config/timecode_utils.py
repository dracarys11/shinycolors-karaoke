"""Shared timecode utilities (Codebase Consolidation round 01).

Authoritative entry for integer-millisecond -> SRT timestamp formatting.
Consolidates the previously identical private copies in
build_fused_speaker_preview.py, build_patch11_human_single_srt.py and
build_single_chinese_speaker_candidate.py.

Scope: pure formatting only.
- No source-clip/WAV offset arithmetic lives here; callers keep their own
  offset logic (e.g. real05_gold_readiness.py subtracts a source origin
  before formatting).
- No input validation beyond what the original inline f-strings did: inputs
  are integers and formatting follows Python floor-division semantics
  exactly as the originals (negative inputs were never passed by any caller
  and stay unsupported; the golden tests below only pin non-negative
  behaviour plus the >99h carry, which the originals also produced).
- Rounding/truncation: integer ms in, exact integer formatting out; callers
  converting from float seconds do their own round() first (e.g.
  export_day1_q1_candidate_event_srt.py) and are intentionally NOT merged.
"""

MS_PER_HOUR = 3_600_000
MS_PER_MINUTE = 60_000
MS_PER_SECOND = 1_000


def ms_to_srt_time(t: int) -> str:
    """Format integer milliseconds as an SRT timestamp ``HH:MM:SS,mmm``.

    Byte-identical to the pre-consolidation inline expression
    ``f'{t//3600000:02}:{t//60000%60:02}:{t//1000%60:02},{t%1000:03}'``.
    The hours field grows beyond two digits past 99 hours (``:02`` is a
    minimum width), matching the originals.
    """
    return f"{t // MS_PER_HOUR:02}:{t // MS_PER_MINUTE % 60:02}:{t // MS_PER_SECOND % 60:02},{t % MS_PER_SECOND:03}"
