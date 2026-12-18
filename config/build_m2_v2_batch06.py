"""Build the Batch06 three-ASR / fourth-evidence review pilot, never freeze it."""
from pathlib import Path
import csv
import hashlib
import json
import re
import shutil
import sys
import wave
from collections import Counter

from m2_v2_core import SCHEMA, align_many, classify, context_windows, coverage_gaps, norm, version

R=Path(__file__).resolve().parents[1]
P=R/'projects/m2_v2_batch06_2026-10-26'
D=R/'deliverables/day1_q1_m2_2026-10-25/batch_06_v2_evidence'
D.mkdir(parents=True,exist_ok=True)
START,END=1777640,2077640
MIRROR_START,MIRROR_END=1944690,2042034


def load(p):return json.loads(p.read_text(encoding='utf-8-sig'))
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def save(p,data):p.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
def ts(s):
    h,m,s,ms=map(int,re.split('[:,.]',s));return ((h*60+m)*60+s)*1000+ms
def fmt(ms):return f'{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}'
def parse_srt(p):
    result=[]
    for block in re.split(r'\n\s*\n',p.read_text(encoding='utf-8-sig').strip()):
        lines=block.splitlines();a,b=lines[1].split(' --> ')
        result.append(dict(id=int(lines[0]),start_ms=ts(a),end_ms=ts(b),ja=lines[2],zh='\n'.join(lines[3:])))
    return result


def source_records(batch,origin,end):
    src={k:[] for k in ('fw','qwen','scribe','agy')}
    if batch==6:
        fw=load(P/'raw/fw/raw.json')['segments'];q=load(P/'raw/qwen/raw.json')['chunks']
        s=load(P/'raw/scribe/scribe_raw.json')['words']
    else:
        fw=[json.loads(l) for l in (R/'transcripts/day1/day1_q1_faster_whisper_segments.jsonl').read_text().splitlines()]
        fw=[x for x in fw if x['end']*1000>origin and x['start']*1000<end]
        fw=[{**x,'start':x['start']-origin/1000,'end':x['end']-origin/1000,
              'words':[{**w,'start':w['start']-origin/1000,'end':w['end']-origin/1000} for w in x['words']]} for x in fw]
        q=load(R/'projects/m2_qwen3_asr_local_2026-10-26/output/batch05/qwen_raw.json')['chunks']
        s=load(R/'projects/m2_scribe_v2_pilot_2026-10-26/output/no_keyterms/scribe_raw.json')['words']
    def add(key,text,a,b,precision,quality=None):
        a=max(origin,round(a*1000)+origin);b=min(end,round(b*1000)+origin)
        if b<a or not text:return
        src[key].append(dict(id=f'{key}-{len(src[key])+1:04}',source=key,start_ms=a,end_ms=b,
            text=text,precision=precision,quality=quality or {},batch=f'Batch{batch:02}'))
    for seg in fw:
        for word in seg.get('words',[]):
            add('fw',word.get('text',word.get('word','')),word['start'],word['end'],'model_word_timestamp',
                dict(probability=word.get('probability'),avg_logprob=seg.get('avg_logprob')))
    for c in q:add('qwen',c['text'],c['start'],c['end'],'coarse_audio_chunk',dict(truncated=c.get('truncated')))
    for w in s:
        if w.get('start') is not None and w.get('end') is not None:
            add('scribe',w['text'],w['start'],w['end'],'model_word_timestamp',dict(type=w.get('type'),logprob=w.get('logprob')))
    agy=R/f'projects/m2_batch{batch:02}_agy_asr_2026-10-26'
    for part in range(1,6):
        path=agy/f'part_{part:02}/transcript_ja.md'
        if not path.exists():continue
        lines=path.read_text().splitlines()
        for line in lines:
            line=line.strip()
            if line.startswith(('## AGY回执','---','※ 首尾','## 首尾','## 音频')):break
            if not line or re.match(r'^(#|原片|任务|AGY|音声|音频|サービス|サービス|注意|备注|读取|警告|---|※|首次|重提)',line):continue
            if re.search(r'音频正常读取|服务错误或警告|首尾无明显截断|音频读取失败',line):continue
            # Existing AGY files are independent natural-dialogue text, with only 60s source windows.
            add('agy',line,(part-1)*60,part*60,'coarse_60s_audio_window',dict(source_file=str(path.relative_to(R))))
    return src


