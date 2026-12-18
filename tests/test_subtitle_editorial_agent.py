import json
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "config"))
import subtitle_editorial_agent as editorial


class ScribeEvidenceTests(unittest.TestCase):
    def test_attaches_cited_scribe_text_and_same_part_context_without_timing_alignment(self):
        base = {"events": [{"id": "cue-1", "start_ms": 1000, "end_ms": 2000,
                            "ja": "旧稿", "zh": "旧译", "evidence": {}}]}
        updates = [{"id": "cue-1", "evidence_refs": [
            "full_asr.agy_scribe:「今日は晴れです」"]}]
        utterances = [
            {"ja": "前の発言", "source_part": 1, "source_index": 0},
            {"ja": "今日は晴れです", "source_part": 1, "source_index": 1},
            {"ja": "次の発言", "source_part": 1, "source_index": 2},
            {"ja": "別切片の発言", "source_part": 2, "source_index": 0},
        ]

        attached = editorial.attach_scribe_evidence(base, updates, utterances)

        self.assertEqual(attached, 1)
        evidence = base["events"][0]["evidence"]["scribe"]
        self.assertIn("无精确句轴，仅作上下文证据", evidence)
        self.assertIn("引用原文 (part 1, utterance 2)：今日は晴れです", evidence)
        self.assertIn("前文（同切片顺序，无时间戳）：前の発言", evidence)
        self.assertIn("后文（同切片顺序，无时间戳）：次の発言", evidence)
        self.assertNotIn("别切片的发言", evidence)
        self.assertEqual((base["events"][0]["start_ms"], base["events"][0]["end_ms"]), (1000, 2000))
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            base["batch"] = "test"
            editorial.render_page(base, output)
            page = (output / "review.html").read_text(encoding="utf-8")
            self.assertIn("AGY Fast-JA Scribe 原文（无精确句轴，仅上下文证据）", page)
            self.assertIn("今日は晴れです", page)

    def test_ambiguous_partial_quote_is_not_guessed_into_a_cue(self):
        base = {"events": [{"id": "cue-1", "evidence": {}}]}
        count = editorial.attach_scribe_evidence(
            base,
            [{"id": "cue-1", "evidence_refs": ["full_asr.agy_scribe:「はい」"]}],
            [{"ja": "はい、そうです", "source_part": 1},
             {"ja": "はい、そうですね", "source_part": 1}],
        )
        self.assertEqual(count, 0)
        self.assertNotIn("scribe", base["events"][0]["evidence"])


