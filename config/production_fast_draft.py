"""Production Fast P0 draft builder: FW axis + Fast-JA text + cached translation -> editable bilingual draft.

Deterministic, offline, no model calls. Fast-JA text carries no timestamps: the coarse
timeline is produced by m2_v2_core.align_many against FW word-timed anchor events and is
marked estimated_alignment everywhere. Translation content is only ever reused from
existing real receipts (review-base zh fields and/or editorial machine_updates); this
module never calls a translation model.

Work-draft outputs are ordinary production artifacts: no Gold, HumanAccepted or
whole-batch acceptance is required or produced, no partial-feedback envelope is used,
and the outputs live outside every Gold freeze import path.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'config'))
import m2_v2_core  # noqa: E402
from qa_agent_runtime import sha as sha256_file, save  # noqa: E402

RISKS_SCHEMA = 'production-fast-draft-risks-1'
MANIFEST_SCHEMA = 'production-fast-run-manifest-1'
PAGE_SCHEMA = 'm2-qa-agent-review-1'
ZH_PLACEHOLDER = '［待翻译］'


def save_json(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    save(path, value)


def stamp(ms):
    sec, milli = divmod(int(ms), 1000)
    minute, sec = divmod(sec, 60)
    hour, minute = divmod(minute, 60)
    return f'{hour:02}:{minute:02}:{sec:02},{milli:03}'


def srt_text(cues, mode):
    """Draft SRT projection. mode: 'ja' | 'zh' | 'bilingual'.

    Missing Chinese is shown in the editor only. Chinese-only export skips it,
    while bilingual export keeps the Japanese cue and its timing.
    """
    blocks = []
    for cue in cues:
        zh = cue['zh'].strip()
        if zh in (ZH_PLACEHOLDER, '[待翻译]'):
            zh = ''
        if mode == 'zh' and not zh:
            continue
        i = len(blocks) + 1
        if mode == 'ja':
            body = cue['ja']
        elif mode == 'zh':
            body = zh
        else:
            body = cue['ja'] + ('\n' + zh if zh else '')
        blocks.append(f"{i}\n{stamp(cue['start_ms'])} --> {stamp(cue['end_ms'])}\n{body}")
    return '\n\n'.join(blocks) + '\n'


def parse_srt(text):
    cues = []
    for block in text.strip().split('\n\n'):
        lines = block.splitlines()
        times = lines[1].split('-->')
        start = _ms(times[0].strip().replace(',', '.'))
        end = _ms(times[1].strip().replace(',', '.'))
        cues.append(dict(start_ms=start, end_ms=end, lines=lines[2:]))
    return cues


def _ms(st):
    hh, mm, rest = st.split(':')
    sec, milli = (rest.split('.') + ['0'])[:2]
    return ((int(hh) * 60 + int(mm)) * 60 + int(sec)) * 1000 + int(milli.ljust(3, '0')[:3])


def apply_translation_updates(events_by_id, updates):
    """Merge editorial machine_updates (after.ja/after.zh) onto anchor events.

    Returns (applied_count, cue_questions) where cue_questions is the per-cue channel:
    updates that carry requires_human/human_question. remaining_human_questions of the
    same receipt are a separate channel and are never merged here.
    """
    applied, questions = 0, []
    for u in updates or []:
        ev = events_by_id.get(u.get('id'))
        if ev is None:
            continue
        after = u.get('after') or {}
        if after.get('ja'):
            ev['ja'] = after['ja']
        if after.get('zh'):
            ev['zh'] = after['zh']
        applied += 1
        if u.get('requires_human') or u.get('human_question'):
            questions.append(dict(source_event_id=u['id'],
                                  question=u.get('human_question') or '',
                                  reason=u.get('reason') or ''))
    return applied, questions


def load_fast_ja(fast_ja_dir, origin_ms):
    """Load utterances + per-part chunk windows; give every utterance a coarse
    chunk-estimate span in source ms (Fast-JA text has no timestamps)."""
    fast_ja_dir = Path(fast_ja_dir)
    transcript = json.loads((fast_ja_dir / 'transcript.json').read_text())
    manifest = json.loads((fast_ja_dir / 'manifest.json').read_text())
    receipt = json.loads((fast_ja_dir / 'summary_receipt.json').read_text())
    windows = {job['part']: (job['start'], job['end']) for job in manifest['jobs']}
    records = []
    for i, utt in enumerate(transcript['utterances']):
        start_local, end_local = windows.get(utt.get('source_part'), (0.0, manifest.get('source_duration_seconds', 0.0)))
        records.append(dict(id=f'fja-{i:03d}', text=utt.get('ja', ''),
                            start_ms=origin_ms + int(round(start_local * 1000)),
                            end_ms=origin_ms + int(round(end_local * 1000)),
                            precision='chunk_estimate', fast_ja_index=i,
                            source_part=utt.get('source_part'),
                            seam_status=utt.get('seam_status')))
    return records, receipt, manifest


def allocate_anchor_time(anchor, entries):
    """Split one anchor's time across its mapped records by char share, in utterance
    order; leftover anchor time is appended to the last record so the axis stays
    continuous. entries: [(record_order, record_id, chars)] -> {record_id: (s,e)}."""
    total = sum(chars for _, _, chars in entries)
    out = {}
    t = anchor['start_ms']
    span = anchor['end_ms'] - anchor['start_ms']
    for k, (_, rid, chars) in enumerate(sorted(entries)):
        if total <= 0:
            share = span / len(entries)
        else:
            share = span * chars / total
        if k == len(entries) - 1:
            out[rid] = (int(round(t)), anchor['end_ms'])
        else:
            out[rid] = (int(round(t)), int(round(t + share)))
        t += share
    return out


def build_cues(anchors, records, linked, orphans):
    """One cue per Fast-JA utterance (primary) plus one cue per FW anchor no utterance
    covered (fw_only, so known speech is never silently dropped)."""
    anchors_by_id = {a['id']: a for a in anchors}
    by_id = {r['id']: r for r in records}
    order = {r['id']: i for i, r in enumerate(records)}
    rec_anchors = {r['id']: [] for r in records}
    rec_spans = {}
    for aid in sorted(anchors_by_id, key=lambda a: anchors_by_id[a]['start_ms']):
        block = linked.get(aid) or {}
        entries = []
        for link in block.get('links', []):
            rec_anchors[link['record_id']].append(aid)
            entries.append((order[link['record_id']], link['record_id'],
                            link['char_end'] - link['char_start']))
        if entries:
            alloc = allocate_anchor_time(anchors_by_id[aid], entries)
            for rid, span in alloc.items():
                rec_spans.setdefault(rid, []).append(span)
    cues = []
    for rec in records:
        spans = rec_spans.get(rec['id'])
        if not spans:
            continue
        aid_list = rec_anchors[rec['id']]
        zh = next((anchors_by_id[a]['zh'] for a in aid_list if anchors_by_id[a]['zh'].strip()), '')
        cues.append(dict(kind='fast_ja', fast_ja_index=rec['fast_ja_index'],
                         start_ms=min(s for s, _ in spans), end_ms=max(e for _, e in spans),
                         ja=rec['text'], zh=zh, anchor_ids=aid_list,
                         seam_status=rec['seam_status']))
    covered = {aid for aid in anchors_by_id if (linked.get(aid) or {}).get('links')}
    for aid in sorted(anchors_by_id, key=lambda a: anchors_by_id[a]['start_ms']):
        if aid in covered:
            continue
        a = anchors_by_id[aid]
        cues.append(dict(kind='fw_only', fast_ja_index=None, start_ms=a['start_ms'],
                         end_ms=a['end_ms'], ja=a['ja'], zh=a['zh'], anchor_ids=[aid],
                         seam_status=None))
    cues.sort(key=lambda c: (c['start_ms'], c['end_ms']))
    orphan_records = [by_id[o['id']] for o in orphans]
    return cues, orphan_records, covered


def cue_questions_for_batch(events):
    """Batch08-style per-cue channel: existing QA must_review decisions."""
    out = []
    for e in events:
        if e.get('must_review'):
            out.append(dict(source_event_id=e['id'],
                            question=(e.get('notes') or '').strip(),
                            reason=((e.get('agent_decision') or {}).get('reason') or 'must_review')))
    return out


def render_draft_page(base, out_dir, audio_path, *, evidence_dir=None, fast_ja_transcript=None):
    from review_ui_contract import render_working_base
    page = render_working_base(base, Path(out_dir)/'workbench', audio_path, evidence_dir=evidence_dir,
                               fast_ja_transcript=fast_ja_transcript)
    # Keep the old entry URL as a redirect, not a second editor.
    (Path(out_dir)/'review.html').write_text(
        '<meta charset="utf-8"><meta http-equiv="refresh" content="0;url=workbench/review.html">'
        '<a href="workbench/review.html">打开字幕工作台</a>', encoding='utf-8')
    return page


def build(review_base_path, fast_ja_dir, updates_path, audio_path, origin_ms, end_ms,
          out_dir, batch_label, run_id, render_page=True):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = json.loads(Path(review_base_path).read_text())
    anchors = [e for e in base['events']
               if not e.get('exclude_from_srt') and origin_ms <= e['start_ms'] < end_ms]
    events_by_id = {e['id']: e for e in base['events']}
    updates_applied, update_questions = 0, []
    if updates_path:
        editorial = json.loads(Path(updates_path).read_text())
        updates_applied, update_questions = apply_translation_updates(
            events_by_id, editorial.get('machine_updates'))
        remaining_questions = editorial.get('remaining_human_questions') or []
    else:
        remaining_questions = []
    records, fj_receipt, fj_manifest = load_fast_ja(fast_ja_dir, origin_ms)
    local = base.get('local_runner')
    if local and (base['audio_sha256'] != sha256_file(audio_path) or
                  (origin_ms, end_ms) != (base['source_start_ms'], base['source_end_ms'])):
        raise ValueError('本地底稿的音频或时间范围不匹配')
    anchor_dicts = [dict(id=e['id'], ja=e['ja'], zh=e.get('zh', '') or '',
                         start_ms=e['start_ms'], end_ms=e['end_ms'])
                    for e in anchors]
    linked, orphans = m2_v2_core.align_many(anchor_dicts, [dict(r) for r in records])
    cues, orphan_records, covered = build_cues(anchor_dicts, records, linked, orphans)
    anchors_by_id = {a['id']: a for a in anchor_dicts}
    for n, cue in enumerate(cues, 1):
        cue['cue_id'] = f'pf-{n:03d}'
    if updates_path:
        batch_questions = update_questions
    else:
        batch_questions = cue_questions_for_batch(anchors)
    anchor_to_cue = {aid: cue['cue_id'] for cue in cues for aid in cue['anchor_ids']}
    for q in batch_questions:
        q['cue_id'] = anchor_to_cue.get(q['source_event_id'])
    page_events = []
    question_by_cue = {}
    for q in batch_questions:
        if q.get('cue_id') and (q.get('question') or q.get('reason')):
            question_by_cue[q['cue_id']] = q
    for cue in cues:
        flags = []
        if cue['kind'] == 'fw_only':
            flags.append('fw_only_anchor_not_in_fast_ja')
        if cue['kind'] == 'fast_ja' and cue['seam_status'] not in (None, 'NONE'):
            flags.append(f"seam_status:{cue['seam_status']}")
        q = question_by_cue.get(cue['cue_id'])
        decision_reason = 'Fast-JA 文本经 align_many 估计粗轴；未经人工听音核验'
        decision_risk = 'draft_estimated_axis'
        if q:
            decision_risk = 'cue_question'
            decision_reason = (q.get('reason') or '') + (('；疑问：' + q['question']) if q.get('question') else '')
            flags.append('cue_question:' + (q.get('question') or q.get('reason') or '')[:120])
        ev = dict(id=cue['cue_id'], start_ms=cue['start_ms'], end_ms=cue['end_ms'],
                  ja=cue['ja'], zh=cue['zh'], protected_human=False,
                  exclude_from_srt=False, must_review=bool(q), sample=False,
                  review_only=False, review_confirmed_at=None,
                  acceptance='Candidate', quality_label='unjudged', notes='',
                  evidence=dict(fw='\n'.join(anchors_by_id[a]['ja'] for a in cue['anchor_ids'])),
                  memory=[], content_risk_flags=flags, content_risk_notes=[],
                  agent_decision=dict(risk=decision_risk, reason=decision_reason))
        if local and local != 'whisper':
            ev['evidence'] = {}
        if cue['kind'] == 'fast_ja' and not fj_receipt.get('runner'):
            ev['evidence']['agy_audio'] = cue['ja']
        page_events.append(ev)
    version = m2_v2_core.version(page_events)
    audio_sha = sha256_file(audio_path)
    page_base = dict(schema=PAGE_SCHEMA, batch=batch_label, run_id=run_id, version=version,
                     audio_sha256=audio_sha, audio_file='review_audio.wav',
                     audio_origin_ms=origin_ms, source_start_ms=origin_ms,
                     source_end_ms=end_ms, scribe_absent=bool(local), events=page_events)
    (out_dir / 'draft_cues.json').write_text(
        json.dumps(cues, ensure_ascii=False, indent=2), encoding='utf-8')
    (out_dir / 'draft_ja.srt').write_text(srt_text(cues, 'ja'), encoding='utf-8')
    (out_dir / 'draft_zh.srt').write_text(srt_text(cues, 'zh'), encoding='utf-8')
    (out_dir / 'draft_bilingual.srt').write_text(srt_text(cues, 'bilingual'), encoding='utf-8')
    if render_page:
        base_dir = Path(review_base_path).parent
        evidence_dir = base_dir if (base_dir/'raw').is_dir() else base_dir.parent
        render_draft_page(page_base, out_dir, audio_path, evidence_dir=evidence_dir,
                          fast_ja_transcript=Path(fast_ja_dir)/'transcript.json')
    seam_audit = fj_receipt.get('seam_audit') or {}
    remaining_issues = [dict(code='editorial_remaining_question',
                              detail=(q.get('question') or q.get('reason') or json.dumps(q, ensure_ascii=False)),
                              cue_id=anchor_to_cue.get(q.get('event_id') or q.get('source_event_id')))
                        for q in remaining_questions]
    for o in orphan_records:
        remaining_issues.append(dict(code='fast_ja_orphan_unaligned',
                                      detail=f"Fast-JA utterance {o['fast_ja_index']} 未对齐到任何 FW 锚点: {o['text'][:60]}",
                                      fast_ja_index=o['fast_ja_index']))
    for aid in sorted(anchors_by_id):
        if aid not in covered:
            remaining_issues.append(dict(code='fw_only_anchor', detail=f'FW 锚点 {aid} 无 Fast-JA 覆盖', cue_ids=[aid]))
    if seam_audit.get('total_pending_seams'):
        remaining_issues.append(dict(code='fast_ja_pending_seams',
                                      detail=f"接缝待决 {seam_audit['total_pending_seams']} 处（宁重不漏保留双方）"))
    risks = dict(schema=RISKS_SCHEMA, batch=batch_label, run_id=run_id,
                 audio_sha256=audio_sha,
                 cue_questions=batch_questions,
                 remaining_issues=remaining_issues,
                 alignment=dict(utterances_total=len(records), mapped=len(records) - len(orphan_records),
                                orphans=len(orphan_records),
                                fw_only_anchors=sorted(a for a in anchors_by_id if a not in covered),
                                seam_pending=seam_audit.get('total_pending_seams', 0),
                                estimated_alignment=True),
                 disclaimers=dict(audio_verified=False, human_accepted=False,
                                  timing='估计粗轴，非声学 Gold；人工可直接修改'))
    save_json(out_dir / 'draft_risks.json', risks)
    outputs = {p.name: sha256_file(p) for p in sorted(out_dir.iterdir()) if p.is_file()}
    manifest = dict(
        schema=MANIFEST_SCHEMA, batch=batch_label, run_id=run_id,
        status='PRODUCTION_FAST_DRAFT_BUILT',
        inputs=dict(review_base=str(review_base_path), review_base_sha256=sha256_file(review_base_path),
                    fast_ja_dir=str(fast_ja_dir),
                    fast_ja_receipt=str(Path(fast_ja_dir) / 'summary_receipt.json'),
                    translation_updates=(str(updates_path) if updates_path else None),
                    audio=str(audio_path), audio_sha256=audio_sha,
                    origin_ms=origin_ms, end_ms=end_ms),
        stages=[
            dict(stage='fast_ja', mode='REUSED_CACHED_RECEIPT', model=fj_receipt.get('model'),
                 receipt=str(Path(fast_ja_dir) / 'summary_receipt.json'),
                 receipt_status=fj_receipt.get('status'), utterances=len(records),
                 seam_pending=seam_audit.get('total_pending_seams', 0)),
            dict(stage='alignment', tool='m2_v2_core.align_many', anchors=len(anchor_dicts),
                 records=len(records), orphans=len(orphan_records), estimated=True),
            dict(stage='translation', mode='REUSED_CACHED_RECEIPT',
                 updates_applied=updates_applied,
                 source=('editorial machine_updates: ' + str(updates_path)) if updates_path
                 else 'review_base events zh (existing real receipts)'),
            dict(stage='srt_build', outputs=['draft_ja.srt', 'draft_zh.srt', 'draft_bilingual.srt'])],
        cue_map={cue['cue_id']: dict(srt_index=n, kind=cue['kind'],
                                     fast_ja_index=cue['fast_ja_index'],
                                     anchor_ids=cue['anchor_ids'],
                                     start_ms=cue['start_ms'], end_ms=cue['end_ms'],
                                     estimated_alignment=True)
                 for n, cue in enumerate(cues, 1)},
        outputs=outputs,
        page=dict(schema='speaker-workbench-v2', version=version, rendered=render_page, entry='workbench/review.html'),
        isolation=dict(gold_freeze_import='分离：本目录不在任何 Gold/deliverables 冻结路径',
                       partial_envelope='未使用；工作稿为普通产物，不依赖 partial 反馈信封',
                       negative_tests='tests/test_production_fast_draft.py 验证 validate_feedback 与 freeze 拒绝草稿记录'),
        disclaimers=dict(audio_verified=False, human_accepted=False,
                         translation='复用既有真实回执，本轮零翻译模型调用',
                         timing='估计粗轴'))
    save_json(out_dir / 'run_manifest.json', manifest)
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--review-base', required=True)
    ap.add_argument('--fast-ja-dir', required=True)
    ap.add_argument('--translation-updates', default=None)
    ap.add_argument('--audio', required=True)
    ap.add_argument('--origin-ms', type=int, required=True)
    ap.add_argument('--end-ms', type=int, required=True)
    ap.add_argument('--out-dir', required=True)
    ap.add_argument('--batch-label', default='PRODUCTION_FAST_P0')
    ap.add_argument('--run-id', required=True)
    ap.add_argument('--no-page', action='store_true')
    args = ap.parse_args()
    manifest = build(args.review_base, args.fast_ja_dir, args.translation_updates,
                     args.audio, args.origin_ms, args.end_ms, args.out_dir,
                     args.batch_label, args.run_id, render_page=not args.no_page)
    print(json.dumps(dict(out_dir=args.out_dir, cues=len(manifest['cue_map']),
                          status=manifest['status']), ensure_ascii=False))


if __name__ == '__main__':
    main()
