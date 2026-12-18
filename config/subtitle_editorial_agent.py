"""Main-Agent whole-context Japanese/Chinese subtitle editing over existing ASR."""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
import sys
import time
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "config"))
from run_qa_agent import render_page, validate_srt_output, version, write_srt
from qa_agent_runtime import audit_codex_jsonl_events, authorized, resolve_codex_executable, save as save_json, sha
from qa_agent_supervisor import delivered_text_is_placeholder, estimate_tokens, recorded_tokens

# The editorial stage is the ONLY stage that may run under this purpose. It is
# checked at this module's own provider-call boundary and is never satisfiable
# by a supervisor_routing_plan or subtitle_semantic_audit scope.
EDITORIAL_PURPOSE = "subtitle_editorial"
DEFAULT_MAX_ESTIMATED_TOKENS = 400_000


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def event_for_editor(event: dict) -> dict:
    """Send current candidates and acoustic text only; omit Memory and prior decisions.

    Besides the local ASR sources this includes the untimed AGY Fast-JA tier
    texts (targeted re-listening results and the early Low partial) so the
    editor sees every acoustic candidate of this batch; they carry no cue or
    word timing and must never be index-mapped onto events. No raw audio, Gold
    or Memory ever enters this payload.
    """
    return {
        "id": event["id"],
        "start_ms": event["start_ms"],
        "end_ms": event["end_ms"],
        "ja": event.get("ja", ""),
        "zh": event.get("zh", ""),
        "review_only": bool(event.get("review_only")),
        "must_review": bool(event.get("must_review")),
        "pending_editorial_translation": bool(event.get("pending_editorial_translation")),
        "notes": event.get("notes", ""),
        "evidence": {key: value for key, value in (event.get("evidence") or {}).items()
                     if key in {"fw", "qwen", "scribe", "parakeet", "remedy", "qwen_chunk_timing",
                                "agy_audio", "agy_audio_low", "agy_audio_low_partial",
                                "agy_audio_medium", "agy_audio_high"}
                     and isinstance(value, str) and value.strip()},
    }


def collect_context(base: dict, evidence_dir: Path | None, agy_scribe_transcript: Path | None = None) -> dict:
    events = [event_for_editor(event) for event in base["events"]]
    result = {"scope": {
        "batch": base.get("batch"),
        "start_ms": base.get("source_start_ms"),
        "end_ms": base.get("source_end_ms"),
        "duration_seconds": round((base.get("source_end_ms", 0) - base.get("source_start_ms", 0)) / 1000, 3),
        "human_review_windows": [e["id"] for e in events if e["must_review"]],
    }, "events": events, "full_asr": {}, "asr_status": {}}
    if evidence_dir:
        fw_path = evidence_dir / "raw/fw/raw.json"
        qwen_path = evidence_dir / "raw/qwen/raw.json"
        scribe_meta_path = evidence_dir / "raw/scribe/scribe_meta.json"
        scribe_path = evidence_dir / "raw/scribe/scribe_raw.json"
        if fw_path.is_file():
            fw = read_json(fw_path)
            result["full_asr"]["faster_whisper"] = fw.get("text", "")
            result["asr_status"]["faster_whisper"] = "available"
        if qwen_path.is_file():
            qwen = read_json(qwen_path)
            result["full_asr"]["qwen_chunks"] = [
                {k: chunk.get(k) for k in ("chunk_index", "start", "end", "text") if k in chunk}
                for chunk in qwen.get("chunks", []) if isinstance(chunk, dict)
            ]
            result["full_asr"]["qwen_full_text"] = qwen.get("text", "")
            result["asr_status"]["qwen"] = "available"
        if scribe_meta_path.is_file():
            scribe_meta = read_json(scribe_meta_path)
            result["asr_status"]["agy_scribe"] = scribe_meta.get("provider_status", "unknown")
            if scribe_path.is_file():
                scribe = read_json(scribe_path)
                if isinstance(scribe.get("utterances"), list):
                    result["full_asr"]["agy_scribe"] = [
                        {k: utterance.get(k) for k in ("ja", "source_part", "status", "seam_status") if k in utterance}
                        for utterance in scribe["utterances"] if isinstance(utterance, dict)
                    ]
                else:
                    result["full_asr"]["agy_scribe"] = [
                        {k: word.get(k) for k in ("start", "end", "text", "type") if k in word}
                        for word in scribe.get("words", []) if isinstance(word, dict)
                    ]
        else:
            result["asr_status"]["agy_scribe"] = "not_provided"
    else:
        result["asr_status"]["agy_scribe"] = "not_provided"
    if agy_scribe_transcript:
        scribe = read_json(agy_scribe_transcript)
        result["full_asr"]["agy_scribe"] = [
            {k: utterance.get(k) for k in ("ja", "source_part", "status", "seam_status") if k in utterance}
            for utterance in scribe.get("utterances", []) if isinstance(utterance, dict)
        ]
        result["asr_status"]["agy_scribe"] = scribe.get("status", "available")
        result["asr_status"]["agy_scribe_has_pending_seams"] = bool(scribe.get("has_pending_seams"))
        result["asr_status"]["agy_scribe_utterance_count"] = len(scribe.get("utterances", []))
        result["asr_status"]["agy_scribe_pending_seam_count"] = (scribe.get("seam_audit") or {}).get("total_pending_seams", 0)
    return result


def response_schema() -> dict:
    return {"type": "object", "additionalProperties": False,
        "properties": {
            "updates": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"}, "ja": {"type": "string"}, "zh": {"type": "string"},
                    "reason": {"type": "string"}, "evidence_refs": {"type": "array", "items": {"type": "string"}},
                    "requires_human": {"type": "boolean"}, "human_question": {"type": "string"}},
                "required": ["id", "ja", "zh", "reason", "evidence_refs", "requires_human", "human_question"]}},
            "term_research": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                "properties": {"query": {"type": "string"}, "finding": {"type": "string"},
                    "source_title": {"type": "string"}, "source_url": {"type": "string"},
                    "supports_candidate": {"type": "boolean"}},
                "required": ["query", "finding", "source_title", "source_url", "supports_candidate"]}},
            "remaining_human_questions": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                "properties": {"id": {"type": "string"}, "question": {"type": "string"},
                    "reason": {"type": "string"}}, "required": ["id", "question", "reason"]}},
            "summary": {"type": "string"},
        }, "required": ["updates", "term_research", "remaining_human_questions", "summary"]}


