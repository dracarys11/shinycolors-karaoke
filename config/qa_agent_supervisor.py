"""Small, deterministic routing and budget helpers for the existing QA Agent."""
from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import hashlib
import json
import math
from pathlib import Path
import re
import unicodedata
from typing import Any


TASK_STATES = {
    "EVIDENCE_READY",
    "NEEDS_ACOUSTIC_REMEDY",
    "NEEDS_SEMANTIC_REVIEW",
    "READY_FOR_HUMAN",
    "BLOCKED_AUTHORIZATION",
    "FAILED_ISOLATED",
}

REMEDY_COVERAGE_STATUSES = {
    "RESOLVED",
    "EDITORIAL_OMISSION",
    "EVIDENCE_INSUFFICIENT",
    "SUSPECTED_MISSED_UTTERANCE",
    "HUMAN_ADJUDICATION",
}

MIN_REMEDY_SCOPE_SIMILARITY = 0.80

SOURCE_ROLES = {
    "fw": "local_acoustic_asr_fine_timing",
    "qwen": "local_acoustic_asr_coarse_chunks",
    "scribe": "optional_external_independent_acoustic_asr",
    "parakeet": "local_targeted_acoustic_remedy",
    "agy_audio": "external_audio_transcription_only",
    "agy_audio_low": "external_fast_ja_low_untimed_candidate",
    "agy_audio_low_partial": "external_fast_ja_low_early_partial_candidate",
    "agy_audio_medium": "external_fast_ja_medium_untimed_candidate",
    "agy_audio_high": "external_fast_ja_high_untimed_candidate_on_demand",
    "agy_text": "external_text_semantics_translation_only",
    "gold_memory": "historical_human_style_and_edit_examples_not_audio_truth",
}


