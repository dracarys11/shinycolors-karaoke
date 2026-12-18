"""Validate human export, then write a new freeze. Never called by model output alone."""
import argparse, hashlib, json
from pathlib import Path
from m2_v2_core import SCHEMA, version, merge_human_record
from build_m2_v2_batch06 import fmt
EDITABLE=('ja','zh','start_ms','end_ms','human_override','acceptance','audio_verification','notes','adopted_from','disposition','missed_p0','agy_effect','exclude_from_srt')
def validate_review(base,record):
    if base.get('schema') not in {SCHEMA, 'm2-qa-agent-review-1'} or record.get('schema') != base.get('schema'):
        raise ValueError('Unsupported legacy freeze schema')
    child_fields = {'cues', 'sentence_blocks', 'children', 'child_events', 'sub_cues', 'subtitles'}
    for document in (base, record):
        if child_fields.intersection(document):
            raise ValueError('Unsupported child subtitle structure')
        for event in document.get('events', []):
            if child_fields.intersection(event):
                raise ValueError('Unsupported child subtitle structure')
    if record.get('synthetic') is True or record.get('record_type')=='OFFLINE_SYNTHETIC_FIXTURE':raise ValueError('Synthetic offline fixture rejected: not a human review record; refusing freeze')
    if any(record.get(k)!=base.get(b) for k,b in [('schema','schema'),('batch','batch'),('base_version','version'),('audio_sha256','audio_sha256'),('source_start_ms','source_start_ms'),('source_end_ms','source_end_ms')]):raise ValueError('Stale/wrong batch, audio or version')
    if not record.get('reviewer','').strip():raise ValueError('Reviewer required')
    incoming=record.get('events',[])
    if len(incoming)!=len(base['events']) or len({e['id'] for e in incoming})!=len(incoming):raise ValueError('Missing/duplicate IDs')
    index={e['id']:e for e in incoming}
    if set(index)!=set(e['id'] for e in base['events']):raise ValueError('Unknown IDs')
    merged=[]
    for b in base['events']:
        e=index[b['id']]
        if any(e.get(k)!=b.get(k) for k in ('protected_human','review_only')):raise ValueError('Immutable field changed')
        e=merge_human_record(b,{k:e[k] for k in EDITABLE if k in e},actor='human')
        if e.get('acceptance') not in ('Candidate','HumanAccepted','NeedsReview'):raise ValueError('Invalid acceptance')
        if not all(isinstance(e[k],int) and not isinstance(e[k],bool) for k in ('start_ms','end_ms')):raise ValueError('Integer ms required')
        if not base['source_start_ms']<=e['start_ms']<=e['end_ms']<=base['source_end_ms']:raise ValueError('Out of range')
        if e.get('audio_verification'):
            v=e['audio_verification']
            known_audio=[base]+base.get('compatible_imports',[])
            valid_audio=any(v['audio_sha256']==a['audio_sha256'] and a['source_start_ms']<=e['start_ms']<e['end_ms']<=a['source_end_ms'] for a in known_audio)
            if not valid_audio or v['reviewer']!=record['reviewer'] or v.get('source_start_ms')!=e['start_ms'] or v.get('source_end_ms')!=e['end_ms']:raise ValueError('Audio verification provenance mismatch')
        merged.append(e)
    digest=version(merged)
    if record.get('body_hash')!=digest:raise ValueError('Body hash mismatch')
    whole=record.get('whole_batch_acceptance')
    if whole and (whole.get('body_hash')!=digest or whole.get('reviewer')!=record['reviewer'] or whole.get('declared_by_reviewer') is not True or whole.get('complete_playback_declared') is not True):raise ValueError('Invalid whole-batch declaration')
    selected=sorted([e for e in merged if not e['review_only'] and not e.get('exclude_from_srt')],key=lambda e:e['start_ms'])
    previous=base['source_start_ms']
    for e in selected:
        if not whole and e.get('acceptance')!='HumanAccepted':raise ValueError('Human acceptance missing: '+e['id'])
        if e['end_ms']<=e['start_ms'] or e['start_ms']<previous:raise ValueError('Zero/overlapping subtitle')
        if not e['zh'].strip() or (not e['ja'].strip() and not e.get('protected_human')):raise ValueError('Missing bilingual text')
        placeholders = ('［発言内容・対応範囲を要確認］', '［发言内容及对应范围待确认］')
        if any(marker in e[field] for field in ('ja', 'zh') for marker in placeholders):
            raise ValueError('Placeholder subtitle cannot be frozen: ' + e['id'])
        previous=e['end_ms'];e['acceptance']='HumanAccepted'
    t=record.get('human_active_seconds')
    if t is not None and (not isinstance(t,(int,float)) or t<0):raise ValueError('Invalid measured time')
    return merged,selected

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--base',type=Path,required=True);ap.add_argument('--review',type=Path,required=True);ap.add_argument('--prefix',type=Path,required=True);ap.add_argument('--out',type=Path,required=True);a=ap.parse_args()
    base=json.loads(a.base.read_text());record=json.loads(a.review.read_text());events,selected=validate_review(base,record)
    if a.out.exists():raise ValueError('Output already exists; choose a new version directory')
    prefix=a.prefix.read_bytes();offset=sum(' --> ' in l for l in prefix.decode('utf-8-sig').splitlines())
    # Prefix end must not cross this batch. Original bytes remain an exact prefix.
    import re
    ends=re.findall(r'--> (\d\d:\d\d:\d\d,\d{3})',prefix.decode('utf-8-sig'))
    from build_m2_v2_batch06 import ts
    if not ends or ts(ends[-1])>base['source_start_ms']:raise ValueError('Prefix overlaps new batch')
    def srt(offset):return '\n\n'.join(f'{i+offset}\n{fmt(e["start_ms"])} --> {fmt(e["end_ms"])}\n'+'\n'.join(t for t in (e['ja'],e['zh']) if t) for i,e in enumerate(selected,1))+'\n'
    a.out.mkdir(parents=True);(a.out/f'{base["batch"]}_HumanAccepted.srt').write_text(srt(0));combined=prefix+(b'\n\n' if not prefix.endswith(b'\n\n') else b'')+srt(offset).encode();(a.out/'Day1_Q1_cumulative_HumanAccepted.srt').write_bytes(combined)
    (a.out/'human_record_used_for_freeze.json').write_bytes(a.review.read_bytes())
    (a.out/'freeze_record.json').write_text(json.dumps(dict(state='HumanAccepted',audio_verified_count=sum(bool(e.get('audio_verification')) for e in selected),events=events,prefix_sha256=hashlib.sha256(prefix).hexdigest(),prefix_bytes_preserved=combined.startswith(prefix),review_sha256=hashlib.sha256(a.review.read_bytes()).hexdigest(),human_active_seconds=record.get('human_active_seconds')),ensure_ascii=False,indent=2))
    print(a.out)
if __name__=='__main__':main()
