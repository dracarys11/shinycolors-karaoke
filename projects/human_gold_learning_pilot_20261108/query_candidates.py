"""Read the v3 SQLite contract. Filtered contextual candidates, never publication."""
import argparse,copy,json,re,sys,sqlite3
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'config'))
import memory_ingestion_contract as mc
import run_qa_agent as qa
DEFAULT_MEMORY=Path(__file__).parent/'candidate_memory_v3.json'
UNRESOLVED=re.compile(r'待核|待校订|待校訂|待确认|待確認|待补|待補|未确认|未確認|要確認|TODO|TBD',re.I)
REJECTED={'rejected','bad','incorrect','misleading','unresolved','pending','failed','exclude','material_error','severe_error'}

def inspect_case(case):
 label=str(case.get('review_quality_label','unjudged')).lower()
 target=case.get('after') or {};limit=(case.get('decision') or {}).get('use_limit','')
 reasons=[]
 if UNRESOLVED.search(' '.join(str(target.get(k,'')) for k in ('ja','zh'))):reasons.append('unresolved_target_marker')
 if label in REJECTED:reasons.append('review_quality_label:'+label)
 if not limit:reasons.append('missing_use_limit')
 if not all(isinstance(target.get(k),str) and target[k].strip() for k in ('ja','zh')):reasons.append('missing_bilingual_target')
 return reasons

def candidate_pool(memory_path=DEFAULT_MEMORY):
 rows=mc.pending_items(Path(memory_path));pool=[];excluded=[]
 # The contract stores later quality observations separately from immutable case payloads.
 con=sqlite3.connect(mc.ledger_path(Path(memory_path)).resolve().as_uri()+'?mode=ro',uri=True)
 try:
  observations={}
  for revision,label in con.execute('SELECT revision_id,quality_label FROM agent_memory_quality_observations ORDER BY created_at,rowid'):
   observations[revision]=label
 finally:con.close()
 for row in rows:
  if row['revision_id'] in observations:
   row['case']=copy.deepcopy(row['case']);row['case']['review_quality_label']=observations[row['revision_id']]
 for r in rows:
  reasons=inspect_case(r['case'])
  if r['state']!='CANDIDATE':reasons.append('state:'+r['state'])
  if reasons:excluded.append(dict(revision_id=r['revision_id'],case_id=r['case']['case_id'],sample_id=r['case'].get('source',{}).get('sample_id'),reasons=reasons))
  else:pool.append(r['case'])
 return pool,excluded

def query_candidates(query,memory_path=DEFAULT_MEMORY,limit=2):
 pool,_=candidate_pool(memory_path)
 hits=qa.retrieve({'schema':'m2-qa-agent-memory-1','cases':pool},query,'NEXT_UNREVIEWED',limit=2)
 byid={c['case_id']:c for c in pool};out=[]
 for hit in hits:
  c=byid[hit['case_id']]
  # Suppress generic phrase matches: require a meaningful contiguous phrase.
  from gold_memory_learning import _longest_common_run
  if max(_longest_common_run(qa.normalize(query),qa.normalize(t)) for t in [c['after']['ja'],c.get('before',{}).get('ja','')])<6:continue
  hit.update(sample_id=c['source'].get('sample_id'),review_quality_label=c.get('review_quality_label','unjudged'),confidence_scope='historical_text_context_only',automatic_replacement=False)
  out.append(hit)
 return out[:min(2,max(0,limit))]

def attach_context(context,memory_path=DEFAULT_MEMORY):
 context=copy.deepcopy(context);all_hits={};trace=[]
 for e in context['events']:
  hits=query_candidates(e.get('ja',''),memory_path)
  for h in hits:all_hits[h['case_id']]=h
  trace.append(dict(event_id=e['id'],sample_ids=[h['sample_id'] for h in hits],case_ids=[h['case_id'] for h in hits],actually_adopted=None,erroneous_suggestion=None))
 # At most TWO cases in the whole call, not two per cue.
 top=sorted(all_hits.values(),key=lambda h:-h['score'])[:2];ids={h['case_id'] for h in top}
 for t in trace:
  selected=[(c,s) for c,s in zip(t['case_ids'],t['sample_ids']) if c in ids]
  t['case_ids']=[x[0] for x in selected];t['sample_ids']=[x[1] for x in selected]
 context['candidate_memory_context']=top
 context['candidate_memory_trace']=trace
 return context

def main():
 p=argparse.ArgumentParser();p.add_argument('query');a=p.parse_args()
 print(json.dumps(dict(status='CANDIDATE_ONLY',hints=query_candidates(a.query),automatic_replacement=False),ensure_ascii=False,indent=2))
if __name__=='__main__':main()
