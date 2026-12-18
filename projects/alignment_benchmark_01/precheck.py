#!/usr/bin/env python3
"""ALIGN-01.1 §2: dual precheck (text + acoustic) for WhisperX shadow suggestions.

Fail-closed with TWO verdict tiers (per task: 区分硬性无效与待复听异常):
  UNALIGNABLE            - hard invalid: refuse to produce a suggestion
  ALIGNMENT_NEEDS_REVIEW - suspicious: keep original axis, attach proposal for human
  ACCEPT_CANDIDATE       - clean output (still candidate, never auto-accepted)

Verdicts are experiment quality labels (ALIGN-01 §8), never human acceptance.
"""
import re
import unicodedata

# --- text-side rules -------------------------------------------------------
# Placeholder markers reused from production contracts:
#   config/freeze_m2_v2.py:48-49  and  config/content_risk_rules.py R4 semantics
PLACEHOLDER_MARKERS = (
    "［発言内容・対応範囲を要確認］",
    "［发言内容及对应范围待确认］",
    "発言要確認",
    "内容待确认",
    "待校订",
    "待校訂",
)
# Full-width bracket / quote placeholder segments (whole segments count)
PLACEHOLDER_SEGMENT_RE = re.compile(r"［[^］]*］|〝[^〞]*〞")
# Human operation-note keywords that must never be force-aligned (e.g. Real05
# #046-block-11 "和047重叠 直接忽略" — a real negative case from this repo)
HUMAN_NOTE_KEYWORDS = (
    "直接忽略", "待核", "备注", "重叠直接", "忽略", "另存", "跳过", "占位",
    "直接跳过", "并入", "预填", "无可信句轴",
)
KANA_RE = re.compile(r"[぀-ヿ]")  # hiragana + katakana blocks


def text_precheck(ja: str):
    """Return (verdict, reasons). verdict: TEXT_REJECTED | TEXT_REVIEW | OK.

    Hard reject only when the text is (after removing placeholder segments)
    empty, or a kana-less operation note. Mixed dialogue+placeholder degrades
    to TEXT_REVIEW (R4 semantics: placeholder SEGMENTS stripped, dialogue counts).
    """
    reasons = []
    text = (ja or "").strip()
    if not text:
        return "TEXT_REJECTED", ["EMPTY_TEXT"]
    has_marker = any(m in text for m in PLACEHOLDER_MARKERS)
    has_segment = bool(PLACEHOLDER_SEGMENT_RE.search(text))
    has_note = any(k in text for k in HUMAN_NOTE_KEYWORDS)
    if has_marker:
        reasons.append("PLACEHOLDER_MARKER")
    if has_segment:
        reasons.append("PLACEHOLDER_SEGMENT")
    if has_note:
        reasons.append("HUMAN_NOTE_KEYWORD")
    leftover = text
    for m in PLACEHOLDER_MARKERS:
        leftover = leftover.replace(m, "")
    leftover = PLACEHOLDER_SEGMENT_RE.sub("", leftover).strip()
    if reasons:
        pure_placeholder = leftover == ""
        kanaless_note = has_note and not KANA_RE.search(text) and not has_marker and not has_segment
        if pure_placeholder or kanaless_note:
            return "TEXT_REJECTED", reasons
        return "TEXT_REVIEW", reasons
    return "OK", []


# --- acoustic-side rules ----------------------------------------------------
CROP_START_SNAP_MS = 150   # first word anchored at crop t=0 (padding match)
CROP_END_SNAP_MS = 150     # last word anchored at crop end
MAX_CHARS_PER_SEC = 20.0   # long text compressed into too-short interval
FAR_FROM_BASELINE_MS = 1500


def acoustic_precheck(words, crop_dur_ms, baseline_start_ms, baseline_end_ms,
                      crop_start_ms, crop_end_ms, vad_intervals=None,
                      source_audio_end_ms=None):
    """words: [{'text','start_s','end_s'}] crop-local. Returns (verdict, flags, suggestion or None).

    suggestion = {'start_ms','end_ms'} absolute, or None when UNALIGNABLE.
    """
    flags = []
    hard = []

    # coverage: crop must lie inside the actual audio
    if source_audio_end_ms is not None and crop_end_ms > source_audio_end_ms:
        hard.append("CROP_BEYOND_AUDIO")

    if not words:
        hard.append("NO_ALIGNED_WORDS")
    else:
        starts = [w["start_s"] for w in words]
        if any(b < a - 1e-6 for a, b in zip(starts, starts[1:])):
            hard.append("NON_MONOTONIC")
        zero = sum(1 for w in words if w["end_s"] - w["start_s"] <= 1e-9)
        if zero == len(words):
            hard.append("ALL_ZERO_DURATION")
        elif zero:
            flags.append(f"ZERO_DURATION_WORDS x{zero}")

        valid = [w for w in words if w["end_s"] - w["start_s"] > 1e-9] or words
        first, last = valid[0], valid[-1]
        s_ms = crop_start_ms + int(round(first["start_s"] * 1000))
        e_ms = crop_start_ms + int(round(last["end_s"] * 1000))

        # crop-window snapping (padding pseudo-match signatures)
        if s_ms - crop_start_ms <= CROP_START_SNAP_MS:
            flags.append("FIRST_WORD_SNAPS_CROP_START")
        if crop_end_ms - e_ms <= CROP_END_SNAP_MS:
            flags.append("LAST_WORD_SNAPS_CROP_END")

        # compression: text must fit plausibly in the aligned span
        n_chars = len(unicodedata.normalize("NFKC", "".join(w["text"] for w in valid)).replace(" ", ""))
        span_s = max(0.05, (last["end_s"] - first["start_s"]))
        if n_chars / span_s > MAX_CHARS_PER_SEC:
            hard.append(f"TEXT_COMPRESSED n={n_chars} span={span_s:.2f}s")

        # VAD contradiction: aligned window mostly silent while baseline was not
        if vad_intervals:
            def cov(a, b):
                return sum(min(b, g["end_ms"]) - max(a, g["start_ms"])
                           for g in vad_intervals if min(b, g["end_ms"]) > max(a, g["start_ms"])) / max(1, b - a)
            c_align, c_base = cov(s_ms, e_ms), cov(baseline_start_ms, baseline_end_ms)
            if c_align < 0.15 and c_base >= 0.5:
                flags.append(f"VAD_CONTRADICTION align_cov={c_align:.2f} base_cov={c_base:.2f}")

        # far-from-baseline drift (soft, needs ears)
        if abs(s_ms - baseline_start_ms) > FAR_FROM_BASELINE_MS or abs(e_ms - baseline_end_ms) > FAR_FROM_BASELINE_MS:
            flags.append("FAR_FROM_BASELINE")

        suggestion = {"start_ms": s_ms, "end_ms": e_ms}
        if hard:
            return "UNALIGNABLE", hard + flags, None
        if flags:
            return "ALIGNMENT_NEEDS_REVIEW", flags, suggestion
        return "ACCEPT_CANDIDATE", [], suggestion

    return "UNALIGNABLE", hard + flags, None