def scribe_anchors(records):
    groups=[];buf=[]
    def flush():
        if not buf:return
        text=''.join(r['text'] for r in buf).strip()
        if norm(text):groups.append(dict(start_ms=buf[0]['start_ms'],end_ms=max(r['end_ms'] for r in buf),
                                         ja=text,zh='',protected_human=False,timing_precision='scribe_candidate'))
        buf.clear()
    for r in records:
        mid=(r['start_ms']+r['end_ms'])/2
        if MIRROR_START<=mid<MIRROR_END:
            flush();continue
        if buf and r['start_ms']-buf[-1]['end_ms']>1000 and buf[-1]['text'].rstrip().endswith('、'):
            flush()
        buf.append(r)
        if re.search('[。！？?!]',r['text']):flush()
    flush()
    for i,e in enumerate(groups,1):e['id']=f'b06-{i:03}'
    return groups



def main():
    src=source_records(6,START,END)
    save(P/'source_events.json',{k:v for k,v in src.items()})
    events=scribe_anchors(src['scribe'])
    human_path=R/'deliverables/day1_q1_m1_closed_2026-10-25/镜子／指纹_M1最终采用版.srt'
    closure=R/'deliverables/day1_q1_m1_closed_2026-10-25/closure_record.json'
    for c in parse_srt(human_path):
        if not c['zh'] and re.search('[确实过证]',c['ja']):
            c['zh']=c['ja'];c['ja']=''
        events.append(dict(id=f'm1-{c["id"]:03}',start_ms=c['start_ms']+MIRROR_START,
            end_ms=c['end_ms']+MIRROR_START,ja=c['ja'],zh=c['zh'],protected_human=True,
            prior_acceptance='HumanAccepted',acceptance='Candidate',audio_verification=None,
            human_provenance=dict(source=str(human_path.relative_to(R)),sha256=digest(human_path),
                closure_record=str(closure.relative_to(R)),source_offset_ms=MIRROR_START,
                note='此前已接受正文；本批原片投影时间尚未播放验收，未升级AudioVerified'),
            timing_precision='projected_m1_candidate'))
    events.sort(key=lambda e:(e['start_ms'],e['end_ms'],e['id']))
    orphans={}
    for model,records in src.items():
        linked,orphans[model]=align_many(events,records)
        for e in events:e.setdefault('evidence',{})[model]=linked[e['id']]

    fine=[]
    for model in ('fw','scribe'):
        for rec in src[model]:
            if norm(rec['text']):fine.append([max(START,rec['start_ms']-120),min(END,max(rec['start_ms']+30,rec['end_ms'])+120)])
    vad=load(P/'raw/fw/vad.json')
    gaps=coverage_gaps([(r['start_ms'],r['end_ms']) for r in vad['intervals']],fine)
    for i,(a,b) in enumerate(gaps,1):
        e=dict(id=f'gap-{i:03}',start_ms=a,end_ms=b,ja='［発言の有無を要確認］',zh='［人声覆盖疑点，待确认是否有对白］',
            protected_human=False,review_only=True,kind='coverage_gap',timing_precision='vad_only',evidence={})
        for key,records in src.items():
            overlaps=[r for r in records if r['end_ms']>a and r['start_ms']<b]
            e['evidence'][key]=dict(text=''.join(r['text'] for r in overlaps),links=[r['id'] for r in overlaps],
                estimated_alignment=True,precision='coarse_context' if key in ('qwen','agy') else 'model_word_timestamp')
        if MIRROR_START<=a and b<=MIRROR_END:
            e['protected_human']=True;e['prior_acceptance']='HumanAcceptedScope';e['nonblocking']=True
        events.append(e)

    editorial_path=P/'editorial.json'
    editorial=load(editorial_path) if editorial_path.exists() else {}
    split_events=[]
    for e in events:
        splits=editorial.get(e['id'],{}).get('splits')
        if not splits:
            split_events.append(e);continue
        if e.get('protected_human'):raise ValueError('Cannot split protected text')
        split_links={model:align_many(splits,[r for r in records if r['end_ms']>=e['start_ms']-2000 and r['start_ms']<=e['end_ms']+2000])[0] for model,records in src.items()}
        for item in splits:
            child={**e,**item,'parent_id':e['id'],'timing_precision':'gpt_organized_scribe_token_candidate'}
            child['evidence']={model:linked[item['id']] for model,linked in split_links.items()}
            editorial[item['id']]={**item,'adopted_from':'gpt_sentence_split','adoption_basis':'按Scribe词时间组织长句；候选边界未人工播放验收'}
            split_events.append(child)
    events=split_events
    targeted=load(P/'agy_targeted/manifest.json') if (P/'agy_targeted/manifest.json').exists() else []
    for e in events:
        e.setdefault('acceptance','Candidate');e.setdefault('audio_verification',None)
        e.setdefault('review_only',False)
        e['adopted_from']='prior_human' if e.get('protected_human') else 'scribe_candidate'
        e['adoption_basis']='此前人工接受；正文受保护' if e.get('protected_human') else '尚未校订的Scribe分句候选'
        if e['id'] in editorial:
            if e.get('protected_human'):raise ValueError('Editorial model updates cannot overwrite protected human text')
            edit=editorial[e['id']]
            for k in ('ja','zh','adopted_from','adoption_basis','exclude_from_srt'): 
                if k in edit:e[k]=edit[k]
        e['agy_targeted']=[t for t in targeted if e['id'] in t['event_ids']]
        e['risks'],e['model_consensus']=classify(e)
        if e['id'] in editorial:
            e['risks'].extend(editorial[e['id']].get('extra_risks',[]))
        e['priority']=min((r['priority'] for r in e['risks']),default='P2')
        e['context_start_ms']=max(START-5000,e['start_ms']-5000)
        e['context_end_ms']=min(END+5000,e['end_ms']+5000)
    events.sort(key=lambda e:(e['start_ms'],e['end_ms'],e['id']))

    audio_src=R/'work/audio/day1_q1/day1_q1_asr_16k_mono.wav'
    audio_out=D/'batch06_context_310s.wav'
    if not audio_out.exists():
        with wave.open(str(audio_src),'rb') as w:
            w.setpos((START-5000)*16);pcm=w.readframes(310*16000)
            with wave.open(str(audio_out),'wb') as out:
                out.setparams(w.getparams());out.writeframes(pcm)

    base=dict(schema=SCHEMA,batch='Batch06',source_start_ms=START,source_end_ms=END,
        audio_file=audio_out.name,audio_origin_ms=START-5000,audio_sha256=digest(audio_out),
        asr_input_sha256=digest(R/'projects/m2_batch06_local_fw_2026-10-26/batch06_29m37s640-34m37s640_300s.wav'),
        events=events,version=version(events),human_acceptance=None,whole_playback_verified=False,
        limitations=['规则风险不保证检出共同误识；整段人工播放仍必要',
          'Qwen/AGY仅有粗时间范围；文本投影不提供独立精细时间',
          'VAD覆盖疑点不是已证实漏句，不能据此生成台词',
          'M1人工正文已保护，本批时间投影仍为候选'])
    save(D/'review_base.json',base)
    save(P/'alignment_orphans.json',orphans)
    tasks=context_windows(sorted(events,key=lambda e:e['start_ms']),lower=START-5000,upper=END+5000)
    save(P/'proposed_agy_windows.json',dict(submitted=False,windows=tasks,note='规则建议，须GPT语义初筛；不是已提交任务'))
    with (D/'风险清单.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=['id','priority','start_ms','end_ms','ja','zh','reasons','protected_human','review_only'])
        w.writeheader()
        for e in events:w.writerow({**{k:e[k] for k in ['id','priority','start_ms','end_ms','ja','zh','protected_human','review_only']},'reasons':'；'.join(r['description'] for r in e['risks'])})
    save(P/'build_metrics.json',dict(event_count=len(events),subtitle_candidates=sum(not e['review_only'] and not e.get('exclude_from_srt') for e in events),
        priorities=dict(Counter(e['priority'] for e in events)),protected_human_cues=sum(e['protected_human'] and not e['review_only'] for e in events),
        coverage_gap_count=len(gaps),coverage_precision='FW/Scribe fine support; Qwen coarse context does not establish fine coverage',
        proposed_agy_windows=len(tasks),proposed_agy_seconds=sum(t['end_ms']-t['start_ms'] for t in tasks)/1000,
        agy_full_transcripts_reused=5,human_active_seconds=None,agy_new_seconds=sum(t['duration_s'] for t in targeted if t.get('status')=='done')))
    print(json.dumps(load(P/'build_metrics.json'),ensure_ascii=False,indent=2))
    print('BASE:',D/'review_base.json')


if __name__ == "__main__":
    main()