class CachedResponseReplayTests(unittest.TestCase):
    def context(self):
        return {"scope": {"batch": "test", "start_ms": 0, "end_ms": 1000,
                          "duration_seconds": 1.0, "human_review_windows": []},
                   "events": [], "full_asr": {"agy_scribe": [{"ja": "候補"}]},
                   "asr_status": {"agy_scribe": "COMPLETED_WITH_PENDING_SEAMS",
                                  "agy_scribe_utterance_count": 1,
                                  "agy_scribe_pending_seam_count": 1}}

    def seed_cache(self, root, receipt_extra=None, answer=None, context=None, name="cached"):
        cached = root / name
        cached.mkdir()
        ctx = context or self.context()
        (cached / "prompt.txt").write_text(editorial.prompt_for(ctx), encoding="utf-8")
        (cached / "output.json").write_text(
            json.dumps(answer or {"updates": [], "term_research": [],
                                  "remaining_human_questions": [], "summary": "ok"}),
            encoding="utf-8")
        receipt = {"status": "COMPLETED", "returncode": 0, "web_search_enabled": False,
                   "web_search_call_count": 0, "web_search_events": [],
                   "unauthorized_tool_event_types": []}
        receipt.update(receipt_extra or {})
        (cached / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        return cached

    def test_reuses_only_when_saved_prompt_context_matches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cached = self.seed_cache(root)
            destination = root / "replay"

            loaded, receipt = editorial.load_reusable_editorial_output(
                self.context(), cached, destination, web_search_enabled=False)

            self.assertEqual(loaded["summary"], "ok")
            self.assertEqual(receipt["status"], "REUSED_COMPLETED_MODEL_RESPONSE")
            self.assertTrue(receipt["reused_without_provider_call"])
            self.assertTrue(receipt["web_search_policy_match"])
            self.assertEqual(receipt["web_search_enabled_at_replay"], False)
            self.assertEqual(receipt["web_search_call_count"], 0)
            self.assertEqual(receipt["web_search_events"], [])
            self.assertEqual(receipt["unauthorized_tool_event_types"], [])
            changed = json.loads(json.dumps(self.context()))
            changed["events"].append({"id": "different-source"})
            with self.assertRaisesRegex(ValueError, "does not match"):
                editorial.load_reusable_editorial_output(changed, cached, root / "reject",
                                                         web_search_enabled=False)

    def test_replay_rejected_across_or_unknown_search_policy(self):
        """Codex 复验反例锁定：历史启用搜索（含搜索事件与非空 term_research）的缓存，
        在当前默认禁用下必须拒绝；策略反向不匹配与策略未知（旧回执无字段）同样拒绝。"""
        research_answer = {"updates": [], "term_research": [
            {"query": "シャニマス", "finding": "spelling", "source_title": "official",
             "source_url": "https://example.com", "supports_candidate": True}],
            "remaining_human_questions": [], "summary": "ok"}
        enabled_receipt = {"web_search_enabled": True, "web_search_call_count": 1,
                           "web_search_events": [{"type": "web_search", "query": "シャニマス"}]}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # 历史启用 + 当前禁用（Codex 最小复现场景）
            cached_enabled = self.seed_cache(root, receipt_extra=enabled_receipt,
                                             answer=research_answer)
            with self.assertRaisesRegex(ValueError, "web-search policy"):
                editorial.load_reusable_editorial_output(self.context(), cached_enabled,
                                                         root / "reject_1", web_search_enabled=False)
            # 历史禁用 + 当前启用（反向跨模式）
            cached_disabled = self.seed_cache(root, name="cached_disabled")
            with self.assertRaisesRegex(ValueError, "web-search policy"):
                editorial.load_reusable_editorial_output(self.context(), cached_disabled,
                                                         root / "reject_2", web_search_enabled=True)
            # 历史回执未记录策略（旧版缓存）→ 权限未知，拒绝
            cached_legacy = self.seed_cache(root, receipt_extra={"web_search_enabled": None},
                                            name="cached_legacy")
            with self.assertRaisesRegex(ValueError, "unrecorded"):
                editorial.load_reusable_editorial_output(self.context(), cached_legacy,
                                                         root / "reject_3", web_search_enabled=False)
            # 匹配的启用模式可以复用（含研究证据）
            loaded, receipt = editorial.load_reusable_editorial_output(
                self.context(), cached_enabled, root / "replay_enabled", web_search_enabled=True)
            self.assertEqual(receipt["status"], "REUSED_COMPLETED_MODEL_RESPONSE")
            self.assertEqual(len(loaded["term_research"]), 1)

    def test_replay_rejects_research_evidence_when_search_disabled(self):
        """策略标记一致（都为禁用）但缓存答案携带 term_research → 拒绝复用。"""
        research_answer = {"updates": [], "term_research": [
            {"query": "シャニマス", "finding": "spelling", "source_title": "official",
             "source_url": "https://example.com", "supports_candidate": True}],
            "remaining_human_questions": [], "summary": "ok"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cached = self.seed_cache(root, answer=research_answer)
            with self.assertRaisesRegex(ValueError, "web search disabled"):
                editorial.load_reusable_editorial_output(self.context(), cached,
                                                         root / "reject", web_search_enabled=False)

    def test_replay_rejects_historical_tool_events_and_search_use_when_disabled(self):
        """空 term_research 不能掩盖缓存回执中的工具事件或搜索调用。"""
        invalid_receipts = [
            {"unauthorized_tool_event_types": ["command_execution"]},
            {"web_search_call_count": 1},
            {"web_search_events": [{"type": "web_search", "query": "public term"}]},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, extra in enumerate(invalid_receipts):
                with self.subTest(receipt=extra):
                    cached = self.seed_cache(root, receipt_extra=extra, name=f"cached_{index}")
                    with self.assertRaisesRegex(ValueError, "tool|search|use"):
                        editorial.load_reusable_editorial_output(
                            self.context(), cached, root / f"reject_{index}",
                            web_search_enabled=False)


class ReceiptTerminalStatusTests(unittest.TestCase):
    """异常回执不得保留 STARTED：按执行阶段写 FAILED 或 UNKNOWN_REQUEST_STATE。"""

    def context(self):
        return {"scope": {"batch": "test"}, "events": [], "full_asr": {}, "asr_status": {}}

    def test_nonzero_returncode_records_failed_not_started(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            def failing_run(argv, **kwargs):
                return SimpleNamespace(returncode=1)
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run", side_effect=failing_run):
                with self.assertRaises(RuntimeError):
                    editorial.invoke_editor(self.context(), run_dir, None, 30,
                                            max_estimated_tokens=100000)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "FAILED")
            self.assertNotEqual(receipt["status"], "STARTED")
            self.assertIn("returncode", receipt)
            self.assertEqual(receipt["returncode"], 1)
            self.assertTrue(receipt["model_request_may_have_been_sent"])

    def test_timeout_records_unknown_request_state_and_possible_send(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            import subprocess as subprocess_module
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run",
                                 side_effect=subprocess_module.TimeoutExpired(cmd=["codex"], timeout=30)):
                with self.assertRaises(subprocess_module.TimeoutExpired):
                    editorial.invoke_editor(self.context(), run_dir, None, 30,
                                            max_estimated_tokens=100000)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "UNKNOWN_REQUEST_STATE")
            self.assertTrue(receipt["model_request_may_have_been_sent"])
            self.assertNotIn("returncode", receipt)

    def test_explicit_terminal_status_is_preserved_on_exception(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run",
                                 side_effect=EditorialWebSearchBoundaryTests().fake_run_with_event(
                                     "command_execution")):
                with self.assertRaises(RuntimeError):
                    editorial.invoke_editor(self.context(), run_dir, None, 30,
                                            max_estimated_tokens=100000, web_search_enabled=True)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "FAILED_UNAUTHORIZED_TOOL_USE")


class EditorialWebSearchBoundaryTests(unittest.TestCase):
    def context(self):
        return {"scope": {"batch": "test", "start_ms": 0, "end_ms": 1000,
                          "duration_seconds": 1.0, "human_review_windows": []},
                "events": [{"id": "cue-1", "ja": "公開作品名の候補", "zh": "待译",
                            "review_only": False}],
                "full_asr": {}, "asr_status": {}}

    def fake_run_with_event(self, event_type, query=None, term_research=None):
        def run(argv, **kwargs):
            output = Path(argv[argv.index("--output-last-message") + 1])
            output.write_text(json.dumps({"updates": [], "term_research": term_research or [],
                                          "remaining_human_questions": [], "summary": "ok"}),
                              encoding="utf-8")
            item = {"type": event_type}
            if query:
                item["query"] = query
            if event_type:
                kwargs["stdout"].write(json.dumps({"item": item}, ensure_ascii=False) + "\n")
            return SimpleNamespace(returncode=0)
        return run

    def test_editorial_enables_only_scoped_search_and_records_actual_event(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            context = self.context()
            prompt = editorial.prompt_for(context, web_search_enabled=True)
            self.assertIn("short queries", prompt)
            self.assertIn("never search a full cue", prompt)
            self.assertIn("spelling only", prompt)
            fake = self.fake_run_with_event("web_search", "シャニマス 公式 キャラクター名")
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run", side_effect=fake) as run_mock:
                editorial.invoke_editor(context, run_dir, None, 30, max_estimated_tokens=100000,
                                        web_search_enabled=True)

            argv = run_mock.call_args.args[0]
            self.assertIn("tools.web_search=true", argv)
            self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["web_search_call_count"], 1)
            self.assertEqual(receipt["web_search_events"][0]["query"],
                             "シャニマス 公式 キャラクター名")
            self.assertEqual(receipt["unauthorized_tool_event_types"], [])
            self.assertEqual(receipt["web_search"], "enabled_for_public_terminology_only")

    def test_editorial_rejects_non_search_tool_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run",
                                 side_effect=self.fake_run_with_event("command_execution")):
                with self.assertRaisesRegex(RuntimeError, "other than web_search"):
                    editorial.invoke_editor(self.context(), run_dir, None, 30,
                                            max_estimated_tokens=100000, web_search_enabled=True)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "FAILED_UNAUTHORIZED_TOOL_USE")
            self.assertEqual(receipt["unauthorized_tool_event_types"], ["command_execution"])

    def test_editorial_default_disables_search_in_prompt_and_argv(self):
        """Real05 default: no search authorization in the prompt, tools.web_search=false
        in the argv, and the receipt records the disabled policy."""
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            context = self.context()
            prompt = editorial.prompt_for(context)
            self.assertIn("Web research is disabled for this run", prompt)
            self.assertNotIn("Limited web_search is authorized", prompt)
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run",
                                 side_effect=self.fake_run_with_event(None)) as run_mock:
                editorial.invoke_editor(context, run_dir, None, 30, max_estimated_tokens=100000)
            argv = run_mock.call_args.args[0]
            self.assertIn("tools.web_search=false", argv)
            self.assertNotIn("tools.web_search=true", argv)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["web_search_enabled"], False)
            self.assertEqual(receipt["web_search"], "disabled_for_this_run")
            self.assertEqual(receipt["status"], "COMPLETED")

    def test_editorial_rejects_web_search_event_and_research_when_disabled(self):
        """Fail-closed with search OFF: a web_search tool event or a non-empty
        term_research answer both void the stage."""
        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary) / "editorial_run"
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run",
                                 side_effect=self.fake_run_with_event("web_search", "シャニマス 検索")):
                with self.assertRaisesRegex(RuntimeError, "web search was disabled"):
                    editorial.invoke_editor(self.context(), run_dir, None, 30,
                                            max_estimated_tokens=100000)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "FAILED_UNAUTHORIZED_TOOL_USE")
            self.assertEqual(receipt["unauthorized_tool_event_types"], ["web_search"])

            run_dir = Path(temporary) / "editorial_run_research"
            with patch.object(editorial.shutil, "which", return_value="/tmp/codex"), \
                    patch.object(editorial.subprocess, "run", side_effect=self.fake_run_with_event(
                        None, term_research=[{"query": "シャニマス", "finding": "x",
                                              "source_title": "x", "source_url": "https://x",
                                              "supports_candidate": True}])):
                with self.assertRaisesRegex(ValueError, "web search was disabled"):
                    editorial.invoke_editor(self.context(), run_dir, None, 30,
                                            max_estimated_tokens=100000)
            receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "FAILED_RESEARCH_WITHOUT_SEARCH_AUTHORIZATION")


if __name__ == "__main__":
    unittest.main()

