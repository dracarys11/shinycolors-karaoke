"""Offline tests for the Production Fast P0 draft builder (zero model calls)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'config'))
import production_fast_draft as pfd  # noqa: E402


def make_fast_ja_dir(root, utterances, windows, name='fast_ja'):
    d = root / name
    d.mkdir(parents=True)
    jobs = [dict(part=p + 1, start=s, end=e) for p, (s, e) in enumerate(windows)]
    (d / 'manifest.json').write_text(json.dumps(dict(
        jobs=jobs, source_duration_seconds=windows[-1][1],
        source_start_offset_seconds=1000.0, chunk_duration_seconds=65.0,
        overlap_seconds=10.0), ensure_ascii=False))
    (d / 'transcript.json').write_text(json.dumps(dict(
        utterances=[dict(ja=j, source_part=p + 1, source_index=i, status='VALIDATED',
                         seam_status='NONE') for i, (j, p) in enumerate(utterances)],
        ), ensure_ascii=False), encoding='utf-8')
    (d / 'summary_receipt.json').write_text(json.dumps(dict(
        model='gemini-3.8-flash-low', status='COMPLETED_WITH_PENDING_SEAMS',
        total_utterances=len(utterances),
        seam_audit=dict(total_pending_seams=1, total_dropped_duplicates=0)),
        ensure_ascii=False), encoding='utf-8')
    return d


make_fast_ja_dir.counter = 0


def sample_base():
    events = [
        dict(id='fw-001', start_ms=1000000, end_ms=1004000, ja='今日はいい天気ですね',
             zh='今天天气真好呢', evidence={}, agent_decision=dict(risk='low', reason='一致'),
             must_review=False, sample=False, protected_human=False,
             exclude_from_srt=False, review_only=False),
        dict(id='fw-002', start_ms=1005000, end_ms=1010000, ja='そうですね、散歩に行きましょう',
             zh='是啊，去散步吧', evidence={}, agent_decision=dict(risk='low', reason='一致'),
             must_review=False, sample=False, protected_human=False,
             exclude_from_srt=False, review_only=False),
        dict(id='fw-003', start_ms=1012000, end_ms=1018000, ja='公園の桜が咲いています',
             zh='公园的樱花开了', evidence={}, agent_decision=dict(risk='high', reason='可能漏句'),
             must_review=True, sample=False, protected_human=False,
             exclude_from_srt=False, review_only=False),
    ]
    return dict(events=events, batch='TEST', run_id='r1')


class ProductionFastDraftTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _build(self, base, utterances, windows, updates=None, origin_ms=1000000, end_ms=1020000):
        base_path = self.tmp / 'review_base.json'
        base_path.write_text(json.dumps(base, ensure_ascii=False), encoding='utf-8')
        fj = make_fast_ja_dir(self.tmp, utterances, windows,
                              name=f'fast_ja_{make_fast_ja_dir.counter}')
        make_fast_ja_dir.counter += 1
        updates_path = None
        if updates is not None:
            updates_path = self.tmp / 'editorial_result.json'
            updates_path.write_text(json.dumps(dict(machine_updates=updates,
                                                    remaining_human_questions=[
                                                        dict(event_id='fw-003', question='q44')]),
                                                 ensure_ascii=False), encoding='utf-8')
        audio = self.tmp / 'audio.wav'
        import wave
        with wave.open(str(audio), 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b'\x00' * 16000 * 2)
        out = self.tmp / 'out'
        manifest = pfd.build(base_path, fj, updates_path, audio, origin_ms, end_ms,
                             out, 'TEST_DRAFT', 'run-x')
        return out, manifest

    def test_cues_align_to_fw_axis_and_srt_round_trip(self):
        base = sample_base()
        utterances = [('今日はいい天気ですね', 0), ('そうですね、散歩に行きましょう', 0),
                      ('公園の桜が咲いています', 0)]
        out, manifest = self._build(base, utterances, [(0.0, 65.0), (55.0, 120.0)])
        cues = json.loads((out / 'draft_cues.json').read_text())
        self.assertEqual(3, len(cues))
        self.assertEqual({c['kind'] for c in cues}, {'fast_ja'})
        for cue in cues:
            self.assertTrue(any(a.startswith('fw-') for a in cue['anchor_ids']))
            self.assertGreaterEqual(cue['start_ms'], 1000000)
            self.assertLessEqual(cue['end_ms'], 1018000)
        for name in ('draft_ja.srt', 'draft_zh.srt', 'draft_bilingual.srt'):
            text = (out / name).read_text()
            parsed = pfd.parse_srt(text)
            self.assertEqual(3, len(parsed), name)
            for cue in parsed:
                self.assertLess(cue['start_ms'], cue['end_ms'])
        bi = pfd.parse_srt((out / 'draft_bilingual.srt').read_text())
        self.assertEqual(2, len(bi[0]['lines']))
        self.assertEqual({c['kind'] for c in cues}, {'fast_ja'})
        self.assertEqual(3, len(manifest['cue_map']))
        first = manifest['cue_map']['pf-001']
        self.assertTrue(first['estimated_alignment'])

    def test_fw_only_anchor_becomes_flagged_cue(self):
        base = sample_base()
        utterances = [('今日はいい天気ですね', 0), ('そうですね、散歩に行きましょう', 0)]
        out, _ = self._build(base, utterances, [(0.0, 65.0)])
        cues = json.loads((out / 'draft_cues.json').read_text())
        fw_only = [c for c in cues if c['kind'] == 'fw_only']
        self.assertEqual(1, len(fw_only))
        self.assertEqual('公園の桜が咲いています', fw_only[0]['ja'])
        risks = json.loads((out / 'draft_risks.json').read_text())
        self.assertTrue(any(i['code'] == 'fw_only_anchor' for i in risks['remaining_issues']))

    def test_translation_updates_apply_and_two_channels_are_separate(self):
        base = sample_base()
        utterances = [('今日はいい天気ですね', 0), ('そうですね、散歩に行きましょう', 0),
                      ('公園の桜が咲いています', 1)]
        updates = [
            dict(id='fw-001', before=dict(ja=base['events'][0]['ja'], zh=''),
                 after=dict(ja=base['events'][0]['ja'], zh='今天天气真好呢'),
                 reason='补译', evidence_refs=[], requires_human=True,
                 human_question='语气是否为疑问？'),
            dict(id='fw-002', before=dict(ja=base['events'][1]['ja'], zh=''),
                 after=dict(ja=base['events'][1]['ja'], zh='是啊，去散步吧'),
                 reason='补译', evidence_refs=[], requires_human=False, human_question=''),
        ]
        out, _ = self._build(base, utterances, [(0.0, 65.0)], updates=updates)
        risks = json.loads((out / 'draft_risks.json').read_text())
        self.assertEqual(1, len(risks['cue_questions']))
        self.assertEqual('语气是否为疑问？', risks['cue_questions'][0]['question'])
        self.assertTrue(risks['cue_questions'][0]['cue_id'])
        remaining = [i for i in risks['remaining_issues'] if i['code'] == 'editorial_remaining_question']
        self.assertEqual(1, len(remaining))
        zh_cues = pfd.parse_srt((out / 'draft_zh.srt').read_text())
        self.assertEqual('今天天气真好呢', zh_cues[0]['lines'][0])
        # 阶段4：疑问必须接到交付页显示（must_review + 页面 risk 字段）
        base_data = json.loads((out / 'workbench/workbench_data.json').read_text())
        flagged = [e for e in base_data['rows'] if e['must_review']]
        self.assertEqual(1, len(flagged))
        self.assertTrue(any(f.startswith('cue_question:') for f in flagged[0]['content_risk_flags']))
        self.assertIn('语气是否为疑问？', flagged[0]['agent_decision']['reason'])

    def test_batch_cue_questions_channel_without_updates(self):
        base = sample_base()
        utterances = [('公園の桜が咲いています', 0)]
        out, _ = self._build(base, utterances, [(0.0, 65.0)])
        risks = json.loads((out / 'draft_risks.json').read_text())
        self.assertEqual(1, len(risks['cue_questions']))
        self.assertEqual('fw-003', risks['cue_questions'][0]['source_event_id'])

    def test_missing_zh_gets_placeholder_not_fabrication(self):
        base = sample_base()
        for e in base['events']:
            e['zh'] = ''
        utterances = [('今日はいい天気ですね', 0)]
        out, _ = self._build(base, utterances, [(0.0, 65.0)])
        zh_text = (out / 'draft_zh.srt').read_text()
        self.assertFalse(zh_text.strip())
        bi_text = (out / 'draft_bilingual.srt').read_text()
        self.assertNotIn(pfd.ZH_PLACEHOLDER, bi_text)
        workbench = json.loads((out / 'workbench/workbench_data.json').read_text())
        self.assertTrue(all(row['zh'] == pfd.ZH_PLACEHOLDER for row in workbench['rows']))
        self.assertNotIn('今天天气', bi_text)

    def test_stable_cue_ids_across_rebuild(self):
        base = sample_base()
        utterances = [('今日はいい天気ですね', 0), ('そうですね、散歩に行きましょう', 0),
                      ('公園の桜が咲いています', 0)]
        out1, m1 = self._build(base, utterances, [(0.0, 65.0), (55.0, 120.0)])
        out2, m2 = self._build(base, utterances, [(0.0, 65.0), (55.0, 120.0)])
        self.assertEqual(list(m1['cue_map']), list(m2['cue_map']))

    def test_render_page_contains_new_entry_points_and_gold_export_untouched(self):
        base = sample_base()
        utterances = [('今日はいい天気ですね', 0)]
        out, _ = self._build(base, utterances, [(0.0, 65.0)])
        page = (out / 'review.html').read_text()
        self.assertIn('workbench/review.html', page)
        self.assertTrue((out / 'workbench/core.js').is_file())
        self.assertTrue((out / 'workbench/extension.js').is_file())
        extension = (out / 'workbench/extension.js').read_text()
        self.assertIn('DraftExport.validate', extension)
        self.assertIn('DraftExport.srt', extension)
        self.assertNotIn('__BASE_JSON__', page)

