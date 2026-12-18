"""Minimal single-revision learning loop beside the frozen Gold Memory.

Records one real human revision (original ASR candidates + finally adopted
text), serves it back through the same retrieval channel used for final_gold,
and never promotes a single revision into a global replacement rule.
"""
import difflib
import hashlib
import json
from pathlib import Path

from asr_anomaly_detector import text_at
from m2_v2_core import norm

SCHEMA='m2-gold-memory-learning-1'


def object_hash(obj):
    return hashlib.sha256(json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def build_learning_case(memory, sources, *, batch, event_id, note):
    """Extract one real human revision from verified memory layers.

    Requires a genuine human_feedback -> final_gold difference for the event so
    intermediate agreement can never be recorded as a revision.
    """
    case=next((c for c in memory['cases'] if c['batch']==batch and c['event_id']==event_id),None)
    if case is None:
        raise ValueError(f'No verified memory case for {batch}:{event_id}')
    if not case['lineage_differences']['human_feedback']:
        raise ValueError(f'{batch}:{event_id} has no real human revision to learn from')
    final=case['layers']['final_gold']
    feedback=case['layers']['human_feedback']['value']
    start,end=final['start_ms'],final['end_ms']
    if not sources['origin_ms']<=start<end<=sources['end_ms']:
        raise ValueError('Revision time range is outside the supplied ASR sources')
    candidates={}
    for engine in ('fw','qwen','scribe'):
        records=sources['records'].get(engine)
        if records is None:continue
        candidates[engine]=text_at(records,start,end)
    if not candidates:
        raise ValueError('No original ASR candidates overlap the revision range')
    return {'schema':SCHEMA,'case_id':f'learned:{batch}:{event_id}:{object_hash(final)[:12]}',
            'batch':batch,'event_id':event_id,'start_ms':start,'end_ms':end,
            'original_asr_candidates':candidates,
            'human_feedback':{'ja':feedback.get('ja'),'zh':feedback.get('zh'),
                              'source':case['layers']['human_feedback']['source']},
            'final_adopted':{'ja':final['ja'],'zh':final['zh'],'source':final['source'],
                             'freeze_decision_source':final['freeze_decision_source']},
            'note':note,'automatic_global_replacement_enabled':False,
            'recorded_from_verified_memory':True}


def save_case(store_path, case):
    store_path=Path(store_path)
    if store_path.exists():
        existing={row['case_id'] for row in load_cases(store_path)}
        if case['case_id'] in existing:
            raise ValueError('Learning case already recorded; no silent overwrite')
    with store_path.open('a',encoding='utf-8') as f:
        f.write(json.dumps(case,ensure_ascii=False)+'\n')
    return case


def load_cases(store_path):
    rows=[]
    for line in Path(store_path).read_text(encoding='utf-8').splitlines():
        if line.strip():rows.append(json.loads(line))
    ids=[r['case_id'] for r in rows]
    if len(ids)!=len(set(ids)):
        raise ValueError('Duplicate learning case IDs in store')
    return rows


def _longest_common_run(a,b):
    match=difflib.SequenceMatcher(None,a,b,autojunk=False).find_longest_match(0,len(a),0,len(b)
    ) if (a and b) else None
    return match.size if match else 0


def retrieve_cases(cases, query, *, exclude_batch=None, limit=2, min_common_run=6):
    """Hit only when the query shares a >=6-char contiguous phrasing with the
    recorded revision context (final text, human draft or original ASR candidates).
    Function-word bigram overlap alone must not surface a case."""
    q=norm(query)
    qgrams={q[i:i+2] for i in range(max(0,len(q)-1))}
    scored=[]
    for case in cases:
        if case['batch']==exclude_batch:continue
        parts=[case['final_adopted']['ja'],case['human_feedback']['ja']]
        parts+=list(case['original_asr_candidates'].values())
        best_run,best_text=0,''
        for part in parts:
            if not part:continue
            run=_longest_common_run(q,norm(part))
            if run>best_run:best_run,best_text=run,part
        if best_run<min_common_run:continue
        text=norm(' '.join(x for x in parts if x))
        grams={text[i:i+2] for i in range(max(0,len(text)-1))}
        shared=len(qgrams & grams)
        score=2*shared/max(1,len(qgrams)+len(grams))
        scored.append((best_run,score,case['case_id'],{'case_id':case['case_id'],'score':score,
                        'longest_common_run_chars':best_run,
                        'batch':case['batch'],'event_id':case['event_id'],
                        'final_gold':{'ja':case['final_adopted']['ja'],'zh':case['final_adopted']['zh'],
                                      'source':case['final_adopted']['source']},
                        'original_asr_candidates':case['original_asr_candidates'],
                        'use_limit':'Single real human revision; contextual example only, never a global replacement rule.'}))
    ranked=[x[3] for x in sorted(scored,key=lambda x:(-x[0],-x[1],x[2]))[:limit]]
    return ranked


def augment_tasks(tasks, cases, *, exclude_batch, limit=2):
    """Expose learned cases through the same gold_memory channel the validator already trusts.

    Retrieval runs per evidence source so a long multi-source query cannot
    soft-match everything; tasks without a real hit stay unchanged.
    """
    augmented=[]
    for task in tasks:
        hits=[]
        seen=set()
        for record in task['evidence']:
            for hit in retrieve_cases(cases,record['text'],exclude_batch=exclude_batch,limit=limit):
                if hit['case_id'] not in seen:
                    seen.add(hit['case_id']);hits.append(hit)
        updated=dict(task)
        updated.pop('learning_cases_applied',None)
        if hits[:limit]:
            top=hits[:limit]
            merged=list(task['gold_memory'])+[h for h in top if h['case_id'] not in
                                              {g['case_id'] for g in task['gold_memory']}]
            updated['gold_memory']=merged
            updated['learning_cases_applied']=[h['case_id'] for h in top]
        augmented.append(updated)
    return augmented


def review_learning_hints(stage, query='', *, enabled=True, limit=2):
    """Reversible failure/correction staging; never published Gold Memory.

    Blind Fast-JA receives only structural rules, never prior answer text.
    Editorial/QA retrieve a small number of lexically relevant cases.
    """
    if not enabled:
        return []
    path=Path(__file__).resolve().parents[1]/'projects/real05_learning_20261104/learning_candidates.json'
    if not path.exists():
        return []
    categories=({'SEGMENTATION_ERROR'} if stage=='fast-ja' else
                {'ASR_ERROR','SEGMENTATION_ERROR','TIMING_ERROR','DUPLICATE_OR_OVERLAP'} if stage=='supervisor' else
                {'TRANSLATION_ERROR','TERMINOLOGY','WORKFLOW_ERROR'})
    out=[];seen=set();q=norm(query)
    for sample in json.loads(path.read_text(encoding='utf-8')).get('samples',[]):
        if sample.get('category') not in categories or not sample.get('rule'):
            continue
        texts=[str((sample.get(k) or {}).get('ja','')) for k in ('before','after')]
        if stage!='fast-ja' and not any(_longest_common_run(q,norm(t))>=6 for t in texts):
            continue
        if sample['rule'] in seen:
            continue
        seen.add(sample['rule'])
        hint={'sample_id':sample['sample_id'],'category':sample['category'],
              'rule':sample['rule'],'status':sample['status'],
              'use_limit':'Review learning candidate, not Gold; never infer audio truth, acceptance or exact timing.',
              'source':sample.get('source'), 'uncertainty':sample.get('uncertainty','')}
        if stage!='fast-ja':
            hint['before']=sample.get('before');hint['after']=sample.get('after')
        out.append(hint)
        if len(out)>=min(limit,2):break
    return out