def post_remedy_policy_sha256() -> str:
    """Bind completed-run reuse to this gate and its local coverage helpers."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def evidence_fingerprint(evidence: dict) -> str:
    return canonical_hash(evidence)


def decision_cache_key(*, audio_sha256: str, source_id: str, start_ms: int, end_ms: int,
                       provider: str, model: str, prompt_sha256: str, schema_sha256: str,
                       evidence: dict) -> str:
    """Bind a reusable decision to the full input, exact provider and contract."""
    return canonical_hash({
        "audio_sha256": audio_sha256,
        "source_id": source_id,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "provider": provider,
        "model": model,
        "prompt_sha256": prompt_sha256,
        "schema_sha256": schema_sha256,
        "evidence_sha256": evidence_fingerprint(evidence),
    })


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def plan_task(task: dict, *, provider_authorized: bool,
              audio_remedy_authorized: bool = False,
              text_stage: str = "in_run_semantic_audit") -> dict:
    """Choose the next layer using the evidence already attached to a cue.

    A bilingual candidate is ready for a human even if it remains uncertain.
    We do not call a text model merely to restate or retranslate it. If only
    acoustic evidence exists, text work is needed for translation. If evidence
    is absent, seek acoustic evidence before asking a text model to guess.

    text_stage selects which gate applies to missing bilingual text:
      - 'in_run_semantic_audit' (legacy): the per-event semantic audit runs in
        this process, so provider_authorized (subtitle_semantic_audit) gates it;
      - 'deferred_editorial' (AI-First): no text model runs in this stage at
        all; translation is deferred to the separately authorized Editorial
        stage (purpose subtitle_editorial), which enforces its own scope at its
        own call boundary. Blocking here would misapply the semantic-audit
        purpose to a stage that never makes such a call.
    """
    evidence = task.get("evidence") or {}
    candidate = task.get("candidate") or {}
    ja = candidate.get("ja", task.get("ja", ""))
    zh = candidate.get("zh", task.get("zh", ""))
    # 'remedy' is the executed local Parakeet remedy text (run_qa_agent writes
    # evidence['remedy'] then replans); without it here, a successful remedy
    # would loop straight back to NEEDS_ACOUSTIC_REMEDY and reach the human
    # queue un-translated. Each Fast-JA tier is stored independently so the
    # main Agent can compare candidates without joining text at a chunk seam.
    has_audio_evidence = any(_nonempty(evidence.get(k)) for k in (
        "fw", "qwen", "scribe", "remedy", "agy_audio", "agy_audio_low", "agy_audio_low_partial",
        "agy_audio_medium", "agy_audio_high"))
    has_bilingual = _nonempty(ja) and _nonempty(zh)
    if has_bilingual:
        return {"state": "READY_FOR_HUMAN", "next_action": "human_review",
                "reason": "已有日中候选；停止新增模型调用并交人工审核。"}
    if not has_audio_evidence:
        if task.get("review_only"):
            return {"state": "READY_FOR_HUMAN", "next_action": "human_coverage_check",
                    "reason": "这是覆盖巡检区间且当前没有文本证据；交人工核听，不让文本模型猜测对白。"}
        if task.get("requested_audio_provider") == "agy_audio" and not audio_remedy_authorized:
            return {"state": "BLOCKED_AUTHORIZATION", "next_action": "stop",
                    "reason": "音频外发没有该来源/哈希/范围的精确授权。"}
        return {"state": "NEEDS_ACOUSTIC_REMEDY", "next_action": "parakeet_or_authorized_agy_audio",
                "reason": "没有可用声学候选，文本推理不能补造台词。"}
    if text_stage == "deferred_editorial":
        return {"state": "NEEDS_SEMANTIC_REVIEW", "next_action": "defer_to_editorial_stage",
                "reason": "AI-First：日中整理/翻译后置到独立授权的 Editorial 阶段（subtitle_editorial purpose）；本阶段不发起文本模型调用。"}
    if not provider_authorized:
        return {"state": "BLOCKED_AUTHORIZATION", "next_action": "stop",
                "reason": "日中整理/翻译需要文本外发，但当前范围未获对应服务授权。"}
    return {"state": "NEEDS_SEMANTIC_REVIEW", "next_action": "translate_or_resolve_text",
            "reason": "有声学候选但缺少双语稿；语义模型只处理已提供的文本证据。"}


def state_after_decision(decision: dict | None, *, failed: bool = False,
                         blocked_authorization: bool = False) -> str:
    if failed:
        return "FAILED_ISOLATED"
    if blocked_authorization:
        return "BLOCKED_AUTHORIZATION"
    if decision and decision.get("action") in {"local_retry", "agy_retry"}:
        return "NEEDS_ACOUSTIC_REMEDY"
    if decision:
        return "READY_FOR_HUMAN"


def _coverage_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).lower()
    value = "".join(chr(ord(char) - 96) if "ァ" <= char <= "ヶ" else char for char in value)
    return "".join(char for char in value if not char.isspace() and unicodedata.category(char)[0] not in "PSZC")


def _longest_common_run(left: str, right: str) -> int:
    a, b = _coverage_text(left), _coverage_text(right)
    return max((block.size for block in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()),
               default=0)


def _meaningful_overlap(left: str, right: str) -> bool:
    a, b = _coverage_text(left), _coverage_text(right)
    shortest = min(len(a), len(b))
    if shortest < 3:
        return False
    required = min(4, max(3, math.ceil(shortest * 0.5)))
    return _longest_common_run(a, b) >= required


def _scope_present(phrase: str, text: str) -> bool:
    # Exact short responses (e.g. うん) remain evidence even though they are
    # too short to serve as a fuzzy context anchor.
    normalized = _coverage_text(phrase)
    return bool(normalized) and (normalized in _coverage_text(text) or _meaningful_overlap(phrase, text))


def _best_span_similarity(left: str, right: str) -> float:
    a, b = _coverage_text(left), _coverage_text(right)
    if not a or not b:
        return 0.0
    if len(a) <= len(b):
        return max(difflib.SequenceMatcher(None, a, b[index:index + len(a)], autojunk=False).ratio()
                   for index in range(len(b) - len(a) + 1))
    return max(difflib.SequenceMatcher(None, b, a[index:index + len(b)], autojunk=False).ratio()
               for index in range(len(a) - len(b) + 1))


def audit_post_remedy_coverage(initial_decision: dict, final_decision: dict, *,
                               final_evidence: dict, source_precision: dict,
                               remedy_status: str, task_range: tuple[int, int] | None = None,
                               remedy_range: tuple[int, int] | None = None) -> dict:
    """Check that every explicitly scoped dispute has usable post-remedy evidence.

    This is a fail-closed handoff check, not a truth selector. It only applies
    when the first decision requested acoustic remediation. A model's claim of
    resolution must cite the complete new acoustic result for this exact cue,
    retain a short lexical anchor to the scoped cue, and preserve that result
    in the delivered text. A context crop without quote-level timing cannot
    locate a matching phrase inside the cue and stays pending human review.
    Corrected wording need not reach 0.80 similarity with the old ASR error.
    Editorial omissions can pass
    automatically only when the phrase came from a coarse chunk and no
    time-specific/fine source supports it.
    """
    if (initial_decision or {}).get("action") not in {"local_retry", "agy_retry"}:
        return {"status": "NOT_APPLICABLE", "requires_human": False, "items": [], "reasons": []}

    scope = (initial_decision or {}).get("remedy_scope") or []
    if remedy_status != "EXECUTED":
        return {"status": "EVIDENCE_INSUFFICIENT", "requires_human": True, "items": [],
                "reasons": ["The requested remedy did not complete; the original dispute remains open."]}
    if (not isinstance(task_range, (tuple, list)) or len(task_range) != 2
            or not isinstance(remedy_range, (tuple, list)) or len(remedy_range) != 2
            or not all(isinstance(value, int) and not isinstance(value, bool)
                       for value in (*task_range, *remedy_range))
            or task_range[1] <= task_range[0] or remedy_range[1] <= remedy_range[0]):
        return {"status": "EVIDENCE_INSUFFICIENT", "requires_human": True, "items": [],
                "reasons": ["The remedy and disputed cue lack valid absolute time ranges."]}
    if remedy_range[0] > task_range[0] or remedy_range[1] < task_range[1]:
        return {"status": "EVIDENCE_INSUFFICIENT", "requires_human": True, "items": [],
                "reasons": ["The remedy clip does not cover the complete disputed cue interval."]}
    if not scope:
        return {"status": "HUMAN_ADJUDICATION", "requires_human": True, "items": [],
                "reasons": ["The retry decision did not preserve an explicit dispute scope."]}

    coverage = (final_decision or {}).get("remedy_coverage")
    if not isinstance(coverage, list) or len(coverage) != len(scope):
        return {"status": "HUMAN_ADJUDICATION", "requires_human": True, "items": [],
                "reasons": ["The final audit did not account for every scoped dispute."]}

    findings = []
    results = []
    used = set()
    for scoped in scope:
        source, phrase = scoped.get("source"), scoped.get("quote", "")
        key = (source, phrase)
        match = next((item for item in coverage if (item.get("source"), item.get("quote")) == key
                      and key not in used), None)
        if match is None:
            findings.append("A scoped source phrase is missing from the final coverage record.")
            results.append({"source": source, "quote": phrase, "status": "HUMAN_ADJUDICATION"})
            continue
        used.add(key)
        status = match.get("status")
        supports = match.get("evidence") if isinstance(match.get("evidence"), list) else []
        explanation = match.get("explanation", "")
        source_supports = [item for item in supports
                           if item.get("source") in final_evidence
                           and isinstance(item.get("quote"), str)
                           and item["quote"] and item["quote"] in str(final_evidence.get(item.get("source"), ""))]

        if status == "RESOLVED":
            new_acoustic = [item for item in source_supports if item.get("source") in {"remedy", "agy_audio"}]
            # Current remedies have chunk-level/untimed text, not quote-level
            # alignment. Covering the cue with a wider crop cannot prove that
            # a cited repeated phrase belongs to the cue rather than a neighbour.
            # Do not let a short shared prefix or fuzzy number/name match close
            # the dispute: preserve the complete new cue transcript instead.
            cue_local = tuple(remedy_range) == tuple(task_range)
            delivered = _coverage_text(final_decision.get("ja", ""))
            supported = cue_local and any(
                _meaningful_overlap(phrase, item["quote"])
                and bool(delivered)
                and _coverage_text(item["quote"]) == delivered
                and _coverage_text(str(final_evidence[item["source"]])) == delivered
                for item in new_acoustic)
            if not explanation or not supported:
                findings.append("A dispute lacks a complete, cue-local new acoustic transcript matching the delivered text; context-only or partial/fuzzy support requires human review.")
                precision = set(source_precision.get(source) or [])
                fine_scope = bool(precision & {"model_word_estimate", "model_word_context", "fine_timing"})
                phrase_in_source = (_best_span_similarity(phrase, str(final_evidence.get(source, "")))
                                    >= MIN_REMEDY_SCOPE_SIMILARITY)
                phrase_in_final = (_best_span_similarity(phrase, final_decision.get("ja", ""))
                                   >= MIN_REMEDY_SCOPE_SIMILARITY)
                unresolved_status = ("SUSPECTED_MISSED_UTTERANCE" if fine_scope and phrase_in_source
                                     and not phrase_in_final else "EVIDENCE_INSUFFICIENT")
                results.append({"source": source, "quote": phrase, "status": unresolved_status})
                continue
            results.append({"source": source, "quote": phrase, "status": "RESOLVED"})
        elif status == "EDITORIAL_OMISSION":
            precision = set(source_precision.get(source) or [])
            coarse_only = bool(precision & {"coarse_input_chunk", "coarse_whole_chunk", "coarse_chunk"}) \
                and not bool(precision & {"model_word_estimate", "model_word_context", "fine_timing"})
            supported_by_fine_source = any(
                source_name in {"fw", "scribe", "remedy", "agy_audio"}
                and _scope_present(phrase, text)
                for source_name, text in final_evidence.items() if isinstance(text, str) and text
            )
            still_in_candidate = _scope_present(phrase, final_decision.get("ja", ""))
            if not explanation or not coarse_only or supported_by_fine_source or still_in_candidate:
                findings.append("The omitted phrase is not proven to be an out-of-scope coarse-chunk neighbour.")
                results.append({"source": source, "quote": phrase, "status": "HUMAN_ADJUDICATION"})
                continue
            results.append({"source": source, "quote": phrase, "status": "EDITORIAL_OMISSION"})
        else:
            label = status if status in REMEDY_COVERAGE_STATUSES else "HUMAN_ADJUDICATION"
            findings.append(match.get("explanation") or f"Dispute remains {label.lower()}.")
            results.append({"source": source, "quote": phrase, "status": label})

    unresolved = [item for item in results if item["status"] not in {"RESOLVED", "EDITORIAL_OMISSION"}]
    if unresolved:
        if any(item["status"] == "SUSPECTED_MISSED_UTTERANCE" for item in unresolved):
            overall = "SUSPECTED_MISSED_UTTERANCE"
        elif any(item["status"] == "EVIDENCE_INSUFFICIENT" for item in unresolved):
            overall = "EVIDENCE_INSUFFICIENT"
        else:
            overall = "HUMAN_ADJUDICATION"
    elif any(item["status"] == "EDITORIAL_OMISSION" for item in results):
        overall = "EXPLAINED_EDITORIAL_OMISSION"
    else:
        overall = "RESOLVED"
    return {"status": overall, "requires_human": bool(unresolved), "items": results, "reasons": findings}
    return "FAILED_ISOLATED"


def apply_post_remedy_coverage_gate(initial_decision: dict, final_decision: dict, *,
                                    final_evidence: dict, source_precision: dict,
                                    remedy_status: str, task_range: tuple[int, int] | None = None,
                                    remedy_range: tuple[int, int] | None = None) -> tuple[dict, dict, dict | None]:
    """Apply the coverage audit to final routing and return its queue flag.

    This pure handoff lets saved decisions replay through the same routing
    behavior as production, without another model call.
    """
    audit = audit_post_remedy_coverage(
        initial_decision, final_decision, final_evidence=final_evidence,
        source_precision=source_precision, remedy_status=remedy_status,
        task_range=task_range, remedy_range=remedy_range)
    decision = dict(final_decision)
    if not audit["requires_human"]:
        return decision, audit, None

    decision["action"] = "human"
    decision["risk"] = "high"
    reason = str(decision.get("reason") or "").rstrip()
    decision["reason"] = (reason + "；补救后证据覆盖门未能关闭初审争议，转人工："
                          + " ".join(audit["reasons"])).lstrip("；")
    flag = dict(code="post_remedy_evidence_coverage", confidence="high",
                detail=audit["status"] + ": " + " ".join(audit["reasons"]),
                check="human_resolve_original_remedy_scope")
    return decision, audit, flag


def mandatory_review_required(decision: dict, *, boundary_truncated: bool = False,
                              review_only: bool = False, flags: list[dict] | None = None,
                              has_substantive_seam: bool = False,
                              issue_lifecycle: dict | None = None) -> bool:
    """Use a complete, candidate-bound issue lifecycle after Editorial.

    Legacy callers retain their original conservative queue rule. A lifecycle is
    produced by scoped triage, not by a provider consensus or raw risk label.
    Structural inputs remain hard gates even with a valid lifecycle.
    """
    queue_flags = [flag for flag in (flags or []) if flag.get("confidence") != "low"]
    if issue_lifecycle is not None:
        state = issue_lifecycle
        valid = (state.get("schema") == "scoped-risk-lifecycle-v1"
                 and state.get("complete") is True
                 and state.get("candidate_sha256") == canonical_hash(dict(ja=decision.get("ja"), zh=decision.get("zh")))
                 and isinstance(state.get("issues"), list)
                 and isinstance(state.get("resolved_issues"), list)
                 and state.get("open_issue_ids") == [i.get("issue_id") for i in state["issues"]])
        if valid:
            closed = state["resolved_issues"]
            # Historical risk/action is not a permanent gate once the complete,
            # candidate-bound lifecycle has rebuilt current issues. A prior
            # mandatory event without a concrete closure is represented by the
            # core as an open LEGACY_RISK_UNRESOLVED issue. Any claimed machine
            # closure must still carry its auditable support.
            if closed and not all(i.get("status") == "RESOLVED_BY_MACHINE"
                                  and i.get("supporting_evidence") for i in closed):
                return True
            if state.get("historical_mandatory") and not state["issues"] and not closed:
                return True
            return (bool(state["issues"]) or boundary_truncated or review_only
                    or bool(queue_flags) or bool(has_substantive_seam))
        return True  # malformed or unsupported lifecycle cannot clear risk
    return (decision.get("action") != "accept" or decision.get("risk") == "high"
            or boundary_truncated or review_only or bool(queue_flags) or bool(has_substantive_seam))


def estimate_tokens(text: str) -> int:
    """Conservative preflight estimate; receipt usage remains the actual record."""
    return max(1, math.ceil(len(text.encode("utf-8")) / 3.2))


def recorded_tokens(value: Any) -> int | None:
    """Extract token counts from common CLI receipt shapes, if available."""
    totals, inputs, outputs = [], [], []
    def walk(obj):
        if isinstance(obj, dict):
            for key, child in obj.items():
                if key in {"total_tokens", "totalTokenCount", "total_token_count"} and isinstance(child, (int, float)):
                    totals.append(int(child))
                elif key in {"input_tokens", "promptTokenCount", "prompt_tokens"} and isinstance(child, (int, float)):
                    inputs.append(int(child))
                elif key in {"output_tokens", "candidatesTokenCount", "completion_tokens"} and isinstance(child, (int, float)):
                    outputs.append(int(child))
                else:
                    walk(child)
        elif isinstance(obj, list):
            for child in obj:
                walk(child)
    walk(value)
    if totals:
        return max(totals)
    if inputs or outputs:
        return max(inputs or [0]) + max(outputs or [0])
    return None


@dataclass
class CallBudget:
    max_requests: int = 24
    max_estimated_tokens: int = 800_000
    max_remedies_per_task: int = 1
    request_timeout_s: int = 480
    requests_used: int = 0
    estimated_tokens_reserved: int = 0
    actual_tokens_recorded: int = 0
    unreported_usage_requests: int = 0
    remedies_by_task: dict[str, int] = field(default_factory=dict)

    def reserve_request(self, estimated_tokens: int, request_slots: int = 1) -> tuple[bool, str]:
        if request_slots < 1 or self.requests_used + request_slots > self.max_requests:
            return False, "external request count budget exhausted"
        token_base=max(self.estimated_tokens_reserved,self.actual_tokens_recorded)
        if estimated_tokens < 1 or token_base + estimated_tokens > self.max_estimated_tokens:
            return False, "estimated token budget exhausted"
        self.requests_used += request_slots
        self.estimated_tokens_reserved += estimated_tokens
        return True, "reserved"

    def record_usage(self, usage: Any) -> None:
        count = recorded_tokens(usage)
        if count is None:
            self.unreported_usage_requests += 1
        else:
            self.actual_tokens_recorded += count

    def allow_remedy(self, task_id: str) -> bool:
        used = self.remedies_by_task.get(task_id, 0)
        if used >= self.max_remedies_per_task:
            return False
        self.remedies_by_task[task_id] = used + 1
        return True

    def receipt(self) -> dict:
        return {
            "max_external_requests": self.max_requests,
            "external_requests_reserved": self.requests_used,
            "max_estimated_tokens": self.max_estimated_tokens,
            "estimated_tokens_reserved": self.estimated_tokens_reserved,
            "actual_tokens_recorded": self.actual_tokens_recorded,
            "usage_unreported_request_count": self.unreported_usage_requests,
            "max_remedies_per_task": self.max_remedies_per_task,
            "request_timeout_seconds": self.request_timeout_s,
        }


# --- Global remedy budget allocation (batch-wide, deterministic ordering) ---
#
# The previous flow consumed the remedy budget in task input order, so three
# early low-value retries could exhaust the batch before a 28-second degeneration
# span was ever considered. The helpers below collect EVERY eligible candidate
# first, score them from deterministic evidence (signals, flags, placeholder
# state, evidence scarcity), merge neighbours into shared listening windows and
# only then spend the budget. Model self-assessed confidence is never an input.

# Signals that justify NEW acoustic evidence for an event whose own audit
# decision did not request a retry (the Supervisor may still propose listening).
ACOUSTIC_GAP_SIGNALS = {
    'asr_repetition', 'vad_without_fine_text', 'negation_candidate_conflict',
    'voice_candidate_conflict', 'boilerplate_disagreement',
}
SIGNAL_REMEDY_WEIGHTS = {
    'negation_candidate_conflict': 40,
    'voice_candidate_conflict': 40,
    'boilerplate_disagreement': 35,
    'asr_repetition': 30,
    'vad_without_fine_text': 25,
    'cross_model_divergence': 12,
}
DECISION_RISK_WEIGHTS = {'high': 25, 'medium': 10, 'low': 0}
ROUTER_PRIORITY_WEIGHTS = {'P0': 10, 'P1': 5, 'P2': 0}
# Placeholder text the delivered candidate may collapse to when real dialogue
# is still unrecovered; the Supervisor proposes listening for such events.
_PLACEHOLDER_TOKENS = ('発言要確認', '内容待确认', '待校订', '待校訂')


def delivered_text_is_placeholder(text: Any) -> bool:
    """True when the delivered Japanese is empty or only placeholder markers."""
    if not isinstance(text, str) or not text.strip():
        return True
    stripped = re.sub(r'[［〝][^］〞]*[］〞]?', '', text)
    return not any(char for char in stripped
                   if char.isprintable() and not char.isspace()
                   and char not in '［］〝〞・')


def independent_acoustic_source_count(evidence: dict) -> int:
    keys = ('fw', 'qwen', 'scribe', 'remedy', 'agy_audio', 'agy_audio_low',
            'agy_audio_low_partial', 'agy_audio_medium', 'agy_audio_high')
    return sum(1 for key in keys if _nonempty(evidence.get(key)))


def remedy_candidate_score(task: dict, decision: dict | None, initial_flags: list | None) -> dict:
    """Deterministic priority components for one remedy candidate.

    Inputs are only observable evidence state: detector signals, initial
    content-risk flags, decision risk tier, placeholder collapse and how many
    independent acoustic sources exist. No model confidence is read.
    """
    components: dict[str, Any] = {}
    signal_bonus = 0
    for signal in task.get('signals') or []:
        weight = SIGNAL_REMEDY_WEIGHTS.get(signal.get('code'), 2)
        if signal.get('severity') == 'critical':
            weight += 10
        signal_bonus = max(signal_bonus, weight)
    if signal_bonus:
        components['signal'] = signal_bonus
    decision = decision or {}
    risk_bonus = DECISION_RISK_WEIGHTS.get(decision.get('risk'), 0)
    if risk_bonus:
        components['decision_risk'] = risk_bonus
    high_flags = [flag for flag in (initial_flags or []) if flag.get('confidence') == 'high']
    if high_flags:
        components['content_risk_flags'] = min(len(high_flags), 2) * 20
    if delivered_text_is_placeholder(decision.get('ja') or (task.get('candidate') or {}).get('ja')):
        components['placeholder_candidate'] = 20
    sources = independent_acoustic_source_count(task.get('evidence') or {})
    if sources < 2:
        components['missing_independent_sources'] = (2 - sources) * 8
    duration_s = max(0.0, ((task.get('end_ms') or 0) - (task.get('start_ms') or 0)) / 1000)
    duration_penalty = max(0.0, duration_s - 30.0) * 0.5
    if duration_penalty:
        components['duration_penalty_s'] = round(-duration_penalty, 3)
    score = sum(value for key, value in components.items()
                if key != 'duration_penalty_s') - duration_penalty
    if task.get('review_only'):
        # Coverage queries never become subtitles without a human, but their
        # VAD gaps are exactly where whole utterances hide; rank them like a
        # high VAD signal instead of zero.
        components['review_only_coverage'] = 20
        score += 20
    return {'score': round(score, 3), 'components': components}


def _task_range(task: dict) -> tuple[int, int]:
    return int(task['start_ms']), int(task['end_ms'])


def collect_remedy_candidates(tasks: list[dict], decisions_by_id: dict,
                              initial_flags_by_id: dict | None = None) -> list[dict]:
    """Collect the batch-wide remedy pool before any budget is spent.

    Origins:
      model_retry        the event's own audit decision requested acoustic retry;
      supervisor_proposed the decision deferred to human/accept, but deterministic
                         acoustic-gap signals plus a placeholder/empty delivered
                         text show the missing evidence is acoustic, not textual;
      no_evidence_bootstrap no acoustic evidence at all (pre-audit Parakeet).
    """
    flags_by_id = initial_flags_by_id or {}
    candidates = []
    for task in tasks:
        decision = decisions_by_id.get(task['id'])
        origin = None
        if (decision or {}).get('action') in {'local_retry', 'agy_retry'}:
            origin = 'model_retry'
        elif not any((task.get('evidence') or {}).values()):
            origin = 'no_evidence_bootstrap'
        else:
            gap_signals = [s for s in (task.get('signals') or [])
                           if s.get('code') in ACOUSTIC_GAP_SIGNALS or s.get('severity') == 'critical']
            if gap_signals:
                delivered = decision.get('ja') if decision else None
                if delivered is None:
                    delivered = (task.get('candidate') or {}).get('ja')
                if delivered_text_is_placeholder(delivered):
                    origin = 'supervisor_proposed'
        if origin is None:
            continue
        scored = remedy_candidate_score(task, decision, flags_by_id.get(task['id']))
        candidates.append(dict(event_id=task['id'], origin=origin, decision=decision,
                               score=scored['score'], score_components=scored['components'],
                               task_signals=[dict(code=s.get('code'), severity=s.get('severity'))
                                             for s in (task.get('signals') or [])],
                               start_ms=task['start_ms'], end_ms=task['end_ms']))
    return candidates


def plan_remedy_windows(candidates: list[dict], *, batch_start: int, batch_end: int,
                        context_ms: int = 5000, merge_gap_ms: int = 2000,
                        max_clip_ms: int = 45000, max_windows: int = 3) -> dict:
    """Merge candidates into shared listening windows and rank globally.

    Deterministic: candidates are first grouped and ranked on their raw dispute
    boundaries. Only windows selected within budget receive context padding;
    unselected (deferred) windows never crowd out or truncate selected context.
    """
    def clip(value, low, high):
        return max(low, min(high, value))

    if not candidates:
        return dict(batch_start_ms=batch_start, batch_end_ms=batch_end,
                    context_ms=context_ms, merge_gap_ms=merge_gap_ms,
                    max_clip_ms=max_clip_ms, max_windows=max_windows,
                    windows=[], selected_window_ids=[], event_disposition={})

    raw_sorted = sorted(candidates, key=lambda c: (_task_range(c)[0], _task_range(c)[1], c['event_id']))
    groups: list[list[dict]] = []
    for c in raw_sorted:
        c_start, c_end = _task_range(c)
        if groups:
            prev_group = groups[-1]
            prev_end = max(_task_range(m)[1] for m in prev_group)
            if c_start - prev_end <= merge_gap_ms:
                prev_group.append(c)
                continue
        groups.append([c])

    windows = []
    for index, group in enumerate(groups, 1):
        members = group
        scores = [m['score'] for m in members]
        window_score = max(scores) + 0.5 * (sum(scores) - max(scores))
        base_start = min(_task_range(m)[0] for m in members)
        base_end = max(_task_range(m)[1] for m in members)
        windows.append(dict(window_id=f'RW{index:02}',
                            base_start_ms=base_start,
                            base_end_ms=base_end,
                            start_ms=base_start,
                            end_ms=base_end,
                            event_ids=sorted(m['event_id'] for m in members),
                            members=members, score=round(window_score, 3),
                            origin='deterministic'))

    windows.sort(key=lambda window: (-window['score'], window['base_start_ms'],
                                     tuple(window['event_ids'])))
    selected = windows[:max_windows] if max_windows > 0 else []
    deferred = windows[max_windows:] if max_windows > 0 else windows
    for rank, window in enumerate(selected, 1):
        window['budget_decision'] = 'selected'
        window['rank'] = rank
    for rank, window in enumerate(deferred, len(selected) + 1):
        window['budget_decision'] = 'deferred_over_budget'
        window['rank'] = rank

    # Expand context padding ONLY for selected windows
    selected_chrono = sorted(selected, key=lambda w: (w['base_start_ms'], w['base_end_ms']))
    for w in selected_chrono:
        span = w['base_end_ms'] - w['base_start_ms']
        ctx = context_ms
        if span + 2 * ctx > max_clip_ms:
            ctx = max(0, (max_clip_ms - span) // 2)
        w['start_ms'] = clip(w['base_start_ms'] - ctx, batch_start, batch_end)
        w['end_ms'] = clip(w['base_end_ms'] + ctx, batch_start, batch_end)

    # Resolve context overlap between adjacent selected windows
    for i in range(len(selected_chrono) - 1):
        w1 = selected_chrono[i]
        w2 = selected_chrono[i + 1]
        if w1['end_ms'] > w2['start_ms']:
            if w1['base_end_ms'] <= w2['base_start_ms']:
                mid = (w1['base_end_ms'] + w2['base_start_ms']) // 2
                w1['end_ms'] = max(w1['base_end_ms'], min(w1['end_ms'], mid))
                w2['start_ms'] = min(w2['base_start_ms'], max(w2['start_ms'], mid))
            else:
                w1['end_ms'] = max(w1['base_end_ms'], w1['end_ms'])
                w2['start_ms'] = max(w1['end_ms'], w2['base_start_ms'])

    by_event = {}
    for window in selected:
        for event_id in window['event_ids']:
            by_event[event_id] = dict(selected=True, window_id=window['window_id'],
                                      reason='selected in globally ranked window '
                                             f'{window["window_id"]} (rank {window["rank"]})')
    for window in deferred:
        for event_id in window['event_ids']:
            by_event[event_id] = dict(selected=False, window_id=window['window_id'],
                                      reason=f'window {window["window_id"]} ranked {window["rank"]} '
                                             f'below the budget cutoff (score {window["score"]})')
    return dict(batch_start_ms=batch_start, batch_end_ms=batch_end,
                context_ms=context_ms, merge_gap_ms=merge_gap_ms,
                max_clip_ms=max_clip_ms, max_windows=max_windows,
                windows=windows, selected_window_ids=[w['window_id'] for w in selected],
                event_disposition=by_event)


ROUTING_PLAN_SCHEMAS = {'m2-supervisor-routing-plan-v1', 'm2-supervisor-routing-plan-v2'}
ROUTING_ACTIONS = {'request_agy_audio', 'human_review_no_auto_audio', 'text_only',
                   'spot_check', 'reuse_existing'}
ROUTING_PRIORITIES = {'P0', 'P1', 'P2'}


def validate_routing_plan(plan: Any, *, batch_event_ids: set[str], batch_start: int,
                          batch_end: int, audio_sha256: str, source_id: str) -> dict:
    """Strictly validate a model (or saved/replayed) routing plan; fail closed.

    Returns a normalized plan. Any structural problem raises ValueError so the
    caller can fall back to the deterministic ranking with the error recorded.
    """
    if not isinstance(plan, dict):
        raise ValueError('routing plan is not an object')
    if plan.get('schema') not in ROUTING_PLAN_SCHEMAS:
        raise ValueError('unknown routing plan schema: ' + str(plan.get('schema')))
    if plan.get('source_id') != source_id or plan.get('input_audio_sha256') != audio_sha256:
        raise ValueError('routing plan is bound to a different source/audio identity')
    if plan.get('audio_verified') is not False or plan.get('human_accepted') is not False:
        raise ValueError('routing plan may not claim acoustic verification or human acceptance')
    routes = plan.get('event_routes')
    if not isinstance(routes, list):
        raise ValueError('routing plan has no event_routes list')
    seen: set[str] = set()
    normalized_routes = []
    for route in routes:
        if not isinstance(route, dict) or route.get('event_id') not in batch_event_ids:
            raise ValueError('routing route references an event outside this batch')
        if route['event_id'] in seen:
            raise ValueError('routing route duplicates event ' + route['event_id'])
        seen.add(route['event_id'])
        if route.get('action') not in ROUTING_ACTIONS or route.get('priority') not in ROUTING_PRIORITIES:
            raise ValueError('routing route has invalid action/priority')
        normalized_routes.append(dict(event_id=route['event_id'], action=route['action'],
                                      priority=route['priority'],
                                      risk_type=route.get('risk_type'),
                                      acoustic_evidence_needed=route.get('acoustic_evidence_needed'),
                                      supporting_evidence_refs=route.get('supporting_evidence_refs') or [],
                                      reason=route.get('reason', ''),
                                      unresolved_reason=route.get('unresolved_reason')))
    if seen != batch_event_ids:
        missing = sorted(batch_event_ids - seen)
        raise ValueError(f'routing plan missing {len(missing)} event(s): {missing[:5]}')
    route_by_id = {r['event_id']: r for r in normalized_routes}
    windows = plan.get('audio_windows')
    if not isinstance(windows, list):
        raise ValueError('routing plan has no audio_windows list')
    normalized_windows = []
    claimed: list[tuple[int, int]] = []
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError('routing window is not an object')
        event_ids = window.get('event_ids')
        if (not isinstance(event_ids, list) or not event_ids
                or not set(event_ids) <= batch_event_ids):
            raise ValueError('routing window references events outside this batch')
        is_within_budget = window.get('budget_status') in {'within_top3', 'within_budget'}
        for eid in event_ids:
            route_act = route_by_id[eid]['action']
            if is_within_budget and route_act != 'request_agy_audio':
                raise ValueError(
                    f'routing window {window.get("window_id")} ({window.get("budget_status")}) contains '
                    f'event {eid} with non-request action: {route_act}'
                )
            if not is_within_budget and route_act not in {'request_agy_audio', 'human_review_no_auto_audio'}:
                raise ValueError(
                    f'routing window {window.get("window_id")} ({window.get("budget_status")}) contains '
                    f'event {eid} with invalid action for audio window: {route_act}'
                )
        start, end = window.get('listen_start_ms'), window.get('listen_end_ms')
        if (not isinstance(start, int) or not isinstance(end, int) or not batch_start <= start < end <= batch_end):
            raise ValueError('routing window listen range is outside the batch audio range')
        if window.get('budget_status') not in {'within_top3', 'within_budget', 'deferred_over_budget'}:
            raise ValueError('routing window has invalid budget_status')
        rank = window.get('rank')
        if isinstance(rank, int):
            if rank <= 3 and window.get('budget_status') == 'deferred_over_budget':
                raise ValueError(f'routing window {window.get("window_id")} budget conflict: rank {rank} <= 3 but deferred_over_budget')
            if rank > 3 and window.get('budget_status') in {'within_top3', 'within_budget'}:
                raise ValueError(f'routing window {window.get("window_id")} budget conflict: rank {rank} > 3 but {window.get("budget_status")}')
        normalized_windows.append(dict(window_id=window.get('window_id'),
                                       rank=window.get('rank'), budget_status=window['budget_status'],
                                       event_ids=list(event_ids), listen_start_ms=start, listen_end_ms=end,
                                       seam_item_ids=window.get('seam_item_ids') or [],
                                       question_to_resolve=window.get('question_to_resolve', ''),
                                       expected_value=window.get('expected_value', ''),
                                       reason=window.get('reason', '')))
        claimed.append((start, end))
    claimed.sort()
    for (_, earlier_end), (later_start, _) in zip(claimed, claimed[1:]):
        if later_start < earlier_end:
            raise ValueError('routing windows overlap; each AGY listen must stay disjoint')
    return dict(schema=plan['schema'], summary=plan.get('summary', ''),
                event_routes=normalized_routes, audio_windows=normalized_windows,
                max_window_choice_reason=plan.get('max_three_window_choice_reason', ''))


def apply_routing_plan(pool_candidates: list[dict], tasks_by_id: dict, routing: dict,
                       *, batch_start: int, batch_end: int, context_ms: int,
                       merge_gap_ms: int, max_clip_ms: int, max_windows: int,
                       router_additions_limit: int) -> dict:
    """Fold a validated routing plan into the deterministic global plan.

    The router may compose listening windows, extend the pool with events it
    flags request_agy_audio (bounded by router_additions_limit) and order its
    own budget; the deterministic score still ranks every window, so router
    additions can never crowd out signal-bearing events.
    """
    pool_ids = {candidate['event_id'] for candidate in pool_candidates}
    addition_candidates = []
    priority_order = {'P0': 0, 'P1': 1, 'P2': 2}
    routes_by_id = {r['event_id']: r for r in routing.get('event_routes', [])}
    for route in routing.get('event_routes', []):
        event_id = route['event_id']
        if event_id in pool_ids or route.get('action') != 'request_agy_audio':
            continue
        task = tasks_by_id[event_id]
        scored = remedy_candidate_score(task, None, [])
        priority = route.get('priority', 'P2')
        p_weight = ROUTER_PRIORITY_WEIGHTS.get(priority, 0)
        total_score = scored['score'] + p_weight
        addition_candidates.append(dict(
            event_id=event_id, origin='routed',
            route_action=route.get('action'),
            decision=route.get('decision'), score=scored['score'],
            total_score=total_score,
            score_components=scored['components'],
            task_signals=[dict(code=s.get('code'), severity=s.get('severity'))
                          for s in (task.get('signals') or [])],
            start_ms=task['start_ms'], end_ms=task['end_ms'],
            router_priority=priority,
        ))
    addition_candidates.sort(key=lambda item: (
        priority_order.get(item['router_priority'], 3),
        -item['total_score'],
        item['start_ms'],
        item['end_ms'],
        item['event_id'],
    ))
    selected_additions = addition_candidates[:router_additions_limit]
    additions = {item['event_id']: item for item in selected_additions}
    candidates = list(pool_candidates) + list(additions.values())
    for candidate in candidates:
        eid = candidate['event_id']
        if eid in additions:
            candidate['score'] = candidate['score'] + ROUTER_PRIORITY_WEIGHTS.get(
                additions[eid].get('router_priority', 'P2'), 0)
        if eid in routes_by_id:
            candidate['route_action'] = routes_by_id[eid].get('action')
            candidate['router_priority'] = routes_by_id[eid].get('priority')
    base = plan_remedy_windows(candidates, batch_start=batch_start, batch_end=batch_end,
                               context_ms=context_ms, merge_gap_ms=merge_gap_ms,
                               max_clip_ms=max_clip_ms, max_windows=max_windows)

    # Standardize listening ranges and track every router window W01-W04
    router_windows = []
    for window in routing.get('audio_windows', []):
        wid = window['window_id']
        wevents = set(window['event_ids'])
        exact_match = next((w for w in base['windows'] if set(w['event_ids']) == wevents), None)
        partial_match = next((w for w in base['windows'] if set(w['event_ids']) & wevents), None) if not exact_match else None
        match = exact_match or partial_match
        listen_start = window['listen_start_ms']
        listen_end = window['listen_end_ms']

        if exact_match:
            plan_status = 'MATCHED_EXECUTABLE' if exact_match['budget_decision'] == 'selected' else 'MATCHED_DEFERRED_BUDGET'
            matched_wid = exact_match['window_id']
            if exact_match['budget_decision'] == 'selected':
                std_start = exact_match['start_ms']
                std_end = exact_match['end_ms']
                if listen_start <= exact_match['base_start_ms'] and listen_end >= exact_match['base_end_ms'] \
                        and (listen_end - listen_start <= max_clip_ms):
                    std_start = min(std_start, listen_start)
                    std_end = max(std_end, listen_end)
                std_start = max(batch_start, min(batch_end, std_start))
                std_end = max(batch_start, min(batch_end, std_end))
                if std_end - std_start > max_clip_ms:
                    std_end = std_start + max_clip_ms
                exact_match['start_ms'] = std_start
                exact_match['end_ms'] = std_end
                listen_start = std_start
                listen_end = std_end
        elif partial_match:
            matched_wid = partial_match['window_id']
            plan_status = f"RESTRUCTURED_BY_PLANNER (partial in {matched_wid})"
        elif window.get('budget_status') == 'deferred_over_budget':
            matched_wid = None
            plan_status = 'DEFERRED_OVER_BUDGET'
        else:
            matched_wid = None
            plan_status = 'DEFERRED_ADDITIONS_LIMIT_OR_UNMATCHED'

        entry = dict(source='routing_plan', window_id=wid,
                     event_ids=window['event_ids'], listen_start_ms=listen_start,
                     listen_end_ms=listen_end,
                     budget_status=window['budget_status'],
                     execution_status=plan_status,
                     matched_planner_window=matched_wid,
                     question_to_resolve=window.get('question_to_resolve', ''),
                     expected_value=window.get('expected_value', ''))
        router_windows.append(entry)

    # Dispositions for EVERY event routed in the plan (P0-B)
    event_disposition = {}
    for route in routing.get('event_routes', []):
        eid = route['event_id']
        action = route.get('action')
        priority = route.get('priority', 'P2')
        if action == 'request_agy_audio':
            containing = next((w for w in base['windows'] if eid in w['event_ids']), None)
            if containing:
                if containing['budget_decision'] == 'selected':
                    event_disposition[eid] = {
                        'disposition': 'SELECTED_AGY_AUDIO',
                        'window_id': containing['window_id'],
                        'status': 'within_budget',
                        'priority': priority,
                        'reason': f"Selected in listening window {containing['window_id']} (rank {containing['rank']})"
                    }
                else:
                    event_disposition[eid] = {
                        'disposition': 'DEFERRED_HUMAN',
                        'window_id': containing['window_id'],
                        'status': 'deferred_over_budget',
                        'priority': priority,
                        'reason': f"Window {containing['window_id']} deferred over budget (rank {containing['rank']})"
                    }
            else:
                event_disposition[eid] = {
                    'disposition': 'DEFERRED_HUMAN',
                    'window_id': None,
                    'status': 'deferred_additions_limit',
                    'priority': priority,
                    'reason': f"Acoustic request dropped due to additions limit ({router_additions_limit}); escalated to mandatory human review"
                }
        elif action == 'human_review_no_auto_audio':
            event_disposition[eid] = {
                'disposition': 'DEFERRED_HUMAN',
                'window_id': None,
                'status': 'human_review_routed',
                'priority': priority,
                'reason': route.get('reason', 'Routed directly to human review')
            }
        elif action == 'spot_check':
            event_disposition[eid] = {
                'disposition': 'ELIGIBLE_FOR_SPOT_CHECK',
                'window_id': None,
                'status': 'spot_check',
                'priority': priority,
                'reason': route.get('reason', 'Routed to spot-check pool')
            }
        else:
            event_disposition[eid] = {
                'disposition': action.upper(),
                'window_id': None,
                'status': action,
                'priority': priority,
                'reason': route.get('reason', '')
            }

    base['event_disposition'] = event_disposition
    base['routing'] = dict(
        summary=routing.get('summary', ''),
        router_windows=router_windows,
        pool_additions=sorted(additions),
        pool_addition_count=len(additions),
        acoustic_requests_summary=dict(
            total_requested=sum(1 for r in routing.get('event_routes', []) if r.get('action') == 'request_agy_audio'),
            selected_agy_audio=sum(1 for d in event_disposition.values() if d.get('disposition') == 'SELECTED_AGY_AUDIO'),
            deferred_human=sum(1 for d in event_disposition.values() if d.get('disposition') == 'DEFERRED_HUMAN'),
            blocked_authorization=0,
            details={eid: d for eid, d in event_disposition.items() if routes_by_id[eid].get('action') == 'request_agy_audio'}
        )
    )
    return base


def choose_window_provider(members: list[dict], *, agy_authorized: bool,
                           max_local_clip_ms: int = 45000) -> str:
    """Deterministic provider choice for one remedy window.

    If any member was routed to request AGY audio:
      - if agy_authorized: return 'agy'
      - otherwise: return 'blocked_authorization' (refuse to silently run local).
    Otherwise:
      - model-requested agy_retry returns 'agy' if authorized else 'local'
      - long clip (> 45s) returns 'agy' if authorized else 'local_split'
      - supervisor_proposed acoustic gaps return 'agy' if authorized else 'local'
      - default 'local'.
    """
    duration_ms = max(m['end_ms'] for m in members) - min(m['start_ms'] for m in members)
    has_routed_agy = any(
        m.get('route_action') == 'request_agy_audio'
        or m.get('requested_action') == 'request_agy_audio'
        for m in members
    )
    if has_routed_agy:
        if agy_authorized:
            return 'agy'
        return 'blocked_authorization'

    if any((m.get('decision') or {}).get('action') == 'agy_retry' for m in members):
        return 'agy' if agy_authorized else 'local'
    if duration_ms > max_local_clip_ms:
        return 'agy' if agy_authorized else 'local_split'
    if any(m.get('origin') in {'supervisor_proposed'} for m in members):
        signal_codes = {s.get('code') for m in members for s in (m.get('task_signals') or [])}
        if signal_codes & {'asr_repetition', 'vad_without_fine_text'} and agy_authorized:
            return 'agy'
    return 'local'


def validate_rows_individually(answer: Any, tasks: list[dict], validator) -> tuple[list[dict], list[dict]]:
    """Validate each returned decision independently; preserve valid siblings."""
    by_id = {task["id"]: task for task in tasks}
    rows = answer.get("decisions") if isinstance(answer, dict) and set(answer)=={"decisions"} else None
    if not isinstance(rows, list):
        return [], [{"id": task["id"], "state": "FAILED_ISOLATED",
                     "reason": "response has no decisions list"} for task in tasks]
    counts: dict[str, int] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            counts[row["id"]] = counts.get(row["id"], 0) + 1
    valid, failures = [], []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        task_id = row.get("id")
        if task_id not in by_id:
            failures.append({"id": None, "response_id": task_id, "state": "FAILED_ISOLATED",
                             "reason": "response contains an invented task id"})
            continue
        if task_id in seen or counts.get(task_id, 0) != 1:
            continue
        seen.add(task_id)
        try:
            valid.append(validator(row, by_id[task_id]))
        except (ValueError, TypeError, KeyError) as exc:
            failures.append({"id": task_id, "state": "FAILED_ISOLATED", "reason": str(exc)})
    for task in tasks:
        if task["id"] not in seen:
            failures.append({"id": task["id"], "state": "FAILED_ISOLATED",
                             "reason": "decision missing or duplicated"})
    return valid, failures