_SEARCH_ENABLED_POLICY = """Limited web_search is authorized for this Editorial stage, only to verify public spellings of Shiny Colors character names, voice actor names, song/program titles, and related official terminology. Use short queries containing only the uncertain public term (or a short list of such terms); never search a full cue, dialogue sentence, transcript, surrounding quote, or private batch text. Prefer official project, publisher, label, and talent-agency sources. Record every search in term_research with its exact short query, source title, URL, and spelling fact.

Web research can verify spelling only. It is not audio evidence and cannot prove that a name or term was spoken in this recording. Never use search results to add, remove, or resolve dialogue content. If audio evidence is uncertain, preserve the candidate/placeholder and keep the cue for human listening. No tools other than web_search are authorized: do not use browsers, MCP, shell, files, commands, or other external tools."""

# Real05 default: public-term web research stays OFF because the restriction
# ("short public-term queries only") cannot be enforced before the request,
# and Codex CLI web_search events do not carry the query in an auditable
# pre-approval form. The enabled mode above remains available for a future,
# independently authorized enable.
_SEARCH_DISABLED_POLICY = """Web research is disabled for this run. web_search and every other tool are unauthorized: do not use web_search, browsers, MCP, shell, files, commands, or any other external tool. If the spelling of a public term (character name, voice actor name, song/program title, official terminology) is uncertain, keep the best-supported candidate spelling unchanged and flag the cue through remaining_human_questions; return term_research as an empty array. Web facts recalled from memory are not evidence."""


def prompt_for(context: dict, web_search_enabled: bool = False, *, learning_enabled: bool = True) -> str:
    from gold_memory_learning import review_learning_hints
    if 'candidate_memory_trace' in context:
        context = {**context, 'candidate_memory_trace': [t for t in context['candidate_memory_trace'] if t.get('case_ids')]}
    hints=review_learning_hints('editorial',json.dumps(context,ensure_ascii=False),enabled=learning_enabled and context.get('_review_learning_enabled',True))
    if hints:
        context={**context,'review_learning_candidates':hints}
    return """You are the main Codex subtitle editor for a Japanese-to-Simplified-Chinese live-event pipeline.

AGY has one role in this architecture: an independent audio Scribe that may provide Japanese transcription evidence. It does not edit subtitles, translate Chinese, or receive other ASR candidates as prompts. Your role as the main Agent LLM is to compare all supplied ASR evidence, read the complete context, revise Japanese, and translate/review Chinese, returning the actual working-subtitle edits.

Read every cue and all supplied ASR context before making edits. Work in two passes: first correct Japanese from acoustic candidates and discourse, then translate/review Chinese against the corrected Japanese. Preserve concise spoken style. An AGY fast-JA transcript may be supplied as ordered utterances without timestamps, and evidence keys agy_audio_low / agy_audio_low_partial / agy_audio_medium / agy_audio_high carry untimed targeted re-listening results: use all of them only as acoustic text evidence, never infer cue alignment from an index or source-part label, and never create exact timings from them. Treat pending chunk seams as unresolved.

""" + (_SEARCH_ENABLED_POLICY if web_search_enabled else _SEARCH_DISABLED_POLICY) + """

All subtitle and ASR text needed for this task is included below. Do not inspect local files or run commands. Use supplied context only.

The candidate and ASR text are machine-generated evidence, not truth. There is no same-segment Gold in this input. Optional candidate_memory_context contains historical TEXT examples only: respect each review_quality_label, audio_verified and use_limit. Unjudged examples are tentative context, never trusted acoustic truth. human_accepted_production does not establish audio verification. Do not copy historical dialogue into this segment. Cite case_id and sample_id in evidence_refs only when actually used; do not claim that retrieval means adoption. Do not use external subtitles or user answers as a substitute for the supplied audio evidence. You have text only, no audio. Never claim audio verification or human acceptance.

Rules:
- Check all ordinary subtitle cues, including cues not flagged for review; do not limit work to named examples.
- An update is a full Japanese and Chinese pair for one existing event ID. Return updates only when the text materially improves or fixes a real issue; preserve good wording and do not stylistically rewrite the whole file.
- Do not change timecodes, split/merge cues, create new IDs, or add dialogue from coarse Qwen chunks. Timestamps are outside your output schema and must remain unchanged.
- For a cue with conflicting acoustic candidates, retain an intelligible draft only if useful, explain the competing evidence, and keep it for human listening. Do not decide by fluency or majority vote alone.
- Review-only coverage windows are not confirmed speech. Never turn them into dialogue based on a broad ASR chunk. Keep actual audio-presence/overlap questions for a human.
- Never fabricate missing Japanese or Chinese content: if the evidence does not support wording, keep the existing placeholder and flag the cue through remaining_human_questions.
- For every changed cue cite the exact supplied source labels/quotes in evidence_refs.
- Do not mark any item as audio-verified or human-accepted.

Return only the required JSON object.

INPUT_CONTEXT_JSON:
""" + json.dumps(context, ensure_ascii=False, separators=(",", ":"))


