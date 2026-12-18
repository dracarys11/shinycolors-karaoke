#!/usr/bin/env python3
"""Project existing diarization, voiceprint candidates and bounded human review onto Gold cues."""
import json,hashlib,argparse
from pathlib import Path
from collections import Counter
R=Path(__file__).resolve().parents[1]
D=R/'projects/frozen_srt_speaker_tracks/runs/reuse_only_03'
H=R/'projects/m2_speaker_patch11_2026-10-30/learning_readiness_staging_01/original_progress_readonly_copy.json'
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def run(out):
 if out.exists():raise FileExistsError(out)
 cues=[json.loads(l) for l in (D/'cue_speaker_map.jsonl').read_text().splitlines()];d=json.loads((D/'anonymous_speaker_intervals.json').read_text());v=json.loads((D/'voiceprint_candidates.json').read_text());h=json.loads(H.read_text());assert len(cues)==1279 and len(d['intervals'])==1637
 he={str(x['cue_id']):x for x in h['events']};fused=[]
 for c in cues:
  a,z=c['start_ms'],c['end_ms'];inter=[]
  for x in d['intervals']:
   if x['source_start_ms']<z and x['source_end_ms']>a:
    inter.append({'event_id':x['event_id'],'speaker_id':x['speaker_id'],'original_start_ms':x['source_start_ms'],'original_end_ms':x['source_end_ms'],'intersection_start_ms':max(a,x['source_start_ms']),'intersection_end_ms':min(z,x['source_end_ms']),'source':'Nemotron-3 Q8 Patch11; unverified'})
  overlaps=[{'left':x['event_id'],'right':y['event_id'],'start_ms':max(x['intersection_start_ms'],y['intersection_start_ms']),'end_ms':min(x['intersection_end_ms'],y['intersection_end_ms'])} for j,x in enumerate(inter) for y in inter[j+1:] if x['speaker_id']!=y['speaker_id'] and max(x['intersection_start_ms'],y['intersection_start_ms'])<min(x['intersection_end_ms'],y['intersection_end_ms'])]
  ids={x['speaker_id'] for x in inter};kind='no_intersection' if not ids else 'one_anonymous_speaker' if len(ids)==1 else 'model_overlap' if overlaps else 'model_sequential'
  vp=[{'vp_interval_id':x['vp_interval_id'],'speaker_id':x['speaker_id'],'source_start_s':x['source_start_s'],'source_end_s':x['source_end_s'],'speaker_candidates':x['speaker_candidates'],'enrollment_overlap':x['enrollment_overlap'],'status':x['evidence_status']} for x in v['scored_intervals'] if x['source_start_s']*1000<z and x['source_end_s']*1000>a]
  human=he.get(c['cue_id']);human=human if human and h['audio']['start_ms']<=a<z<=h['audio']['end_ms'] else None
  fused.append({'cue_id':c['cue_id'],'start_ms':a,'end_ms':z,'gold_text_lines':c['text_lines'],'nemotron_relation':kind,'nemotron_intervals':inter,'nemotron_overlaps':overlaps,'voiceprint_scored_intersections':vp,'human_review':human,'utterance_candidates':[{'speaker_id':x['speaker_id'],'start_ms':x['intersection_start_ms'],'end_ms':x['intersection_end_ms'],'source_diarization_id':x['event_id'],'ja':None,'zh':None,'text_assignment':'PENDING','time_precision':'model interval clipped to cue, not verified utterance boundary','human_accepted':False} for x in inter]})
 out.mkdir(parents=True);(out/'fusion.json').write_text(json.dumps({'schema':'gold-nemotron-fusion-v1','sources':{'cue_map_sha256':sha(D/'cue_speaker_map.jsonl'),'diarization_sha256':sha(D/'anonymous_speaker_intervals.json'),'voiceprint_sha256':sha(D/'voiceprint_candidates.json'),'human_sha256':sha(H)},'human_scope_ms':[h['audio']['start_ms'],h['audio']['end_ms']],'counts':dict(Counter(x['nemotron_relation'] for x in fused)),'cues':fused},ensure_ascii=False,indent=2)+'\n');print('counts',dict(Counter(x['nemotron_relation'] for x in fused)))
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--out',type=Path,required=True);run(p.parse_args().out)
