"""Issue-based, conservative post-Editorial review triage for saved Real05 evidence.

This module routes existing evidence into text issues and acoustic tasks. It does
not alter production ASR/editorial results or certify subtitle correctness.
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
from pathlib import Path

from qa_agent_supervisor import canonical_hash, mandatory_review_required
import re
import unicodedata
from collections import defaultdict
from qa_review_sampling import (POLICY_VERSION as SAMPLING_POLICY_VERSION,
                                sample_target as sampling_target,
                                select_sample as select_deterministic_sample,
                                stable_seed as stable_sampling_seed,
                                upstream_sampling_state)

TRIAGE_VERSION = "post-editorial-review-triage-v3.2-risk-lifecycle"
SAMPLE_SIZE = 10  # compatibility alias; policy target scales to 10% above 100 eligible events
OPEN_ISSUE_STATUSES = frozenset({"OPEN", "OPEN_MANUAL_REFERENCE", "OPEN_MANUAL_REVIEW"})
CLOSED_ISSUE_STATUSES = frozenset({"RESOLVED_BY_MACHINE", "CLOSED_BY_REVIEWER", "CLOSED"})
TASK_GAP_MS = 1500
TASK_MAX_SPAN_MS = 45000
DEFAULT_CONTEXT_MS = 800
OPTIONAL_CONTEXT_MS = 5000

SOURCE_META = {
    "fw": ("faster_whisper", "faster_whisper", "cue_timed_candidate"),
    "faster_whisper": ("faster_whisper", "faster_whisper", "cue_timed_candidate"),
    "qwen": ("qwen", "qwen", "coarse_untimed"),
    "scribe": ("agy_scribe", "agy_google", "untimed_batch"),
    "agy_scribe": ("agy_scribe", "agy_google", "untimed_batch"),
    "agy_audio": ("agy_audio", "agy_google", "untimed_window"),
    "agy_audio_low": ("agy_audio_low", "agy_google", "untimed_window"),
    "agy_audio_medium": ("agy_audio_medium", "agy_google", "untimed_window"),
}

# These are issue groupings from Real05 editorial questions, not verified terms.
# Canonical values stay blank until a reviewer records an authoritative reference.
SHARED_TERM_ISSUES = (
    dict(issue_id="term-gagarhythm", label="「ガガリズム」写法",
         variants=("ガガリズム",), propagatable_variants=("ガガリズム",),
         evidence_ref="editorial_result.json#/machine_updates"),
    dict(issue_id="term-sonic-heart-signal", label="「ソニックハート&シグナル」组合名写法",
         variants=("ソニックハート&シグナル", "ソニックハートアンドシグナル"),
         propagatable_variants=("ソニックハート&シグナル", "ソニックハートアンドシグナル"),
         evidence_ref="editorial_result.json#/machine_updates"),
    dict(issue_id="term-ko-arena", label="「KOアリーナ」场馆写法",
         variants=("KOアリーナ", "慶応アリーナ", "KO Arena"),
         propagatable_variants=("KOアリーナ", "慶応アリーナ", "KO Arena"),
         evidence_ref="editorial_result.json#/machine_updates"),
    dict(issue_id="term-shio-nickname", label="「しおちゃん」称呼写法",
         variants=("しおちゃん", "塩ちゃん", "希水ちゃん", "しゅうちゃん"),
         propagatable_variants=("しおちゃん", "塩ちゃん"),
         evidence_ref="editorial_result.json#/machine_updates"),
    dict(issue_id="term-mitsumine-role-p", label="「三峰／担当P」写法",
         variants=("三峰", "三ツ峰", "三つ峰", "担当P", "担当プロデューサー"),
         propagatable_variants=("三峰", "三ツ峰", "三つ峰", "担当P", "担当プロデューサー"),
         evidence_ref="editorial_result.json#/machine_updates"),
    dict(issue_id="term-sos-title", label="「SOS」标题写法",
         variants=("SOS", "ＳＯＳ"), propagatable_variants=("SOS", "ＳＯＳ"),
         evidence_ref="editorial_result.json#/machine_updates"),
    dict(issue_id="term-plastic-umbrella-title", label="「プラスチックアンブレラ」标题写法",
         variants=("プラスチックアンブレラ", "プラスチック・アンブレラ"),
         propagatable_variants=("プラスチックアンブレラ", "プラスチック・アンブレラ"),
         evidence_ref="editorial_result.json#/machine_updates"),
)

PLACEHOLDER_RE = re.compile(
    r"(?:待确认|待校订|内容待确认|发言要确认|发言の有無を要確認|发言内容・对应范围待确认|"
    r"発言内容・対応範囲を要確認|\[.*?\]|［.*?］)", re.I,
)
PUNCT_RE = re.compile(r"[\s、。，．！？!?「」『』（）()・…—ー:：,.;\[\]［］]+")
TERM_QUESTION_RE = re.compile(r"正式写法|正式名称|统一写法|正式标题|场馆名称|组合名|角色名|称呼|表記|正式表記|タイトル表記")
AUDIO_QUESTION_RE = re.compile(r"复听|听音|听清|声学|语尾|尾音|重叠|接缝|漏句|边界|发言|句首|是否完整|否定|实质|候选|差异|是.{0,18}还是|语义|句意|対応範囲|発話|語尾|重複|継ぎ目|(?:昵称|称呼).{0,25}[／/]|[「『][^」』]+[」』]\s*[／/]\s*[「『][^」』]+[」』]")


def _norm(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).lower()
    value = value.replace("&", "アンド")
    return PUNCT_RE.sub("", value)


def _is_placeholder(value: str) -> bool:
    return not str(value or "").strip() or bool(PLACEHOLDER_RE.search(str(value or "")))


def _source_meta(raw_name: str, context: dict) -> tuple[str, str, str]:
    raw = str(raw_name or "").split(":", 1)[0].strip().lower()
    meta = SOURCE_META.get(raw)
    if meta:
        return meta
    precision = (context.get("source_precision") or {}).get(raw, "unknown")
    return raw or "unknown", raw or "unknown", str(precision)


def _question_map(editorial_result: dict) -> dict[str, list[str]]:
    result: dict[str, list[str]] = defaultdict(list)
    for question in editorial_result.get("remaining_human_questions") or []:
        if not isinstance(question, dict) or not question.get("id"):
            continue
        text = str(question.get("question") or question.get("human_question") or question.get("reason") or "").strip()
        if text:
            result[str(question["id"])].append(text)
    return result


def _update_map(editorial_result: dict) -> dict[str, dict]:
    return {str(u["id"]): u for u in editorial_result.get("machine_updates") or []
            if isinstance(u, dict) and u.get("id")}


def _shared_issue_templates(events: list[dict], questions: dict[str, list[str]] | None = None) -> tuple[list[dict], dict[str, list[str]]]:
    existing = {str(e["id"]): e for e in events}
    issues, by_event = [], defaultdict(list)
    for template in SHARED_TERM_ISSUES:
        needles = [_norm(value) for value in template["variants"] if value]
        questions = questions or {}
        ids = [event_id for event_id, event in existing.items()
               if not event.get("review_only") and (
                   any(needle in _norm(event.get("ja", "")) for needle in needles)
                   or any(n in _norm(question) for question in questions.get(event_id, []) for n in needles))]
        if not ids:
            continue
        issue = dict(
            issue_id=template["issue_id"], category="SHARED_TERM", label=template["label"],
            event_ids=sorted(ids, key=lambda x: (existing[x].get("start_ms", 0), x)),
            candidate_variants=list(template["variants"]),
            propagatable_variants=list(template["propagatable_variants"]),
            evidence_refs=[f"{template['evidence_ref']}[id={event_id}]" for event_id in ids], status="OPEN_MANUAL_REFERENCE",
            requires_audio=False, canonical_term=None, reference=None,
            note="需要审核者核对官方资料后填写；当前没有预先确认的规范写法。",
        )
        issues.append(issue)
        for event_id in ids:
            by_event[event_id].append(issue["issue_id"])
    return issues, by_event


# Narrow, auditable same-reading corrections; not a semantic synonym dictionary.
ORTHOGRAPHIC_CORRECTIONS = (("ガガ強い", "我が強い"), ("キャスト人", "キャスト陣"))


def classify_text_difference(candidate: str, source: str) -> dict:
    left, right = _norm(candidate), _norm(source)
    if left == right:
        return dict(kind="FORMATTING", changes=[])
    changes = [(old, new) for old, new in ORTHOGRAPHIC_CORRECTIONS
               if old in source and new in candidate]
    normalized = source
    for old, new in changes:
        normalized = normalized.replace(old, new)
    if changes and _norm(normalized) == left:
        return dict(kind="SAME_READING_ORTHOGRAPHY", changes=changes)
    # Only the count of a long identical kana run may differ. Other words stay exact.
    collapse = lambda text: re.sub(r"([ぁ-んァ-ヶ])\1{2,}", lambda m: m.group(1) * 3, text)
    if collapse(left) == collapse(right):
        return dict(kind="REPEATED_KANA_COUNT", changes=[])
    return dict(kind="SUBSTANTIVE_OR_UNRESOLVED", changes=[])


def _saved_difference_closure(event: dict, comparison: dict) -> dict | None:
    local = [r for r in comparison["refs"] if r["precision"] == "cue_timed_candidate"
             and r["relationship"] == "direct_local_difference"]
    if not local:
        return None
    classified = [classify_text_difference(event.get("ja", ""), r["quote"]) for r in local]
    if any(c["kind"] == "SUBSTANTIVE_OR_UNRESOLVED" for c in classified):
        return None
    if any(c["kind"] == "SAME_READING_ORTHOGRAPHY" for c in classified):
        verified = (event.get("triage_context") or {}).get("verified_saved_text_sources", [])
        for c in classified:
            for old, new in c["changes"]:
                if not any(new in r.get("quote", "") and r.get("raw_verified") for r in verified):
                    return None
                families = {r["family"] for r in comparison["refs"]
                            if old in r["quote"] or new in r["quote"]}
                if len(families) < 2:
                    return None
    return dict(difference_types=sorted({c["kind"] for c in classified}),
                support=local + list((event.get("triage_context") or {}).get("verified_saved_text_sources", [])),
                remaining_uncertainty="不证明精确句界、重复音次数或人工听验；其他问题仍独立保留。")


def load_saved_lifecycle_evidence(base: dict, inputs: dict) -> None:
    """Validate saved artifact hashes and retain only overlapping coarse windows.

    No global transcript search can establish local speech. These records support
    Editorial's text decision only, never sentence timing or AudioVerified.
    """
    root = Path(__file__).resolve().parents[1]
    specs = [(path, digest, "qwen") for path, digest in inputs.get("source_files_sha256", {}).items()
             if path.endswith("/qwen/raw.json")]
    if inputs.get("agy_scribe_transcript"):
        specs.append((inputs["agy_scribe_transcript"], inputs.get("agy_scribe_transcript_sha256"), "agy_google"))
    for event in base.get("events", []):
        event.setdefault("triage_context", {})["lifecycle_saved_evidence"] = []
    for filename, expected, family in specs:
        path = Path(filename)
        if not path.is_absolute():
            path = root / path
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if not expected or digest != expected:
            raise ValueError(f"Saved lifecycle evidence hash mismatch: {path}")
        raw = json.loads(data)
        windows = raw.get("chunks", []) if family == "qwen" else raw.get("parts", [])
        for index, window in enumerate(windows):
            if window.get("truncated") or window.get("start") is None or window.get("end") is None:
                continue
            start = int(inputs["audio_origin_ms"]) + round(float(window["start"]) * 1000)
            end = int(inputs["audio_origin_ms"]) + round(float(window["end"]) * 1000)
            quotes = [(f"chunks/{index}/text", window.get("text", ""))] if family == "qwen" else [
                (f"parts/{index}/utterances/{n}/ja", item.get("ja", ""))
                for n, item in enumerate(window.get("utterances", []))]
            for event in base.get("events", []):
                if not (start <= event["start_ms"] and end >= event["end_ms"]):
                    continue
                for pointer, quote in quotes:
                    event["triage_context"]["lifecycle_saved_evidence"].append(dict(
                        family=family, quote=quote, origin=str(path) + "#/" + pointer,
                        sha256=digest, window_start_ms=start, window_end_ms=end,
                        precision="coarse_window_not_sentence", raw_verified=True))

    for event in base.get("events", []):
        corrected = [new for old, new in ORTHOGRAPHIC_CORRECTIONS
                     if new in event.get("ja", "") and old in (event.get("evidence") or {}).get("fw", "")]
        event["triage_context"]["verified_saved_text_sources"] = [dict(r,
            source="agy_scribe", precision="untimed_batch")
            for r in event["triage_context"]["lifecycle_saved_evidence"]
            if r["family"] == "agy_google" and any(new in r["quote"] for new in corrected)]


def _editorial_supersession(event: dict, update: dict, questions: list[str]) -> dict:
    """A later explicit Editorial text adjudication may retire an old dispute.

    This is not a consensus acoustic gate: unchanged text, unresolved Editorial
    questions, missing revision lineage, and bare matching ASRs cannot close it.
    """
    before, after = update.get("before") or {}, update.get("after") or {}
    candidate = str(event.get("ja") or "")
    blocked = []
    if update.get("requires_human") is not False or questions or update.get("human_question"):
        blocked.append("EDITORIAL_STILL_UNRESOLVED_OR_ABSENT")
    if not update.get("reason") or after.get("ja") != candidate or after.get("zh") != event.get("zh"):
        blocked.append("REVISION_NOT_BOUND_TO_CURRENT_CANDIDATE")
    old, new = _norm(before.get("ja", "")), _norm(candidate)
    initial = _norm((event.get("agent_decision") or {}).get("ja", ""))
    if not old or old != initial or old == new or _is_placeholder(candidate):
        blocked.append("NO_CHANGED_REVISION_LINEAGE")
    # Bound the changed lexical focus with its surrounding text; tiny edits with
    # insufficient context fail closed. No synonyms or phonetic guesses here.
    edits = [op for op in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
             if op[0] != "equal"]
    focuses = [new[max(0, j1 - 1):min(len(new), max(j2, j1) + 8)]
               for _, _, _, j1, j2 in edits]
    if not focuses or any(len(focus) < 6 for focus in focuses):
        blocked.append("INSUFFICIENT_LEXICAL_CONTEXT")
    cited = []
    for ref in update.get("evidence_refs") or []:
        if isinstance(ref, str) and ":" in ref:
            name, quote = ref.split(":", 1)
            family = SOURCE_META.get(name.strip(), (None, None, None))[1]
            if family in {"qwen", "agy_google"}:
                cited.append((family, _norm(quote)))
    support = []
    for record in (event.get("triage_context") or {}).get("lifecycle_saved_evidence", []):
        quote = _norm(record.get("quote", ""))
        if (record.get("raw_verified") and record.get("sha256") and record.get("origin")
            and record.get("window_start_ms", event["start_ms"] + 1) <= event["start_ms"]
            and record.get("window_end_ms", event["end_ms"] - 1) >= event["end_ms"]
            and any(family == record.get("family") and text and text in quote for family, text in cited)
            and focuses and all(focus in quote for focus in focuses)
            and old not in quote):
            support.append(record)
    if not {"qwen", "agy_google"}.issubset({r["family"] for r in support}):
        blocked.append("MISSING_CITED_RAW_WINDOW_SUPPORT")
    for source, quote in (event.get("evidence") or {}).items():
        if source.startswith("agy_audio") and quote and (not focuses or not all(f in _norm(quote) for f in focuses)):
            blocked.append("TARGETED_AUDIO_ALTERNATIVE_NOT_RESOLVED")
    context = event.get("triage_context") or {}
    if context.get("route_action") in {"BLOCKED_AUTHORIZATION", "DEFERRED_OVER_BUDGET"}:
        blocked.append("UNEXECUTED_OR_BLOCKED_REMEDY")
    return dict(eligible=not blocked, blocked_reasons=blocked, changed_focus=focuses,
        supporting_evidence=support, before=before, after=after,
        editorial_reason=update.get("reason"),
        closure_rule="SAVED_EDITORIAL_TEXT_SUPERSESSION",
        remaining_uncertainty="仅退役已被后续文本裁决处理的旧差异；不证明音频、覆盖、说话人或句级时码正确。")



def _has_saved_reconstruction_evidence(event: dict) -> bool:
    evidence = event.get("evidence") or {}
    has_candidates = bool(str(evidence.get("agy_audio_low") or "").strip()
                          or str(evidence.get("agy_audio_medium") or "").strip())
    span = int(event.get("end_ms", 0)) - int(event.get("start_ms", 0))
    ja = str(event.get("ja") or "")
    return _is_placeholder(ja) and has_candidates and span >= 20000


def reconstruction_draft(event: dict, events: list[dict]) -> dict:
    """Saved window transcription as editable proposals, never invented cue timing.

    Medium supplies ordering; Low is a separate alternative, not extra speech.
    Repeated short responses remain distinct because counts are unverified.
    """
    evidence = event.get("evidence") or {}
    window = (event.get("post_remedy_coverage") or {}).get("window") or {}
    variants = {}
    for source in ("agy_audio_medium", "agy_audio_low"):
        rows = []
        for index, line in enumerate(str(evidence.get(source) or "").splitlines()):
            line = line.strip()
            if not line:
                continue
            rows.append(dict(ja=line, zh="", start_ms=None, end_ms=None,
                source_ref=f"evidence.{source}/line/{index + 1}",
                order=len(rows) + 1, timing_status="TIMING_UNRESOLVED",
                scope_status="WINDOW_MEMBERSHIP_UNRESOLVED",
                human_accepted=False, audio_verified=False))
        variants[source] = rows
    primary = "agy_audio_medium" if variants["agy_audio_medium"] else "agy_audio_low"
    return dict(schema="real05-reconstruction-draft-v1", primary_source=primary,
        segments=variants[primary], alternatives=variants,
        source_window=window,
        linked_event_ids=[e["id"] for e in events if e["id"] == event["id"] or (
            e.get("review_only") and e["start_ms"] < event["end_ms"] and e["end_ms"] > event["start_ms"])],
        candidate_line_count=len(variants[primary]), trusted_sentence_anchor_count=0,
        unresolved_sentence_anchor_count=2 * len(variants[primary]),
        from_scratch_transcription_count=None,
        note="窗口包含邻条；先删去已覆盖文字，再核听拆合。Low 与 Medium 为同模型家族替代版本，不叠加计数；短回应与可能真实重复保留。没有可信句轴，不能推导缺句数或完整性。")


def _candidate_source_comparison(event: dict, context: dict) -> dict:
    candidate = str(event.get("ja") or "")
    evidence = event.get("evidence") if isinstance(event.get("evidence"), dict) else {}
    refs = []
    direct_match = False
    direct_difference = False
    untimed_difference = False
    for raw_name, quote in sorted(evidence.items()):
        if not isinstance(quote, str) or not quote.strip():
            continue
        source, family, precision = _source_meta(raw_name, context)
        normalized_candidate, normalized_quote = _norm(candidate), _norm(quote)
        contains = bool(normalized_candidate and normalized_candidate in normalized_quote)
        exact = bool(normalized_candidate and normalized_candidate == normalized_quote)
        is_local = precision == "cue_timed_candidate"
        relationship = ("direct_local_exact_match" if is_local and exact else
                        "direct_local_difference" if is_local else
                        "context_only_mention" if contains else "untimed_other_text")
        if is_local:
            if exact:
                direct_match = True
            elif normalized_candidate and normalized_quote:
                direct_difference = True
        elif not contains and normalized_candidate:
            untimed_difference = True
        refs.append(dict(source=source, family=family, quote=quote[:500], origin=f"evidence.{raw_name}",
                         precision=precision, relationship=relationship, exact_phrase=exact,
                         can_locally_support_candidate=bool(is_local and exact)))
    for ref in event.get("editorial_evidence_refs") or []:
        if not isinstance(ref, str) or ":" not in ref:
            continue
        raw_name, quote = ref.split(":", 1)
        source, family, precision = _source_meta(raw_name, context)
        refs.append(dict(source=source, family=family, quote=quote[:500], origin="editorial_evidence_refs",
                         precision=precision, relationship="editorial_reference_not_independent", exact_phrase=False,
                         can_locally_support_candidate=False))
    return dict(refs=refs, direct_local_match=direct_match, direct_local_difference=direct_difference,
                untimed_difference=untimed_difference,
                independent_families=sorted({x["family"] for x in refs if x["can_locally_support_candidate"]}))


def _question_issue(question: str, event_id: str, index: int) -> dict:
    is_term = bool(TERM_QUESTION_RE.search(question))
    is_audio = bool(AUDIO_QUESTION_RE.search(question))
    if is_audio:
        category = "SEMANTIC_CONFLICT"
        requires_audio = True
    elif is_term:
        category = "TEXT_NORMALIZATION"
        requires_audio = False
    else:
        category = "UNSPECIFIED_EDITORIAL_QUESTION"
        requires_audio = True
    return dict(issue_id=f"event-question:{event_id}:{index:02d}", category=category,
                summary=question, event_ids=[event_id], evidence_refs=[f"editorial_result.json#/questions[id={event_id}]"],
                requires_audio=requires_audio, status="OPEN")


def _event_issues(event: dict, questions: list[str], update: dict, context: dict,
                  shared_ids: list[str], comparison: dict) -> list[dict]:
    event_id = str(event["id"])
    issues = []
    if event.get("review_only"):
        issues.append(dict(issue_id=f"coverage:{event_id}", category="ACOUSTIC_COVERAGE",
                           summary="核实此窗口是否存在人声、实际内容及与邻条的归属。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    if context.get("pending_seam_items") or context.get("has_substantive_seam"):
        issues.append(dict(issue_id=f"seam:{event_id}", category="FAST_JA_SEAM",
                           summary="未决 Fast-JA seam 需结合两侧播放确认重复、遗漏或独立发言。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    if context.get("boundary_truncated"):
        issues.append(dict(issue_id=f"boundary:{event_id}", category="STRUCTURE_TIMING",
                           summary="事件标记为边界截断，需人工核对句界和时间轴。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    # A review-only coverage query is not yet a confirmed spoken subtitle.
    # Do not create a translation-completion task until the audio establishes
    # that there is speech to translate.
    adjudication = event.get("coverage_adjudication") or {}
    speech_confirmed = bool(adjudication.get("status") == "INDEPENDENT_SPEECH"
                            and adjudication.get("audio_verified") and adjudication.get("reviewer"))
    if ((not event.get("review_only") or speech_confirmed) and
            (event.get("pending_editorial_translation") or _is_placeholder(event.get("zh")))):
        issues.append(dict(issue_id=f"translation:{event_id}", category="TRANSLATION_COMPLETION",
                           summary="中文缺失或含待确认占位；需补齐后仍保持 Candidate。",
                           event_ids=[event_id], requires_audio=False, status="OPEN"))
    if _is_placeholder(event.get("ja")):
        needs_timing = bool(re.search(r"范围|対応範囲|句界|时间轴|時間軸", str(event.get("ja") or "")))
        issues.append(dict(issue_id=f"placeholder:{event_id}", category="STRUCTURE_TIMING" if needs_timing else "ACOUSTIC_CONTENT",
                           summary="日文为空或为占位；不能人工接受，需根据实际音频补充。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    flags = event.get("content_risk_flags") or []
    for n, flag in enumerate(flags):
        detail = flag.get("detail", "") if isinstance(flag, dict) else str(flag)
        code = flag.get("code", "unknown") if isinstance(flag, dict) else "content-risk"
        issues.append(dict(issue_id=f"content-risk:{event_id}:{n}", category="SEMANTIC_CONFLICT",
                           summary=f"内容规则风险 {code}: {detail}", event_ids=[event_id],
                           requires_audio=True, status="OPEN"))

    term_questions = [q for q in questions
                      if TERM_QUESTION_RE.search(q) and not AUDIO_QUESTION_RE.search(q)]
    other_questions = [q for q in questions
                       if not TERM_QUESTION_RE.search(q) or AUDIO_QUESTION_RE.search(q)]
    if not shared_ids:
        for n, question in enumerate(term_questions, 1):
            issues.append(dict(issue_id=f"term-question:{event_id}:{n:02d}", category="TEXT_NORMALIZATION",
                               summary=question, event_ids=[event_id], requires_audio=False, status="OPEN",
                               evidence_refs=[f"editorial_result.json#/questions[id={event_id}]"],
                               candidate_variants=[]))
    for n, question in enumerate(other_questions, 1):
        issues.append(_question_issue(question, event_id, n))

    # Editorial's requires_human is a pointer to a scoped issue, never a blanket
    # permanent gate. If no specific issue was saved, fail closed as unclassified.
    if update.get("requires_human") and not questions and not update.get("human_question"):
        issues.append(dict(issue_id=f"editorial-unspecified:{event_id}", category="UNSPECIFIED_EDITORIAL_QUESTION",
                           summary="Editorial 设置 requires_human，但回执未说明具体问题；须人工查看编辑差异。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    elif update.get("human_question") and not questions and not any(
            update["human_question"] == i.get("summary") for i in issues):
        issues.append(_question_issue(str(update["human_question"]), event_id, len(issues) + 1))

    direct_diff = comparison["direct_local_difference"]
    if direct_diff:
        issues.append(dict(issue_id=f"local-source-difference:{event_id}", category="SEMANTIC_CONFLICT",
                           summary="候选与句级 Faster-Whisper 文本不同；不能凭未定时整段来源消除此分歧。",
                           event_ids=[event_id], requires_audio=True, status="OPEN",
                           evidence_refs=[r["origin"] for r in comparison["refs"]
                                          if r["precision"] == "cue_timed_candidate"]))
    if (event.get("must_review_without_pending_translation")
            and not any(issue.get("requires_audio") for issue in issues)
            and not any(TERM_QUESTION_RE.search(question) for question in questions)
            and not shared_ids):
        issues.append(dict(issue_id=f"qa-residual-review:{event_id}", category="ACOUSTIC_UNRESOLVED",
            summary="QA保存了独立于待翻译状态的必审触发；当前没有可追溯的文本裁决覆盖该触发。",
            event_ids=[event_id], requires_audio=True, status="OPEN",
            evidence_refs=["review_base.json#/must_review_without_pending_translation"]))
    if (event.get("post_remedy_coverage") or {}).get("requires_human"):
        issues.append(dict(issue_id=f"remedy-unresolved:{event_id}", category="ACOUSTIC_COVERAGE",
                           summary="AGY 补救后仍标记 HUMAN_ADJUDICATION；未解决声学问题继续人工听音。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    remedy_status = context.get("remedy_status")
    if remedy_status in {"FAILED", "UNKNOWN_REQUEST_STATE", "BUDGET_EXHAUSTED", "DEFERRED_OVER_BUDGET", "BLOCKED_AUTHORIZATION"}:
        issues.append(dict(issue_id=f"remedy-state:{event_id}", category="ACOUSTIC_COVERAGE",
                           summary=f"声学补救状态为 {remedy_status}，不得自动当作已解决。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    if context.get("route_action") in {"DEFERRED_HUMAN", "BLOCKED_AUTHORIZATION", "DEFERRED_OVER_BUDGET"}:
        route_reason = str(context.get("route_reason") or "未记录具体理由")
        combined_question = " ".join([*questions, route_reason])
        route_is_text_only = bool(TERM_QUESTION_RE.search(combined_question)
                                  and not AUDIO_QUESTION_RE.search(route_reason))
        if not route_is_text_only:
            issues.append(dict(issue_id=f"route-deferred:{event_id}", category="ACOUSTIC_COVERAGE",
                               summary=f"Supervisor 保留人工处置：{route_reason}",
                               event_ids=[event_id], requires_audio=True, status="OPEN"))

    # A legacy risk label without a concrete closing issue remains unresolved; it
    # no longer prevents a reviewer from closing a *specific* text-only issue.
    if event.get("must_review") and not issues and not shared_ids:
        issues.append(dict(issue_id=f"legacy-risk:{event_id}", category="LEGACY_RISK_UNRESOLVED",
                           summary="历史必审标记没有足够细的触发信息；目前无证据安全关闭，保留人工复核。",
                           event_ids=[event_id], requires_audio=True, status="OPEN"))
    return issues


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged = []
    for start, end in sorted((int(a), int(b)) for a, b in intervals if b > a):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _uncovered_intervals(intervals: list[tuple[int, int]], covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    remaining = []
    for start, end in intervals:
        fragments = [(start, end)]
        for cover_start, cover_end in covered:
            next_fragments = []
            for left, right in fragments:
                if cover_end <= left or cover_start >= right:
                    next_fragments.append((left, right))
                    continue
                if left < cover_start:
                    next_fragments.append((left, cover_start))
                if cover_end < right:
                    next_fragments.append((cover_end, right))
            fragments = next_fragments
        remaining.extend(fragments)
    return [(a, b) for a, b in remaining if b > a]


def _sampling_playback_plan(events: list[dict], sampled_ids: set[str], tasks: list[dict],
                            source_start_ms: int, source_end_ms: int) -> dict:
    samples = [e for e in events if str(e.get("id")) in sampled_ids]
    sample_intervals = _merge_intervals([
        (max(source_start_ms, int(e["start_ms"]) - DEFAULT_CONTEXT_MS),
         min(source_end_ms, int(e["end_ms"]) + DEFAULT_CONTEXT_MS)) for e in samples
    ])
    required_intervals = _merge_intervals([
        (max(source_start_ms, int(t["audio_default_start_ms"])),
         min(source_end_ms, int(t["audio_default_end_ms"])))
        for t in tasks if t.get("audio_required_event_ids")
    ])
    cumulative = sum(max(0, min(source_end_ms, int(e["end_ms"]) + DEFAULT_CONTEXT_MS)
                         - max(source_start_ms, int(e["start_ms"]) - DEFAULT_CONTEXT_MS)) for e in samples)
    additional = _uncovered_intervals(sample_intervals, required_intervals)
    return dict(sample_event_count=len(samples),
                sample_task_group_count=sum(bool(t.get("sampled_event_ids")) for t in tasks),
                sampling_only_task_group_count=sum(bool(t.get("sampled_event_ids"))
                                                   and not bool(t.get("audio_required_event_ids")) for t in tasks),
                cumulative_default_playback_seconds=round(cumulative / 1000, 3),
                unique_default_audio_coverage_seconds=round(sum(b-a for a, b in sample_intervals) / 1000, 3),
                additional_unique_audio_coverage_seconds=round(sum(b-a for a, b in additional) / 1000, 3),
                default_intervals_ms=[[a, b] for a, b in sample_intervals],
                additional_intervals_ms=[[a, b] for a, b in additional])


def _playback_plan(tasks: list[dict], source_start_ms: int, source_end_ms: int) -> dict:
    defaults = [(max(source_start_ms, t["audio_default_start_ms"]),
                 min(source_end_ms, t["audio_default_end_ms"])) for t in tasks]
    union = _merge_intervals(defaults)
    cumulative_ms = sum(max(0, b - a) for a, b in defaults)
    unique_ms = sum(b - a for a, b in union)
    return dict(default_context_ms=DEFAULT_CONTEXT_MS, task_clip_count=len(defaults),
                cumulative_default_playback_seconds=round(cumulative_ms / 1000, 3),
                unique_default_audio_coverage_seconds=round(unique_ms / 1000, 3),
                repeated_default_playback_seconds=round(max(0, cumulative_ms - unique_ms) / 1000, 3),
                unique_coverage_ratio=round(unique_ms / max(1, source_end_ms - source_start_ms), 5),
                default_intervals_ms=[[a, b] for a, b in defaults],
                unique_intervals_ms=[[a, b] for a, b in union])


def _build_tasks(events: list[dict], source_start_ms: int, source_end_ms: int) -> list[dict]:
    actionable = sorted((e for e in events if e.get("audio_review_required") or e.get("sample")),
                        key=lambda e: (int(e["start_ms"]), int(e["end_ms"]), str(e["id"])))
    groups: list[list[dict]] = []
    reserved_ids: set[str] = set()

    # A long untimed/placeholder subtitle is a reconstruction anchor. Attach its
    # nearby coverage gaps and immediately following reviewed cues to that one
    # bounded task; earlier cues remain in their own task instead of consuming
    # the 45-second span and pushing the final gap into a second task.
    for anchor in actionable:
        duration = int(anchor["end_ms"]) - int(anchor["start_ms"])
        if (anchor.get("review_only") or duration < 20000
                or not anchor.get("split_reference_candidates")):
            continue
        anchor_start, anchor_end = int(anchor["start_ms"]), int(anchor["end_ms"])
        members = []
        for event in actionable:
            event_id = str(event["id"])
            if event_id in reserved_ids:
                continue
            start, end = int(event["start_ms"]), int(event["end_ms"])
            is_anchor = event_id == str(anchor["id"])
            nearby_gap = bool(event.get("review_only") and start >= anchor_start - TASK_GAP_MS
                              and start <= anchor_end + 12000 and end >= anchor_start - TASK_GAP_MS)
            nearby_cue = bool(not event.get("review_only") and not is_anchor
                              and start >= anchor_start and start <= anchor_end + 12000)
            if is_anchor or nearby_gap or nearby_cue:
                members.append(event)
        if members and max(int(e["end_ms"]) for e in members) - min(int(e["start_ms"]) for e in members) <= TASK_MAX_SPAN_MS:
            members.sort(key=lambda e: (int(e["start_ms"]), int(e["end_ms"]), str(e["id"])))
            groups.append(members)
            reserved_ids.update(str(e["id"]) for e in members)

    current: list[dict] = []
    current_end = None
    for event in actionable:
        if str(event["id"]) in reserved_ids:
            continue
        event_context = event.get("triage_context") if isinstance(event.get("triage_context"), dict) else {}
        event_seams = set(map(str, event_context.get("pending_seam_items") or []))
        same_window = bool(current and event.get("review_window_id")
                           and event.get("review_window_id") == current[-1].get("review_window_id"))
        current_seams = set()
        for prior in current:
            prior_context = prior.get("triage_context") if isinstance(prior.get("triage_context"), dict) else {}
            current_seams.update(map(str, prior_context.get("pending_seam_items") or []))
        same_seam = bool(current and event_seams & current_seams)
        near = bool(current and int(event["start_ms"]) - int(current_end) <= TASK_GAP_MS)
        span_fits = bool(current and max(int(current_end), int(event["end_ms"]))
                         - int(current[0]["start_ms"]) <= TASK_MAX_SPAN_MS)
        if current and not ((same_window or same_seam or near) and span_fits):
            groups.append(current)
            current = []
            current_end = None
        if not current:
            current_end = int(event["end_ms"])
        current.append(event)
        current_end = max(int(current_end), int(event["end_ms"]))
    if current:
        groups.append(current)
    groups.sort(key=lambda group: (min(int(e["start_ms"]) for e in group),
                                  min(str(e["id"]) for e in group)))

    tasks = []
    for index, group in enumerate(groups, 1):
        start_ms = min(int(e["start_ms"]) for e in group)
        end_ms = max(int(e["end_ms"]) for e in group)
        ids = [str(e["id"]) for e in group]
        required = [str(e["id"]) for e in group if e.get("audio_review_required") and e.get("must_review")]
        sampled = [str(e["id"]) for e in group if e.get("sample")]
        windows = sorted({str(e["review_window_id"]) for e in group if e.get("review_window_id")})
        task_id = f"AT-{index:02d}"
        is_reconstruction = any(e.get("split_reference_candidates") for e in group)
        task = dict(task_id=task_id, task_type="AUDIO_RECONSTRUCTION" if is_reconstruction else "AUDIO_REVIEW",
                    start_ms=start_ms, end_ms=end_ms,
                    audio_default_start_ms=max(source_start_ms, start_ms - DEFAULT_CONTEXT_MS),
                    audio_default_end_ms=min(source_end_ms, end_ms + DEFAULT_CONTEXT_MS),
                    audio_5s_start_ms=max(source_start_ms, start_ms - OPTIONAL_CONTEXT_MS),
                    audio_5s_end_ms=min(source_end_ms, end_ms + OPTIONAL_CONTEXT_MS),
                    audio_full_start_ms=max(source_start_ms, start_ms),
                    audio_full_end_ms=min(source_end_ms, end_ms),
                    audio_start_ms=max(source_start_ms, start_ms - DEFAULT_CONTEXT_MS),
                    audio_end_ms=min(source_end_ms, end_ms + DEFAULT_CONTEXT_MS),
                    event_ids=ids, audio_required_event_ids=required, human_required_event_ids=required,
                    sampled_event_ids=sampled, acoustic_window_ids=windows,
                    context_event_ids=sorted(str(e["id"]) for e in events
                        if str(e["id"]) not in ids and int(e["start_ms"]) < end_ms and int(e["end_ms"]) > start_ms),
                    event_details=[dict(event_id=str(e["id"]), start_ms=e["start_ms"], end_ms=e["end_ms"],
                        disposition=e.get("post_editorial_triage", {}).get("final_decision"),
                        open_issue_ids=e.get("post_editorial_triage", {}).get("open_issue_ids", []),
                        unresolved_acoustic_conflict=e.get("post_editorial_triage", {}).get("unresolved_acoustic_conflict"),
                        review_only=bool(e.get("review_only"))) for e in group],
                    task_rule=(f"长段重建锚点 + 邻近覆盖缺口；跨度≤{TASK_MAX_SPAN_MS}ms" if is_reconstruction else
                               f"声学任务/独立样本；连续间隔≤{TASK_GAP_MS}ms或同一实际重听窗口，跨度≤{TASK_MAX_SPAN_MS}ms"),
                    requires_full_context=any(e.get("requires_full_context") for e in group))
        tasks.append(task)
        for event in group:
            event["audio_review_task_id"] = task_id
    return tasks


def verdict_content(base: dict, event: dict) -> dict:
    """Capture the review subject independently of mutable triage metadata."""
    content = {key: event.get(key) for key in (
        "id", "ja", "zh", "start_ms", "end_ms", "speaker", "speaker_id",
        "review_only", "exclude_from_srt", "children", "child_events", "sentence_blocks",
        "sub_cues", "cues", "subtitles", "parent_event_id",
    )}
    content["source"] = {key: base.get(key) for key in (
        "batch", "audio_sha256", "input_audio_sha256", "source_start_ms", "source_end_ms",
    )}
    return copy.deepcopy(content)


def bind_human_verdict(base: dict, event: dict) -> None:
    if "prior_human_verdict" not in event and (
        event.get("acceptance") in {"HumanAccepted", "Gold"} or event.get("human_accepted") is True
    ):
        event["prior_human_verdict"] = dict(
            content=verdict_content(base, event), source_version=base.get("version"),
            acceptance=event.get("acceptance"), human_accepted=event.get("human_accepted"),
            audio_verification=copy.deepcopy(event.get("audio_verification")),
        )


def _preserve_verdict(base: dict, event: dict, update: dict) -> None:
    previous = event.get("prior_human_verdict")
    if previous is None and update and not update.get("proposal_only"):
        if event.get("human_accepted") is True or event.get("acceptance") in {"HumanAccepted", "Gold"}:
            event["human_verdict_binding"] = "VERSION_UNVERIFIABLE"
    else:
        bind_human_verdict(base, event)
        previous = event.get("prior_human_verdict")
    if previous and previous.get("content") == verdict_content(base, event):
        event.pop("human_verdict_binding", None)
        evidence = event.get("audio_verification")
        valid_audio = isinstance(evidence, dict) and evidence == previous.get("audio_verification") and (
            evidence.get("declared_by_reviewer") is True and bool(evidence.get("reviewer"))
            and bool(evidence.get("audio_sha256"))
            and evidence["audio_sha256"] in (base.get("audio_sha256"), base.get("input_audio_sha256"))
            and evidence.get("source_start_ms") == event.get("start_ms")
            and evidence.get("source_end_ms") == event.get("end_ms")
        )
        event["audio_verified"] = event.get("audio_verified") is True and valid_audio
        return
    if previous:
        event["human_verdict_binding"] = "CONTENT_CHANGED"
    event["human_accepted"] = False
    event["audio_verified"] = False
    event["acceptance"] = "Candidate"


def apply_post_editorial_triage(base: dict, editorial_result: dict, *, seed: str | None = None,
                               sampled_event_ids: set[str] | None = None,
                               sampling_policy_status: str | None = None) -> dict:
    """Create scoped, auditable text issues and acoustic tasks for saved evidence."""
    seed = seed or f"{SAMPLING_POLICY_VERSION}|{base.get('input_audio_sha256') or base.get('audio_sha256') or base.get('batch')}"
    sampling_policy_status = sampling_policy_status or upstream_sampling_state(base.get("sampling"))
    questions = _question_map(editorial_result)
    updates = _update_map(editorial_result)
    shared_issues, shared_by_event = _shared_issue_templates(base.get("events", []), questions)
    decisions = {}

    for event in base.get("events", []):
        event_id = str(event["id"])
        previous_triage = event.get("post_editorial_triage") or {}
        original_must = bool(previous_triage.get("original_must_review", event.get("must_review")))
        original_risk = previous_triage.get("original_risk_status") or (event.get("agent_decision") or {}).get("risk")
        context = event.get("triage_context") if isinstance(event.get("triage_context"), dict) else {}
        update = updates.get(event_id, {})
        event_questions = list(dict.fromkeys([*questions.get(event_id, []),
                                  *([str(update.get("human_question"))] if update.get("human_question") else [])]))
        previous_verdict = event.get("prior_human_verdict")
        if previous_verdict and previous_verdict.get("content") != verdict_content(base, event):
            event_questions.append("已人工确认的版本与当前字幕内容、边界或人物不同，请复核差异。")
        comparison = _candidate_source_comparison(event, context)
        shared_ids = shared_by_event.get(event_id, [])
        issues = _event_issues(event, event_questions, update, context, shared_ids, comparison)
        for issue_id in shared_ids:
            # Preserve one shared text question per group, regardless of how many
            # Editorial rows repeat it. Each associated event still keeps its own issues.
            shared = next(x for x in shared_issues if x["issue_id"] == issue_id)
            shared.setdefault("question_texts", [])
            shared["question_texts"].extend(q for q in event_questions if q not in shared["question_texts"])
            shared["evidence_refs"].extend(x for x in [
                f"editorial_result.json#/remaining_human_questions[id={event_id}]",
                f"editorial_result.json#/machine_updates[id={event_id}]",
            ] if x not in shared["evidence_refs"])
            if issue_id not in [x["issue_id"] for x in issues]:
                issues.append(dict(issue_id=issue_id, category="SHARED_TERM", summary=shared["label"],
                                   event_ids=shared["event_ids"], requires_audio=False, status="OPEN_MANUAL_REFERENCE"))

        # Remove duplicate same-category/same-summary issues while preserving references.
        unique_issues = []
        seen = set()
        for issue in issues:
            key = (issue["issue_id"], issue["category"])
            if key not in seen:
                unique_issues.append(issue)
                seen.add(key)
        issues = unique_issues
        closure = _saved_difference_closure(event, comparison)
        resolved_issues = []
        if closure:
            for issue in issues:
                if issue["issue_id"] == f"local-source-difference:{event_id}":
                    resolved_issues.append(dict(issue, status="RESOLVED_BY_MACHINE",
                        original_problem=issue["summary"], final_candidate=event.get("ja"),
                        closure_reason=closure["difference_types"], supporting_evidence=closure["support"],
                        remaining_uncertainty=closure["remaining_uncertainty"]))
            issues = [i for i in issues if i["issue_id"] not in {r["issue_id"] for r in resolved_issues}]
        supersession = _editorial_supersession(event, update, event_questions)
        if supersession["eligible"]:
            # Structural, coverage, explicit semantic questions and failed remedies
            # are independent issues and are never retired by a text correction.
            retireable = {f"local-source-difference:{event_id}", f"route-deferred:{event_id}"}
            for issue in issues:
                route = str(context.get("route_reason") or "")
                route_is_lexical = bool(re.search(r"versus|disagreement|changes meaning", route, re.I))
                route_has_structural_risk = bool(re.search(
                    r"timing|boundary|coverage|seam|omission|overlap|missing|tail|speaker|utterance|句界|覆盖|遗漏|重叠|尾音|发言", route, re.I))
                if issue["issue_id"] in retireable and (not issue["issue_id"].startswith("route-deferred:")
                        or (route_is_lexical and not route_has_structural_risk)):
                    resolved_issues.append(dict(issue, status="RESOLVED_BY_MACHINE",
                        original_problem=issue["summary"], final_candidate=event.get("ja"),
                        closure_rule=supersession["closure_rule"],
                        closure_reason=supersession["editorial_reason"],
                        revision_before=supersession["before"], revision_after=supersession["after"],
                        supporting_evidence=supersession["supporting_evidence"],
                        remaining_uncertainty=supersession["remaining_uncertainty"]))
            closed_ids = {r["issue_id"] for r in resolved_issues}
            issues = [i for i in issues if i["issue_id"] not in closed_ids]
        audio_required = any(i.get("requires_audio") for i in issues)
        text_open = any(not i.get("requires_audio") for i in issues)
        if original_must and not issues and not resolved_issues:
            issues.append(dict(issue_id=f"legacy-risk:{event_id}", category="LEGACY_RISK_UNRESOLVED",
                               summary="历史必审没有可关闭的具体问题证据，继续人工复核。",
                               event_ids=[event_id], requires_audio=True, status="OPEN"))
            audio_required = True
        lifecycle = dict(schema="scoped-risk-lifecycle-v1",
            candidate_sha256=canonical_hash(dict(ja=event.get("ja"), zh=event.get("zh"))),
            historical_mandatory=original_must, historical_risk_status=original_risk,
            open_issue_ids=[i["issue_id"] for i in issues],
            issues=issues, resolved_issues=resolved_issues, complete=True)
        must = mandatory_review_required(dict(ja=event.get("ja"), zh=event.get("zh"),
            action=(event.get("agent_decision") or {}).get("action"), risk=original_risk),
            boundary_truncated=bool(context.get("boundary_truncated")),
            review_only=bool(event.get("review_only")), flags=event.get("content_risk_flags"),
            has_substantive_seam=bool(context.get("has_substantive_seam")),
            issue_lifecycle=lifecycle)

        if must:
            status = "HUMAN_REQUIRED"
        elif comparison["direct_local_match"] and not _is_placeholder(event.get("zh")):
            status = "SPOT_CHECK_ELIGIBLE"
        else:
            status = "CANDIDATE_UNREVIEWED"
        event["must_review"] = must
        event["audio_review_required"] = bool(audio_required)
        event["sample"] = False
        has_explicit_audio_signal = bool(event.get("review_only") or context.get("pending_seam_items")
            or context.get("has_substantive_seam") or context.get("boundary_truncated")
            or (event.get("post_remedy_coverage") or {}).get("requires_human")
            or _is_placeholder(event.get("ja")) or (comparison["direct_local_difference"] and not resolved_issues))
        acoustic_state = (True if has_explicit_audio_signal else
                          None if comparison["untimed_difference"] or audio_required else False)
        event["post_editorial_triage"] = dict(
            event_id=event_id, original_must_review=original_must, original_risk_status=original_risk,
            original_supervisor_state=event.get("supervisor_state"),
            original_supervisor_state_history=event.get("supervisor_state_history") or [],
            legacy_trigger_reasons=[
                name for name, active in (
                    ("legacy_must_review=true", original_must),
                    ("original agent_decision.risk=high", original_risk == "high"),
                    ("must_review_without_pending_translation=true", bool(event.get("must_review_without_pending_translation"))),
                    ("pending_editorial_translation=true", bool(event.get("pending_editorial_translation"))),
                    ("review_only coverage query", bool(event.get("review_only"))),
                    ("Editorial requires_human=true", bool(update.get("requires_human"))),
                ) if active
            ],
            final_decision=status, problem="；".join(dict.fromkeys(i["summary"] for i in issues)) or "无已保存的必审问题；保持未人工确认 Candidate。",
            issue_categories=sorted({i["category"] for i in issues}), issues=issues,
            open_issue_ids=[i["issue_id"] for i in issues], shared_issue_ids=shared_ids,
            evidence_refs=comparison["refs"], evidence_families=comparison["independent_families"],
            evidence_lowering_risk_sources=[r["source"] for r in comparison["refs"] if r["can_locally_support_candidate"]],
            evidence_retaining_risk_sources=[r["source"] for r in comparison["refs"] if r["relationship"] in {"direct_local_difference", "untimed_other_text"}],
            unresolved_acoustic_conflict=acoustic_state,
            valid_chinese_translation=not _is_placeholder(event.get("zh")),
            requires_full_context=bool(event.get("review_only") or context.get("pending_seam_items")
                or context.get("boundary_truncated") or _has_saved_reconstruction_evidence(event)),
            decision_rule_source="post_editorial_review_triage.py v3: scoped issues, timing-aware evidence, hard acoustic gates",
            editorial_question_refs=event_questions,
            editorial_change=(dict(before=update.get("before"), after=update.get("after"), reason=update.get("reason"),
                                   evidence_refs=update.get("evidence_refs") or [], requires_human=bool(update.get("requires_human")))
                              if update else None),
            editorial_requires_human=bool(update.get("requires_human")),
            trigger_context=dict(source_precision=copy.deepcopy(context.get("source_precision") or {}),
                pending_seam_items=context.get("pending_seam_items") or [],
                seam_details=context.get("seam_details") or [], route_action=context.get("route_action"),
                route_reason=context.get("route_reason"), remedy_status=context.get("remedy_status"),
                remedy_window_id=context.get("remedy_window_id"), trace_refs=context.get("trace_refs") or []),
            lifecycle_evaluation=supersession,
            issue_lifecycle=lifecycle,
            risk_closure=dict(eligible_for_text_issue_closure=bool(text_open and not audio_required),
                closed_by_saved_evidence=bool(resolved_issues), resolved_issues=resolved_issues,
                status="OPEN" if issues else "RESOLVED_BY_MACHINE" if resolved_issues else "NO_OPEN_ISSUE",
                reason="逐问题检查后续文本裁决与原始回执；独立声学、覆盖、句界问题继续开放。"),
            downgrade_reason=None,
            sample_pool_member=not must,
            sample_selected=False,
        )
        event["issue_status"] = {i["issue_id"]: i["status"] for i in [*issues, *resolved_issues]}
        _preserve_verdict(base, event, update)
        if _has_saved_reconstruction_evidence(event):
            evidence = event.get("evidence") or {}
            event["split_reference_candidates"] = dict(low=evidence.get("agy_audio_low"),
                                                        medium=evidence.get("agy_audio_medium"),
                                                        timing_note="保存的 AGY 文字没有句级时间戳；仅作拆句参考。")
            event["reconstruction_draft"] = reconstruction_draft(event, base.get("events", []))
        decisions[event_id] = event["post_editorial_triage"]

    sample_pool_events = [e for e in base.get("events", [])
                          if decisions[str(e["id"])]["sample_pool_member"]]
    sample_pool_events.sort(key=lambda e: (int(e.get("start_ms", 0)), int(e.get("end_ms", 0)),
                                           str(e.get("ja") or ""), str(e.get("zh") or "")))
    sample_pool = [str(e["id"]) for e in sample_pool_events]
    sample_size_requested = sampling_target(len(sample_pool_events))
    upstream_sampling = base.get("sampling") if isinstance(base.get("sampling"), dict) else {}
    raw_spot_route_ids = set(map(str, upstream_sampling.get("raw_spot_check_route_ids", [])))
    routed_sample_pool_events = [e for e in sample_pool_events if str(e["id"]) in raw_spot_route_ids]
    if raw_spot_route_ids and len(routed_sample_pool_events) >= sample_size_requested:
        sampling_selection_events = routed_sample_pool_events
        selection_pool_rule = "eligible routed spot-check pool"
    else:
        sampling_selection_events = sample_pool_events
        selection_pool_rule = "all final nonrequired events; routed pool was absent or smaller than target"
    input_sampled_ids = set(map(str, sampled_event_ids or []))
    preserved = input_sampled_ids & set(sample_pool)
    excluded_upstream_required_ids = sorted(input_sampled_ids - set(sample_pool))
    if sampling_policy_status == "sampling_disabled":
        sampled = []
        sampling_scheme = "explicitly_disabled"
    else:
        # Retain valid upstream samples, then fill only the gap created by a
        # newly eligible post-Editorial low-risk population. Empty upstream
        # samples are not interpreted as a request to bypass default sampling.
        sampled = set(preserved)
        remaining = [e for e in sampling_selection_events if str(e["id"]) not in sampled]
        if len(sampled) < sample_size_requested:
            supplement = select_deterministic_sample(
                remaining, sample_size_requested - len(sampled), seed)
            sampled.update(str(e["id"]) for e in supplement)
        sampled = sorted(sampled)
        sampling_scheme = ("preserved_and_completed_upstream_sample_set" if preserved
                           else "seeded_random_from_nonrequired_events")
    for event in base.get("events", []):
        event_id = str(event["id"])
        event["sample"] = event_id in sampled
        decisions[event_id]["sample_selected"] = event_id in sampled
        if event["must_review"]:
            event["post_editorial_triage"]["final_decision"] = "HUMAN_REQUIRED"
        elif event["sample"]:
            event["post_editorial_triage"]["final_decision"] = "SPOT_CHECK_ELIGIBLE"
        else:
            event["post_editorial_triage"]["final_decision"] = "CANDIDATE_UNREVIEWED"

    audio_tasks = _build_tasks(base.get("events", []), int(base.get("source_start_ms", 0)), int(base.get("source_end_ms", 0)))
    text_issues = []
    for shared in shared_issues:
        text_issues.append(shared)
    for event in base.get("events", []):
        for issue in event["post_editorial_triage"]["issues"]:
            if issue["requires_audio"]:
                continue
            if issue["issue_id"] in {x["issue_id"] for x in shared_issues}:
                continue
            text_issues.append(dict(issue, label=issue["summary"], candidate_variants=[], propagatable_variants=[],
                                    status="OPEN_MANUAL_REVIEW", canonical_term=None, reference=None))
    # Shared term items with the same issue_id were attached to multiple event records;
    # keep one task-level record and complete the event membership deterministically.
    for issue in text_issues:
        issue["event_ids"] = sorted(set(issue.get("event_ids", [])),
                                    key=lambda eid: (next((e["start_ms"] for e in base["events"] if e["id"] == eid), 0), eid))
    issue_lookup = {i["issue_id"]: i for i in text_issues}
    audio_issue_tasks = []
    for task in audio_tasks:
        issue_ids = sorted({iid for eid in task["audio_required_event_ids"]
                            for iid in decisions[eid]["open_issue_ids"]})
        audio_issue_tasks.append(dict(issue_id=f"audio-task:{task['task_id']}", category="ACOUSTIC_REVIEW_TASK",
            label=f"连续听音任务 {task['task_id']}", event_ids=task["audio_required_event_ids"],
            requires_audio=True, status="OPEN", linked_issue_ids=issue_ids, task_id=task["task_id"]))
    all_review_issues = sorted([*text_issues, *audio_issue_tasks],
                               key=lambda x: ((x.get("event_ids") or [""])[0], x["issue_id"]))
    playback = _playback_plan(audio_tasks, int(base.get("source_start_ms", 0)), int(base.get("source_end_ms", 0)))
    sampling_playback = _sampling_playback_plan(base.get("events", []), set(sampled), audio_tasks,
        int(base.get("source_start_ms", 0)), int(base.get("source_end_ms", 0)))
    current_issue_records = [
        issue
        for event in base.get("events", [])
        for issue in (event.get("post_editorial_triage") or {}).get("issues", [])
    ] + text_issues
    current_open_issue_ids = {
        str(issue["issue_id"])
        for issue in current_issue_records if issue.get("status") in OPEN_ISSUE_STATUSES
    }
    resolved_issue_ids = {
        str(issue["issue_id"])
        for event in base.get("events", [])
        for issue in (event.get("post_editorial_triage") or {}).get("risk_closure", {}).get("resolved_issues", [])
        if issue.get("status") in CLOSED_ISSUE_STATUSES
    }
    conditional_translation_ids = sorted(
        f"translation:{e['id']}" for e in base.get("events", [])
        if e.get("review_only") and e.get("pending_editorial_translation")
        and not ((e.get("coverage_adjudication") or {}).get("status") == "INDEPENDENT_SPEECH"
                 and (e.get("coverage_adjudication") or {}).get("audio_verified")
                 and (e.get("coverage_adjudication") or {}).get("reviewer"))
    )
    audio_required_event_ids = {
        str(e["id"]) for e in base.get("events", []) if e.get("must_review")
        and any(i.get("requires_audio") and i.get("status") in OPEN_ISSUE_STATUSES
                for i in (e.get("post_editorial_triage") or {}).get("issues", []))
    }
    acoustic_task_group_count = sum(bool(t.get("audio_required_event_ids")) for t in audio_tasks)
    final_sampling_status = (
        "sampling_disabled" if sampling_policy_status == "sampling_disabled" else
        "sampling_enabled" if sampled else "sampling_enabled_but_empty"
    )
    counts = {status: sum(r["final_decision"] == status for r in decisions.values())
              for status in ("HUMAN_REQUIRED", "SPOT_CHECK_ELIGIBLE", "CANDIDATE_UNREVIEWED")}
    summary = dict(version=TRIAGE_VERSION, legacy_must_review_events=sum(r["original_must_review"] for r in decisions.values()),
        dispositions=counts, downgraded_event_ids=sorted(e["id"] for e in base.get("events", [])
            if decisions[e["id"]]["original_must_review"] and not e["must_review"]), candidate_pool_count=len(sample_pool),
        sampled_event_ids=sampled, sample_count=len(sampled), review_task_count=len(audio_tasks),
        open_issue_count=sum(len((e.get("post_editorial_triage") or {}).get("open_issue_ids", []))
                             for e in base.get("events", [])),
        audio_required_event_count=len(audio_required_event_ids),
        audio_task_count=len(audio_tasks), acoustic_task_group_count=acoustic_task_group_count,
        text_issue_task_count=len({str(i["issue_id"]) for i in text_issues}),
        shared_term_issue_count=len({str(i["issue_id"]) for i in shared_issues}), review_issue_count=len(all_review_issues),
        open_issue_occurrence_count=sum(len((e.get("post_editorial_triage") or {}).get("open_issue_ids", []))
                                        for e in base.get("events", [])),
        distinct_open_issue_count=len(current_open_issue_ids),
        open_issue_statuses=sorted(OPEN_ISSUE_STATUSES),
        closed_issue_count=len(resolved_issue_ids), closed_issue_ids=sorted(resolved_issue_ids),
        conditional_translation_task_count=len(conditional_translation_ids),
        conditional_translation_task_ids=conditional_translation_ids,
        sample_status=final_sampling_status, upstream_sample_status=sampling_policy_status,
        sample_task_group_count=sampling_playback["sample_task_group_count"],
        sampling_only_task_group_count=sampling_playback["sampling_only_task_group_count"],
        sampling_playback_plan=sampling_playback,
        actionable_event_count=sum(bool(e.get("must_review") or e.get("sample")) for e in base.get("events", [])),
        coverage_review_events=sum(bool(e.get("review_only")) and bool(e.get("must_review")) for e in base.get("events", [])),
        unresolved_acoustic_conflict_counts={key:sum(r["unresolved_acoustic_conflict"] is val for r in decisions.values())
                                             for key,val in (("true",True),("false",False),("unknown",None))},
        audio_playback_plan=playback,
        risk_note="Saved Editorial text supersession retires scoped historical disputes only; no HumanAccepted or AudioVerified claim.")
    base["review_triage_version"] = TRIAGE_VERSION
    base["review_tasks"] = audio_tasks
    base["review_issues"] = all_review_issues
    base["shared_term_issues"] = shared_issues
    base["sampling"] = dict(policy_version=SAMPLING_POLICY_VERSION, enabled=sampling_policy_status != "sampling_disabled",
        status=final_sampling_status, upstream_status=sampling_policy_status, scheme=sampling_scheme,
        seed=stable_sampling_seed(seed), population=len(sample_pool), eligible_population=len(sampling_selection_events),
        candidate_pool_ids=[str(e["id"]) for e in sampling_selection_events],
        raw_spot_check_route_ids=sorted(raw_spot_route_ids),
        spot_pool_ids=[str(e["id"]) for e in routed_sample_pool_events],
        selected_count=len(sampled), sampled_event_ids=sampled, upstream_sampled_event_ids=sorted(input_sampled_ids),
        excluded_upstream_required_ids=excluded_upstream_required_ids,
        forced_inclusion_ids=[], sample_size_requested=sample_size_requested,
        selection_rule=(f"Apply the shared production policy to final nonrequired events using {selection_pool_rule}; retain valid upstream samples and top up an empty/short sample. IDs are excluded from deterministic selection."
                        if sampling_policy_status != "sampling_disabled" else "Sampling was explicitly disabled upstream."))
    base["issue_accounting"] = dict(
        open_issue_statuses=sorted(OPEN_ISSUE_STATUSES),
        closed_issue_statuses=sorted(CLOSED_ISSUE_STATUSES),
        open_issue_occurrence_count=summary["open_issue_occurrence_count"],
        distinct_open_issue_count=summary["distinct_open_issue_count"],
        text_issue_task_count=summary["text_issue_task_count"],
        acoustic_task_group_count=acoustic_task_group_count,
        conditional_translation_task_count=len(conditional_translation_ids),
        conditional_translation_task_ids=conditional_translation_ids,
        closed_issue_count=len(resolved_issue_ids), closed_issue_ids=sorted(resolved_issue_ids),
    )
    base["human_accepted"] = False
    base["audio_verified"] = False
    return dict(base=base, summary=summary, decisions=list(decisions.values()), tasks=audio_tasks,
                issues=all_review_issues, shared_term_issues=shared_issues, sampling=base["sampling"])
