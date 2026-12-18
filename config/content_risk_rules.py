"""Deterministic content-level risk flags layered onto the semantic audit.

Evidence-based generic checks; flags only move events into the human queue and
never edit candidate text or acceptance states:

  R1 script divergence (high): candidate introduces a Latin span that no
     acoustic source supports (model knowledge fill of titles/names);
  R2 absent-third-source cross checks (high/low): with Scribe absent, negation
     and voice-form forms are compared between the FW cue text and the strictly
     anchored FW region of the Qwen chunk. A mismatch located INSIDE the anchor
     is high confidence; a difference explainable by text outside the strict
     anchor (chunk neighbours) stays a recorded low-confidence note and never
     upgrades the queue by itself;
  R3 historical misrecognition pattern (high): fires ONLY on memory cases that
     carry a verifiable substantive human revision (decision.type ==
     'human_revision' plus a material ja text change). Plain accepted cases,
     unchanged text and style-only edits never qualify. Matching uses fine
     sources (FW/Scribe/remedy) only, so coarse Qwen neighbours cannot match;
  R4 unsourced candidate (high): every acoustic source is empty while the
     candidate still proposes real dialogue after placeholder segments
     (［…］/〝…〝) are stripped.

`confidence` is explicit on every flag; callers queue high-confidence flags
only and keep low-confidence ones as visible notes.
"""
import difflib
import re

from asr_anomaly_detector import negative_form_count, norm, similarity

LATIN_RUN = re.compile(r'[A-Za-z][A-Za-z・\u2019\'-]{3,}')
VOICE_FORM = re.compile(r'(?:され|られ|させ)(?:た|て|る|ない)')
# Placeholders are ONLY fullwidth-bracket spans and the exact marker tokens.
# Ordinary quoted dialogue (「…」/『…』) is real content and is never stripped.
PLACEHOLDER_SPAN = re.compile(r'[［〝][^］〞]*[］〞]?|発言要確認|内容待确认|待校订|待校訂')


def _fine_sources(task):
    ev = task.get('evidence', {})
    return [ev.get(k) or '' for k in ('fw', 'scribe', 'remedy')]


def script_divergence(task, decision):
    """R1: Latin material in the candidate absent from every acoustic source."""
    sources = _fine_sources(task) + [task.get('evidence', {}).get('qwen') or '']
    candidate = decision.get('ja', '') if decision else ''
    if not candidate:
        return []
    evidence_has_latin = any(LATIN_RUN.search(t) for t in sources if t)
    candidate_latin = LATIN_RUN.findall(candidate)
    if candidate_latin and not evidence_has_latin:
        return [dict(code='candidate_script_divergence', confidence='high',
                     detail='candidate introduces Latin span(s) %s absent from every acoustic source'
                            % [s[:24] for s in candidate_latin[:3]],
                     check='human_confirm_title_rendering')]
    return []


def _anchor(task):
    """Anchor the FW cue text inside the Qwen chunk; strict region has no margins."""
    ev = task.get('evidence', {})
    fw, qwen = ev.get('fw') or '', ev.get('qwen') or ''
    nfw, nqw = norm(fw), norm(qwen)
    if min(len(nfw), len(nqw)) < 15:
        return None
    sm = difflib.SequenceMatcher(None, nfw, nqw, autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size >= 3]
    if not blocks:
        return None
    lo = min(b.b for b in blocks)
    hi = max(b.b+b.size for b in blocks)
    anchor_ratio = sum(b.size for b in blocks)/max(1, len(nfw))
    if anchor_ratio < 0.55:
        return None
    return nfw, nqw, lo, hi, anchor_ratio