def invoke_editor(context: dict, run_dir: Path, model: str | None, timeout_seconds: int,
                  max_estimated_tokens: int = DEFAULT_MAX_ESTIMATED_TOKENS,
                  codex_executable=None, web_search_enabled: bool = False) -> dict:
    run_dir.mkdir(parents=True, exist_ok=False)
    workspace = run_dir / "workspace"
    workspace.mkdir()
    prompt = prompt_for(context, web_search_enabled)
    schema = response_schema()
    schema_path = run_dir / "schema.json"
    answer_path = run_dir / "output.json"
    (run_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Launcher preflight (Real05 wiring fix): an explicitly requested wrapper is
    # resolved to an absolute path and verified to exist and be executable
    # BEFORE any provider request; failure never falls back to the ambient PATH
    # (the exact mechanism that launched the system Codex CLI in Real04).
    executable = None
    try:
        executable = resolve_codex_executable(codex_executable)
    except RuntimeError:
        raise RuntimeError("Codex CLI is unavailable; the editorial stage must use the main Agent backend")
    except OSError as exc:
        save_json(run_dir / "receipt.json", {
            "provider": "Codex main Agent CLI", "backend": "codex_cli", "mode": "whole_context_subtitle_editorial",
            "status": "INFRA_STARTUP_FAILED", "failure_stage": "CODEX_EXECUTABLE_PREFLIGHT",
            "codex_executable_requested": str(codex_executable), "provider_call": False,
            "audio_sent": False, "elapsed_seconds": 0.0,
            "error": f"Codex executable preflight failed: {exc}"})
        raise RuntimeError(f"Codex executable preflight failed: {exc}") from exc
    estimated_tokens = estimate_tokens(prompt)
    if estimated_tokens > max_estimated_tokens:
        # Refuse before any provider request: the single editorial call has an
        # explicit, executable token budget, not just a prompt-level statement.
        save_json(run_dir / "receipt.json", {
            "provider": "Codex main Agent CLI", "backend": "codex_cli", "mode": "whole_context_subtitle_editorial",
            "status": "BLOCKED_TOKEN_BUDGET", "estimated_tokens": estimated_tokens,
            "max_estimated_tokens": max_estimated_tokens, "provider_call": False,
            "error": f"editorial prompt estimate {estimated_tokens} exceeds the {max_estimated_tokens} token budget; "
                     "no editorial request was sent"})
        raise PermissionError(f"Editorial prompt token estimate {estimated_tokens} exceeds the configured "
                              f"budget of {max_estimated_tokens}; the editorial model was not called")
    web_search_flag = "true" if web_search_enabled else "false"
    argv = [executable, "exec", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "read-only", "-c", f"tools.web_search={web_search_flag}",
            "--json", "--color", "never", "--cd", str(workspace),
            "--output-schema", str(schema_path), "--output-last-message", str(answer_path)]
    if model:
        argv += ["--model", model]
    argv += ["-"]
    receipt = {"provider": "Codex main Agent CLI", "backend": "codex_cli", "model": model or "CLI configured default",
               "mode": "whole_context_subtitle_editorial",
               "executable_source": "explicit_wrapper" if codex_executable else "path_lookup",
               "audio_sent": False, "memory_included": bool(context.get("candidate_memory_context")), "same_segment_gold_included": False,
               "agy_role": "independent_audio_scribe_only; no AGY editorial call made",
               "scribe_status": context.get("asr_status", {}).get("agy_scribe", "not_provided"),
               "event_count": len(context["events"]), "ordinary_cues": sum(not e["review_only"] for e in context["events"]),
               "sandbox": "read_only", "web_search_enabled": web_search_enabled,
               "web_search": ("enabled_for_public_terminology_only" if web_search_enabled
                              else "disabled_for_this_run"),
               "max_estimated_tokens": max_estimated_tokens, "estimated_tokens": estimated_tokens,
               "argv_summary": [Path(executable).name, "exec", "--ephemeral", "--sandbox", "read-only",
                                "-c", f"tools.web_search={web_search_flag}",
                                "--output-schema", "schema.json", "--output-last-message", "output.json"],
               "status": "STARTED"}
    if codex_executable:
        receipt.update(codex_executable=executable, codex_executable_sha256=sha(executable))
    started = time.perf_counter()
    try:
        with (run_dir / "events.jsonl").open("w", encoding="utf-8") as events_file, \
                (run_dir / "stderr.log").open("w", encoding="utf-8") as stderr_file:
            proc = subprocess.run(argv, cwd=workspace, input=prompt, text=True,
                                  stdout=events_file, stderr=stderr_file,
                                  timeout=timeout_seconds, check=False)
        audit = audit_codex_jsonl_events(
            (run_dir / "events.jsonl").read_text(encoding="utf-8"),
            allowed_tool_types={"web_search"} if web_search_enabled else (),
        )
        receipt.update(returncode=proc.returncode,
                       model_request_may_have_been_sent=True,
                       elapsed_seconds=round(time.perf_counter() - started, 3))
        usage = audit["usage"]
        if usage:
            receipt["usage"] = usage
        web_search_events = audit["web_search_events"]
        other_tool_types = audit["unauthorized_tool_event_types"]
        receipt["web_search_call_count"] = len(web_search_events)
        receipt["web_search_events"] = web_search_events
        receipt["unauthorized_tool_event_types"] = other_tool_types
        if other_tool_types:
            receipt["status"] = "FAILED_UNAUTHORIZED_TOOL_USE"
            raise RuntimeError("Editorial attempted a tool other than web_search; result not accepted"
                               if web_search_enabled else
                               "Editorial attempted a tool while web search was disabled; result not accepted")
        actual_tokens = recorded_tokens(usage)
        if actual_tokens is not None:
            receipt["recorded_tokens"] = actual_tokens
            if actual_tokens > max_estimated_tokens:
                # The request already happened; record the overrun honestly and
                # fail the stage instead of silently accepting the result.
                receipt["token_budget_exceeded"] = True
                receipt["status"] = "FAILED_TOKEN_BUDGET_EXCEEDED"
                raise RuntimeError(f"Editorial call recorded {actual_tokens} tokens, above the "
                                   f"{max_estimated_tokens} budget; result not accepted")
        if proc.returncode != 0 or not answer_path.is_file():
            raise RuntimeError("Codex CLI did not return the structured editorial result; inspect editorial_run/stderr.log")
        output = read_json(answer_path)
        if not isinstance(output, dict) or set(response_schema()["required"]) - set(output):
            raise ValueError("Codex editorial output is missing required top-level fields")
        for key in ("updates", "term_research", "remaining_human_questions"):
            if not isinstance(output[key], list):
                raise ValueError(f"Codex editorial output field {key} must be an array")
        if not web_search_enabled and output["term_research"]:
            # With search disabled, reported research means either hallucinated
            # findings or an actually executed search; both are rejected.
            receipt["status"] = "FAILED_RESEARCH_WITHOUT_SEARCH_AUTHORIZATION"
            raise ValueError("Editorial returned term_research while web search was disabled for this run")
        receipt["status"] = "COMPLETED"
        return output
    except Exception as exc:
        # STARTED must never survive an exception. Explicitly recorded terminal
        # statuses are kept; everything else is classified by whether the CLI
        # process actually came back. Without a returncode (timeout, launch
        # abort) the request state is unknown and is reported as such — never
        # as "not sent".
        if receipt.get("status") == "STARTED":
            if "returncode" in receipt:
                receipt["status"] = "FAILED"
            else:
                receipt["status"] = "UNKNOWN_REQUEST_STATE"
                receipt["model_request_may_have_been_sent"] = True
        receipt.update(error=f"{type(exc).__name__}: {exc}",
                       elapsed_seconds=round(time.perf_counter() - started, 3))
        raise
    finally:
        save_json(run_dir / "receipt.json", receipt)


def apply_output(base: dict, output: dict) -> tuple[dict, list[dict]]:
    from post_editorial_review_triage import bind_human_verdict

    ids = {event["id"]: event for event in base["events"]}
    for event in ids.values():
        bind_human_verdict(base, event)
    updates = output.get("updates", [])
    changed = []
    seen = set()
    for update in updates:
        event_id = update.get("id")
        if event_id not in ids or event_id in seen:
            raise ValueError(f"Editorial output has an unknown or repeated event ID: {event_id}")
        seen.add(event_id)
        event = ids[event_id]
        if event.get("review_only"):
            raise ValueError(f"Editorial output tried to turn a coverage window into dialogue: {event_id}")
        before = {key: event.get(key, "") for key in ("ja", "zh")}
        after = {key: str(update.get(key, "")).strip() for key in ("ja", "zh")}
        if not all(after.values()):
            raise ValueError(f"Editorial output left a bilingual field empty: {event_id}")
        if before == after:
            continue
        if (event.get("protected_human") is True or event.get("human_accepted") is True
                or event.get("acceptance") in {"HumanAccepted", "Gold"}
                or (event.get("review") or {}).get("text") is True):
            proposal = dict(id=event_id, before=before, after=after, acceptance="Candidate",
                            proposal_only=True, requires_human=True, reason=update.get("reason", ""),
                            evidence_refs=update.get("evidence_refs", []),
                            human_question=update.get("human_question") or "请复核机器提出的字幕改写。")
            event["editorial_pending_proposal"] = proposal
            event["must_review"] = True
            changed.append(proposal)
            continue
        event["ja"], event["zh"] = after["ja"], after["zh"]
        # An event that was mandatory only because its bilingual text was a
        # pending placeholder becomes reviewable once this stage actually filled
        # both languages with real (non-placeholder) content; any other
        # mandatory reason recorded by the QA stage is preserved via
        # must_review_without_pending_translation.
        if event.get("pending_editorial_translation") and \
                not delivered_text_is_placeholder(after["ja"]) and not delivered_text_is_placeholder(after["zh"]):
            event["pending_editorial_translation"] = False
            event["must_review"] = bool(event.get("must_review_without_pending_translation"))
        event["acceptance"] = "Candidate"
        event["human_accepted"] = False
        event["audio_verified"] = False
        event["review_confirmed_at"] = None
        event["editorial_machine_candidate"] = True
        event["editorial_note"] = update.get("reason", "")
        event["editorial_evidence_refs"] = update.get("evidence_refs", [])
        prior_note = event.get("notes", "").strip()
        machine_note = "字幕编辑候选（未人工听验）：" + update.get("reason", "")
        if machine_note not in prior_note:
            event["notes"] = (prior_note + ("；" if prior_note else "") + machine_note)
        if update.get("requires_human"):
            event["must_review"] = True
            event["priority"] = "P0"
        changed.append({"id": event_id, "before": before, "after": after,
                        "reason": update.get("reason", ""), "evidence_refs": update.get("evidence_refs", []),
                        "requires_human": bool(update.get("requires_human")),
                        "human_question": update.get("human_question", "")})
    for question in output.get("remaining_human_questions", []):
        event = ids.get(question.get("id"))
        if event and not event.get("must_review"):
            event["must_review"] = True
            event["priority"] = "P1"
    base["version"] = version(base["events"])
    return base, changed


def _normalize_quote(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"[\s、。，．！？!?「」『』（）()・…—ー]", "", value)


def attach_scribe_evidence(base: dict, updates: list[dict], utterances: list[dict]) -> int:
    """Expose only Scribe text explicitly cited by the editor, without inventing cue alignment."""
    if not utterances:
        return 0
    indexed = [(i, item) for i, item in enumerate(utterances)
               if isinstance(item, dict) and isinstance(item.get("ja"), str) and item["ja"].strip()]
    events = {event["id"]: event for event in base.get("events", [])}
    attached = 0
    for update in updates:
        event = events.get(update.get("id"))
        if not event or event.get("review_only"):
            continue
        references = [ref for ref in update.get("evidence_refs", [])
                      if isinstance(ref, str) and ref.startswith("full_asr.agy_scribe:")]
        blocks = []
        for reference in references:
            quoted = reference.split(":", 1)[1].strip()
            quoted = quoted.strip("「」\"' “”")
            normalized_quote = _normalize_quote(quoted)
            if not normalized_quote:
                continue
            matches = [(i, item) for i, item in indexed
                       if normalized_quote in _normalize_quote(item["ja"])]
            if not matches:
                continue
            # Exact matches are preferred; partial quotes are retained only when unique.
            exact = [(i, item) for i, item in matches
                     if _normalize_quote(item["ja"]) == normalized_quote]
            selected = exact if exact else (matches if len(matches) == 1 else [])
            for i, item in selected:
                part = item.get("source_part")
                source_index = item.get("source_index")
                location = []
                if part is not None:
                    location.append(f"part {part}")
                if source_index is not None:
                    location.append(f"utterance {int(source_index) + 1}")
                blocks.append("引用原文" + (" (" + ", ".join(location) + ")" if location else "")
                              + f"：{item['ja']}")
                # Show neighbouring utterances only within the same source part.
                for neighbor_i, label in ((i - 1, "前文"), (i + 1, "后文")):
                    if 0 <= neighbor_i < len(utterances):
                        neighbor = utterances[neighbor_i]
                        if (isinstance(neighbor, dict) and neighbor.get("ja")
                                and neighbor.get("source_part") == part):
                            blocks.append(f"{label}（同切片顺序，无时间戳）：{neighbor['ja']}")
        if blocks:
            evidence = event.setdefault("evidence", {})
            evidence["scribe"] = "AGY Fast-JA Scribe；无精确句轴，仅作上下文证据\n" + "\n".join(dict.fromkeys(blocks))
            attached += 1
    return attached


def _cached_context(prompt: str) -> dict:
    marker = "INPUT_CONTEXT_JSON:\n"
    if marker not in prompt:
        raise ValueError("Cached editorial prompt has no structured input context")
    return json.loads(prompt.split(marker, 1)[1])


def _without_optional_scribe_counts(context: dict) -> dict:
    value = copy.deepcopy(context)
    status = value.get("asr_status") or {}
    status.pop("agy_scribe_utterance_count", None)
    status.pop("agy_scribe_pending_seam_count", None)
    return value


def require_editorial_text_scope(base: dict, source_id: str | None = None, *, scopes_path: Path | None = None) -> None:
    """Require an exact existing openai_text/subtitle_editorial scope before a fresh editorial call.

    A supervisor_routing_plan or subtitle_semantic_audit scope for the same
    source/audio/range never satisfies this check: each stage consumes only its
    own purpose.
    """
    scopes_path = scopes_path or ROOT / "config/qa_agent_authorizations.json"
    scopes = read_json(scopes_path).get("scopes", [])
    source = source_id or base.get("source_id")
    audio_sha = base.get("input_audio_sha256") or base.get("audio_sha256")
    start, end = base.get("source_start_ms"), base.get("source_end_ms")
    if not source or not audio_sha or not isinstance(start, int) or not isinstance(end, int) \
            or not authorized(scopes, "openai_text", EDITORIAL_PURPOSE, start, end,
                              source_id=source, audio_sha256=audio_sha):
        raise PermissionError("No existing OpenAI text scope with purpose "
                              f"'{EDITORIAL_PURPOSE}' covers this exact subtitle range; "
                              "the editorial model was not called")


def load_reusable_editorial_output(context: dict, cached_run: Path, destination: Path,
                                   web_search_enabled: bool = False) -> tuple[dict, dict]:
    """Reuse a completed model response only when its saved prompt matches this
    input AND its recorded web-search policy matches the policy requested for
    this run. A cached answer produced under a different (or unrecorded)
    permission mode is never replayed across modes, and a search-disabled run
    never inherits cached research evidence."""
    receipt_path = cached_run / "receipt.json"
    prompt_path = cached_run / "prompt.txt"
    answer_path = cached_run / "output.json"
    if not all(path.is_file() for path in (receipt_path, prompt_path, answer_path)):
        raise ValueError("Cached editorial run is missing its receipt, prompt, or structured output")
    receipt = read_json(receipt_path)
    if receipt.get("status") != "COMPLETED" or receipt.get("returncode") != 0:
        raise ValueError("Only a completed editorial model response can be replayed")
    cached_policy = receipt.get("web_search_enabled")
    if not isinstance(cached_policy, bool) or cached_policy != web_search_enabled:
        raise ValueError("Cached editorial run was produced under a different or unrecorded "
                         "web-search policy (cached web_search_enabled="
                         f"{cached_policy!r}, requested {web_search_enabled}); "
                         "refusing replay across permission modes")
    unauthorized_tool_types = receipt.get("unauthorized_tool_event_types") or []
    web_search_events = receipt.get("web_search_events") or []
    web_search_call_count = receipt.get("web_search_call_count", 0)
    if unauthorized_tool_types:
        raise ValueError("Cached editorial receipt records unauthorized tool events; refusing replay")
    if not web_search_enabled and (web_search_events or web_search_call_count):
        raise ValueError("Cached editorial receipt records tool use while web search was disabled; "
                         "refusing replay")
    saved_context = _cached_context(prompt_path.read_text(encoding="utf-8"))
    if _without_optional_scribe_counts(saved_context) != _without_optional_scribe_counts(context):
        raise ValueError("Cached editorial prompt does not match this review base and evidence")
    output = read_json(answer_path)
    if not isinstance(output, dict) or set(response_schema()["required"]) - set(output):
        raise ValueError("Cached editorial output is missing required fields")
    if not web_search_enabled and output.get("term_research"):
        raise ValueError("Cached editorial output carries term_research while this run has "
                         "web search disabled; refusing replay of research evidence")
    destination.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(answer_path, destination / "output.json")
    shutil.copyfile(prompt_path, destination / "prompt.txt")
    if (cached_run / "schema.json").is_file():
        shutil.copyfile(cached_run / "schema.json", destination / "schema.json")
    replay_receipt = dict(receipt, status="REUSED_COMPLETED_MODEL_RESPONSE",
                          source_run=str(cached_run.resolve()), prompt_context_match=True,
                          reused_without_provider_call=True,
                          web_search_policy_match=True,
                          web_search_enabled_at_replay=web_search_enabled)
    save_json(destination / "receipt.json", replay_receipt)
    return output, replay_receipt



def apply_production_risk_lifecycle(base: dict, editorial_report: dict,
                                    qa_run_dir: Path, source_review_base_sha256: str) -> dict:
    """Run the shared saved-evidence lifecycle after Editorial and before delivery.

    Any exception fails closed: preserve the incoming QA/Editorial mandatory
    flags, attach a diagnostic, and continue to a review page that exposes it.
    """
    import copy
    from risk_lifecycle_context import enrich_triage_context, seam_index
    from post_editorial_review_triage import apply_post_editorial_triage
    from qa_review_sampling import upstream_sampling_state

    before = {e["id"]: dict(must_review=bool(e.get("must_review")),
                            sample=bool(e.get("sample"))) for e in base.get("events", [])}
    candidate = copy.deepcopy(base)
    try:
        qa_run_dir = Path(qa_run_dir).resolve()
        inputs_path = qa_run_dir / "inputs.json"
        if not inputs_path.is_file():
            raise FileNotFoundError(f"production QA inputs.json missing: {inputs_path}")
        inputs = read_json(inputs_path)
        source_review_base = qa_run_dir / "review_base.json"
        if not source_review_base_sha256 or sha(source_review_base) != source_review_base_sha256:
            raise ValueError("QA review_base changed between Editorial input and lifecycle evaluation")
        routing_path, remedies_path = qa_run_dir / "supervisor_routing.json", qa_run_dir / "remedies.json"
        routing = read_json(routing_path) if routing_path.is_file() else {}
        remedies = read_json(remedies_path) if remedies_path.is_file() else []
        if isinstance(remedies, dict):
            remedies = remedies.get("items", [])
        transcript_value = inputs.get("agy_scribe_transcript")
        transcript = Path(transcript_value) if transcript_value else None
        seams = seam_index(transcript) if transcript and transcript.is_file() else {}
        enrich_triage_context(candidate, inputs, routing, remedies, seams)
        upstream_sampling = base.get("sampling")
        sampling_status = upstream_sampling_state(upstream_sampling)
        upstream_sampled_ids = set()
        if sampling_status != "sampling_disabled":
            saved_ids = upstream_sampling.get("sampled_event_ids") if isinstance(upstream_sampling, dict) else None
            if isinstance(saved_ids, list):
                upstream_sampled_ids.update(map(str, saved_ids))
            else:
                upstream_sampled_ids.update(event_id for event_id, state in before.items() if state["sample"])
        result = apply_post_editorial_triage(candidate, editorial_report,
            seed=f"risk-lifecycle-v1|{base.get('input_audio_sha256') or base.get('audio_sha256')}",
            sampled_event_ids=upstream_sampled_ids,
            sampling_policy_status=sampling_status)
        expected_ids = set(before)
        decisions = result.get("decisions") if isinstance(result, dict) else None
        decision_ids = [item.get("event_id") for item in decisions
                        if isinstance(item, dict)] if isinstance(decisions, list) else []
        required_summary = {"text_issue_task_count", "audio_task_count",
                            "audio_required_event_count", "review_issue_count",
                            "distinct_open_issue_count", "conditional_translation_task_count",
                            "sample_status", "audio_playback_plan"}
        if (not isinstance(result, dict) or not isinstance(result.get("summary"), dict)
                or required_summary - set(result["summary"])
                or not isinstance(decisions, list) or len(decisions) != len(expected_ids)
                or len(decision_ids) != len(expected_ids) or set(decision_ids) != expected_ids):
            raise ValueError("risk lifecycle returned an incomplete event decision set")
        for event in candidate.get("events", []):
            triage = event.get("post_editorial_triage") or {}
            lifecycle = triage.get("issue_lifecycle") or {}
            if (not isinstance(event.get("must_review"), bool)
                    or triage.get("event_id") != event["id"]
                    or lifecycle.get("complete") is not True
                    or not isinstance(lifecycle.get("issues"), list)
                    or not isinstance(lifecycle.get("resolved_issues"), list)):
                raise ValueError(f"risk lifecycle returned an incomplete decision for {event['id']}")
        # Shared QA policy is reconciled against the final nonrequired pool.
        resolved_issue_records = [issue for event in candidate["events"]
            for issue in (event.get("post_editorial_triage") or {}).get("risk_closure", {}).get("resolved_issues", [])]
        summary = result["summary"]
        editorial_report["risk_lifecycle"] = dict(
            schema="risk-lifecycle-production-v1", status="COMPLETED",
            rule_version=candidate.get("review_triage_version"),
            original_mandatory_count=sum(x["must_review"] for x in before.values()),
            final_mandatory_count=sum(bool(e.get("must_review")) for e in candidate["events"]),
            exited_event_ids=sorted(eid for eid, state in before.items()
                                    if state["must_review"] and not next(x for x in candidate["events"] if x["id"]==eid)["must_review"]),
            added_event_ids=sorted(e["id"] for e in candidate["events"]
                                   if not before[e["id"]]["must_review"] and e.get("must_review")),
            open_issue_count=summary["open_issue_count"],
            open_issue_occurrence_count=summary["open_issue_occurrence_count"],
            distinct_open_issue_count=summary["distinct_open_issue_count"],
            open_issue_statuses=summary["open_issue_statuses"],
            closed_issue_count=summary["closed_issue_count"],
            closed_issue_ids=summary["closed_issue_ids"],
            editorial_supersession_closed_issue_count=sum(
                issue.get("closure_rule") == "SAVED_EDITORIAL_TEXT_SUPERSESSION"
                for issue in resolved_issue_records),
            other_saved_evidence_closed_issue_count=sum(
                issue.get("closure_rule") != "SAVED_EDITORIAL_TEXT_SUPERSESSION"
                for issue in resolved_issue_records),
            text_issue_task_count=summary["text_issue_task_count"],
            conditional_translation_task_count=summary["conditional_translation_task_count"],
            conditional_translation_task_ids=summary["conditional_translation_task_ids"],
            audio_task_count=summary["audio_task_count"],
            acoustic_task_group_count=summary["acoustic_task_group_count"],
            audio_required_event_count=summary["audio_required_event_count"],
            review_issue_count=summary["review_issue_count"],
            sample_count=summary["sample_count"],
            sample_status=summary["sample_status"],
            upstream_sample_status=summary["upstream_sample_status"],
            sample_task_group_count=summary["sample_task_group_count"],
            sampling_only_task_group_count=summary["sampling_only_task_group_count"],
            sampling_playback_plan=summary["sampling_playback_plan"],
            audio_playback_plan=summary["audio_playback_plan"],
            human_accepted=False, audio_verified=False)
        candidate["risk_lifecycle"] = copy.deepcopy(editorial_report["risk_lifecycle"])
        return candidate
    except Exception as exc:
        for event in base.get("events", []):
            prior = before[event["id"]]
            event["must_review"] = bool(event.get("must_review") or prior["must_review"])
            event["sample"] = prior["sample"]
            event["risk_lifecycle_status"] = "FAILED_CLOSED"
            event["risk_lifecycle_error"] = f"{type(exc).__name__}: {exc}"
        editorial_report["risk_lifecycle"] = dict(
            schema="risk-lifecycle-production-v1", status="FAILED_CLOSED",
            error_type=type(exc).__name__, error=str(exc),
            failed_stage="risk_lifecycle", fallback_applied=True,
            review_queue_safe=all(
                bool(next(e for e in base.get("events", []) if e["id"] == event_id).get("must_review"))
                for event_id, state in before.items() if state["must_review"]
            ),
            original_mandatory_count=sum(state["must_review"] for state in before.values()),
            final_mandatory_count=sum(bool(e.get("must_review")) for e in base.get("events", [])),
            retained_mandatory_ids=sorted(e["id"] for e in base.get("events", []) if e.get("must_review")),
            human_accepted=False, audio_verified=False)
        base["risk_lifecycle"] = copy.deepcopy(editorial_report["risk_lifecycle"])
        return base


def run(review_base: Path, out: Path, evidence_dir: Path | None, model: str | None,
        timeout_seconds: int, agy_scribe_transcript: Path | None = None,
        reuse_editorial_run: Path | None = None, source_id: str | None = None,
        max_estimated_tokens: int = DEFAULT_MAX_ESTIMATED_TOKENS,
        codex_executable=None, web_search_enabled: bool = False,
        candidate_memory_path: Path | None = None, disable_review_learning: bool = False) -> dict:
    if out.exists():
        raise FileExistsError(f"Output already exists; refusing to overwrite: {out}")
    source = read_json(review_base)
    source_review_base_sha256 = sha(review_base)
    context = collect_context(source, evidence_dir, agy_scribe_transcript)
    if disable_review_learning:
        context['_review_learning_enabled'] = False
    if candidate_memory_path:
        sys.path.insert(0, str(ROOT/'projects/human_gold_learning_pilot_20261108'))
        from query_candidates import attach_context
        context = attach_context(context, candidate_memory_path)
    if reuse_editorial_run:
        # The saved prompt's context contains review-learning hints that
        # prompt_for() added at invoke time, while this comparison happens before
        # prompt_for would run. Rebuild the identical hints from the same
        # deterministic inputs so an unchanged context still replays; any real
        # drift (context or memory) changes the hints and still refuses.
        if not disable_review_learning and 'candidate_memory_trace' not in context:
            from gold_memory_learning import review_learning_hints
            hints = review_learning_hints('editorial', json.dumps(context, ensure_ascii=False), enabled=True)
            if hints:
                context = {**context, 'review_learning_candidates': hints}
        output, run_receipt = load_reusable_editorial_output(
            context, reuse_editorial_run.resolve(), out / "editorial_run",
            web_search_enabled=web_search_enabled)
        calls, backend = 0, "codex_cli_cached_response_replay"
    else:
        require_editorial_text_scope(source, source_id)
        output = invoke_editor(context, out / "editorial_run", model, timeout_seconds,
                               max_estimated_tokens=max_estimated_tokens,
                               codex_executable=codex_executable,
                               web_search_enabled=web_search_enabled)
        run_receipt = read_json(out / "editorial_run/receipt.json")
        calls, backend = 1, "codex_cli"
    if candidate_memory_path:
        trace = context['candidate_memory_trace']
        updates = {u['id']:u for u in output.get('updates',[])}
        for t in trace:
            refs = ' '.join(updates.get(t['event_id'],{}).get('evidence_refs',[]))
            t['model_reported_adopted'] = [c for c in t['case_ids'] if c in refs]
            t['actually_adopted'] = None  # independent/human assessment remains unknown
            t['erroneous_suggestion'] = None
        save_json(out/'candidate_memory_trace.json',trace)
    base = copy.deepcopy(source)
    base, changed = apply_output(base, output)
    scribe_utterances = context.get("full_asr", {}).get("agy_scribe", [])
    if agy_scribe_transcript:
        # Keep source index metadata for the human evidence display without
        # changing the saved editor prompt or treating it as timing.
        scribe_utterances = read_json(agy_scribe_transcript).get("utterances", scribe_utterances)
    scribe_evidence_cues = attach_scribe_evidence(base, output.get("updates", []), scribe_utterances)
    if agy_scribe_transcript or context["asr_status"].get("agy_scribe") not in (None, "absent", "not_provided"):
        base["scribe_absent"] = False
        base["agy_scribe_status"] = context["asr_status"].get("agy_scribe")
        base["agy_scribe_has_pending_seams"] = context["asr_status"].get("agy_scribe_has_pending_seams", False)
        base["agy_scribe_utterance_count"] = context["asr_status"].get("agy_scribe_utterance_count")
        base["agy_scribe_pending_seam_count"] = context["asr_status"].get("agy_scribe_pending_seam_count")

    report = {
        "batch": base.get("batch"), "source_scope_ms": [base.get("source_start_ms"), base.get("source_end_ms")],
        "input_review_base": str(review_base.resolve()), "evidence_dir": str(evidence_dir.resolve()) if evidence_dir else None,
        "model": model or run_receipt.get("model") or "CLI configured default", "backend": backend, "calls": calls,
        "editorial_purpose": EDITORIAL_PURPOSE,
        "updated_cues": len(changed), "candidate_cues": sum(not e.get("review_only") for e in base["events"]),
        "pending_translation_events_remaining": sum(bool(e.get("pending_editorial_translation")) for e in base["events"]),
        "placeholder_text_events_remaining": sum(
            delivered_text_is_placeholder(e.get("ja")) or delivered_text_is_placeholder(e.get("zh"))
            for e in base["events"] if not e.get("review_only")),
        "focus_windows_total": sum(bool(e.get("must_review")) for e in source["events"]),
        "review_queue_events": sum(bool(e.get("must_review")) for e in base["events"]),
        "machine_updates": changed, "term_research": output.get("term_research", []),
        "agy_scribe_status": context["asr_status"].get("agy_scribe", "not_provided"),
        "agy_scribe_has_pending_seams": context["asr_status"].get("agy_scribe_has_pending_seams", False),
        "agy_scribe_utterance_count": context["asr_status"].get("agy_scribe_utterance_count"),
        "agy_scribe_pending_seam_count": context["asr_status"].get("agy_scribe_pending_seam_count"),
        "agy_scribe_transcript": str(agy_scribe_transcript.resolve()) if agy_scribe_transcript else None,
        "agy_scribe_review_cues_with_cited_evidence": scribe_evidence_cues,
        "editorial_response_reused_from": str(reuse_editorial_run.resolve()) if reuse_editorial_run else None,
        "remaining_human_question_count": len(output.get("remaining_human_questions", [])),
        "remaining_human_questions": output.get("remaining_human_questions", []),
        "summary": output.get("summary", ""), "human_accepted": False, "audio_verified": False,
    }
    base = apply_production_risk_lifecycle(base, report, review_base.parent,
                                          source_review_base_sha256)
    report["review_queue_events"] = sum(bool(e.get("must_review")) for e in base["events"])

    review_dir = out / "review"
    review_dir.mkdir(parents=True)
    audio_source = review_base.parent / source.get("audio_file", "")
    if not audio_source.is_file():
        # Recovery copies can retain the source-relative audio path from their parent review folder.
        audio_source = review_base.parent.parent / "ready_for_review" / "review_audio.wav"
    if audio_source.is_file():
        shutil.copyfile(audio_source, review_dir / "review_audio.wav")
        base["audio_file"] = "review_audio.wav"
    save_json(review_dir / "review_base.json", base)
    write_srt(out / "candidate_revised.srt", base["events"])
    validate_srt_output((out / "candidate_revised.srt").read_text(encoding="utf-8"), base["events"])
    render_page(base, review_dir)

    save_json(out / "editorial_result.json", report)
    return report


class SubtitleEditorialAgent:
    """Reusable editorial stage executed by the main Codex Agent model."""
    def __init__(self, model: str | None = None, timeout_seconds: int = 600,
                 max_estimated_tokens: int = DEFAULT_MAX_ESTIMATED_TOKENS,
                 codex_executable=None, web_search_enabled: bool = False):
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_estimated_tokens = max_estimated_tokens
        self.codex_executable = codex_executable
        self.web_search_enabled = web_search_enabled

    def run(self, review_base: Path, out: Path, evidence_dir: Path | None = None,
            agy_scribe_transcript: Path | None = None,
            reuse_editorial_run: Path | None = None, source_id: str | None = None,
            candidate_memory_path: Path | None = None, disable_review_learning: bool = False) -> dict:
        return run(review_base, out, evidence_dir, self.model, self.timeout_seconds,
                   agy_scribe_transcript, reuse_editorial_run, source_id,
                   self.max_estimated_tokens, self.codex_executable, self.web_search_enabled,
                   candidate_memory_path, disable_review_learning)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-base", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, help="Existing prepared ASR run directory; no ASR is rerun")
    parser.add_argument("--agy-scribe-transcript", type=Path,
                        help="Optional audio-only AGY fast-JA transcript.json; utterances have no precise timestamps")
    parser.add_argument("--reuse-editorial-run", type=Path,
                        help="Replay an existing completed editorial response only when its saved prompt matches this input")
    parser.add_argument("--source-id", help="Recording identity used to verify the existing text authorization scope")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", help="Optional Codex CLI model override; defaults to the configured main Agent model")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--max-estimated-tokens", type=int, default=DEFAULT_MAX_ESTIMATED_TOKENS,
                        help="Executable token budget: the single editorial call is refused before the request "
                             "when its prompt estimate exceeds this limit, and a real receipt above it fails the stage")
    parser.add_argument("--codex-executable", type=Path, default=None,
                        help="absolute path to the verified isolation wrapper pinned as the Codex CLI launcher; "
                             "validated before any provider request and never replaced by the ambient PATH codex")
    parser.add_argument("--editorial-web-search", action="store_true",
                        help="enable the limited public-terminology web_search mode (default OFF for Real05: "
                             "the short-query restriction cannot be pre-audited; search stays independently "
                             "enablable per run, and a web_search event or non-empty term_research while OFF "
                             "fails the stage)")
    parser.add_argument("--candidate-memory", type=Path, help="Optional existing v3 candidate SQLite logical path; context only, max two cases")
    parser.add_argument("--disable-review-learning", action="store_true", help="Disable legacy review hints for controlled A/B")
    args = parser.parse_args()
    codex_executable = None
    if args.codex_executable:
        # Fail before any scope check or provider request when the requested
        # wrapper is missing/not executable; no PATH fallback ever applies.
        codex_executable = resolve_codex_executable(args.codex_executable)
    editor = SubtitleEditorialAgent(args.model, args.timeout, args.max_estimated_tokens,
                                    codex_executable, args.editorial_web_search)
    result = editor.run(args.review_base.resolve(), args.out.resolve(),
                        args.evidence_dir.resolve() if args.evidence_dir else None,
                        args.agy_scribe_transcript.resolve() if args.agy_scribe_transcript else None,
                        args.reuse_editorial_run.resolve() if args.reuse_editorial_run else None,
                        args.source_id, args.candidate_memory, args.disable_review_learning)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("REVIEW PAGE: " + str((args.out / "review/review.html").resolve()))


if __name__ == "__main__":
    main()