def absent_scribe_cross_checks(task):
    """R2: negation/voice mismatch INSIDE the strict anchor is high confidence;
    anything explainable by chunk text outside the anchor stays low confidence."""
    ev = task.get('evidence', {})
    if ev.get('scribe'):
        return []
    a = _anchor(task)
    if a is None:
        return []
    nfw, nqw, lo, hi, anchor_ratio = a
    # Window end = the Qwen position aligned to the END of the FW text
    # (opcodes tolerate insertions inside the span that a fixed char-length
    # window cannot); the next sentence stays outside the window.
    sm = difflib.SequenceMatcher(None, nfw, nqw, autojunk=False)
    opcode_end = min(len(nqw), lo+len(nfw))
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if i2 == len(nfw):
            opcode_end = j1 if tag == 'delete' else j2
            break
    # Clamp to just past the last anchored block: enough slack for insertions
    # inside the sentence, never enough to swallow the next sentence.
    window_end = max(hi, min(opcode_end, hi+8))
    strict = nqw[lo:window_end]
    sim = similarity(nfw, strict)
    if sim < 0.45:
        return []
    flags = []
    fw_neg, strict_neg = negative_form_count(nfw), negative_form_count(strict)
    if fw_neg != strict_neg:
        # A difference fully explainable by chunk text after the FW-length
        # window is a neighbour artefact: record it, but never auto-upgrade.
        tail_neg = negative_form_count(nqw[window_end:window_end+12])
        confidence = 'low' if abs(fw_neg-strict_neg) <= tail_neg else 'high'
        flags.append(dict(code='negation_form_mismatch_fw_qwen', confidence=confidence,
                          detail='negation-form counts differ (FW %d vs anchor %d, tail-explainable %d; '
                                 'similarity %.2f, anchor %.2f)' % (fw_neg, strict_neg, tail_neg, sim, anchor_ratio),
                          check='human_confirm_negation'))
    elif bool(VOICE_FORM.search(nfw)) != bool(VOICE_FORM.search(strict)):
        flags.append(dict(code='voice_form_mismatch_fw_qwen', confidence='high',
                          detail='passive/causative form differs inside the anchored span '
                                 '(similarity %.2f, anchor %.2f)' % (sim, anchor_ratio),
                          check='human_confirm_voice_action'))
    return flags


def _accepted_ja(case):
    """Accepted Japanese text in EITHER memory shape: the stored case uses
    after.ja, while the MVP retrieve() hit carries it flat as ja."""
    after = case.get('after')
    if isinstance(after, dict) and after.get('ja'):
        return after['ja']
    return case.get('ja') or ''


def _substantive_revision(case):
    """R3 qualification: only verifiable substantive human revisions count."""
    decision = case.get('decision') or {}
    if decision.get('type') != 'human_revision':
        return False
    before = case.get('before') or {}
    texts = [t for t in before.values() if isinstance(t, str)] if isinstance(before, dict) else []
    after_ja = norm(_accepted_ja(case))
    if not after_ja:
        return False
    # A real revision changed the Japanese content, not only punctuation/style.
    return any(similarity(norm(t), after_ja) < 0.85 for t in texts if len(norm(t)) >= 6)


def historical_pattern_match(task, memory_hits):
    """R3: fine-source evidence matches the BEFORE text of a substantively
    revised memory case (coarse Qwen chunks are never matched)."""
    joined = norm(' '.join(t for t in _fine_sources(task) if t))
    if len(joined) < 8:
        return []
    for case in memory_hits or []:
        if not _substantive_revision(case):
            continue
        before = case.get('before') or {}
        for bt in (before.values() if isinstance(before, dict) else []):
            if not isinstance(bt, str):
                continue
            nb = norm(bt)
            if len(nb) >= 6 and (nb in joined or similarity(nb, joined) >= 0.6):
                return [dict(code='historical_revision_pattern', confidence='high',
                             detail='fine-source evidence closely matches the BEFORE text of the '
                                    'substantively human-revised case %s' % case.get('case_id'),
                             check='human_confirm_known_confusion')]
    return []


def unsourced_candidate(task, decision):
    """R4: real dialogue proposed although every acoustic source is empty;
    placeholder SEGMENTS are stripped first, so mixed text still counts."""
    sources = _fine_sources(task) + [task.get('evidence', {}).get('qwen') or '']
    if any(norm(v) for v in sources):
        return []
    candidate = decision.get('ja', '') if decision else ''
    remainder = PLACEHOLDER_SPAN.sub('', candidate)
    if norm(remainder):
        return [dict(code='unsourced_candidate', confidence='high',
                     detail='every acoustic source text is empty but the candidate proposes real '
                            'dialogue outside placeholder segments',
                     check='human_confirm_existence')]
    return []


def content_risk_flags(task, decision, memory_hits):
    """All content-level flags for one event; each flag carries its confidence."""
    flags = []
    flags += script_divergence(task, decision)
    flags += absent_scribe_cross_checks(task)
    flags += historical_pattern_match(task, memory_hits)
    flags += unsourced_candidate(task, decision)
    return flags
