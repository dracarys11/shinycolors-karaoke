"""Organize existing local OCR/ASR into line evidence and unapproved bilingual review cues."""
import json,re,statistics,unicodedata
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CONFIG=ROOT/'config/m1_short_clips_ocr.json'
def time_sec(s):
 h,m,sec=s.replace(',','.').split(':');return int(h)*3600+int(m)*60+float(sec)
def stamp(t,comma=False):
 ms=round(t*1000);h,ms=divmod(ms,3600000);m,ms=divmod(ms,60000);s,ms=divmod(ms,1000);return f'{h:02}:{m:02}:{s:02}{"," if comma else "."}{ms:03}'
def parse_srt(path):
 cues=[]
 for block in re.split(r'\n\s*\n',path.read_text(encoding='utf-8-sig').strip()):
  lines=block.splitlines();a,b=lines[1].split(' --> ');content=[s for s in lines[2:] if not re.fullmatch(r'【UNKNOWN[^】]*】',s)]
  cues.append({'id':int(lines[0]),'start':time_sec(a),'end':time_sec(b),'ja':'\n'.join(content)})
 return cues

def norm(s):return re.sub(r'[\s\W_]+','',unicodedata.normalize('NFKC',s).replace('凈','净'))
def build_tracks(raw,duration):
 tracks=[];excluded=[]
 for row in raw:
  t=row['sample_time_sec'];regions=[]
  for d in row['detections']:
   if d['bbox_format']!='xyxy':raise ValueError('Unexpected bbox format')
   x1,y1,x2,y2=d['bbox'];cy=(y1+y2)/2;txt=d['text'].strip();reason=None
   if not txt or not re.search(r'[\u4e00-\u9fff]',txt):reason='非中文或空识别；画面字/噪声候选'
   elif cy<230:reason='对白候选区域上方的画面文字'
   elif y2-y1>125:reason='高度明显超出本片字幕字号的画面/噪声候选'
   elif re.sub(r'\s','',txt) in ('和久井優','和久井优','浅倉透','浅仓透'):reason='已目视核对的舞台姓名卡'
   if reason:excluded.append({'time':t,'frame_file':row['frame_file'],**d,'exclusion_reason':reason});continue
   regions.append({**d,'cy':cy})
  groups=[]
  for d in sorted(regions,key=lambda x:x['cy']):
   g=next((g for g in groups if abs(g['cy']-d['cy'])<30),None)
   if g is None:g={'cy':d['cy'],'regions':[]};groups.append(g)
   g['regions'].append(d)
  used=set()
  for g in groups:
   ds=sorted(g['regions'],key=lambda d:d['bbox'][0]);text=' '.join(d['text'].strip() for d in ds)
   bbox=[min(d['bbox'][0] for d in ds),min(d['bbox'][1] for d in ds),max(d['bbox'][2] for d in ds),max(d['bbox'][3] for d in ds)]
   n=norm(text);best=None
   for i,tr in enumerate(tracks):
    if i in used or t-tr['last_seen']>.501:continue
    prior=norm(tr['observations'][-1]['text']);ratio=SequenceMatcher(None,n,prior).ratio()
    if n==prior or (abs(tr['cy']-g['cy'])<40 and min(len(n),len(prior))>=5 and ratio>=.8):
     if best is None or ratio>best[0]:best=(ratio,i)
   obs={'sample_index':row['sample_index'],'time':t,'text':text,'bbox':bbox,'frame_file':row['frame_file'],'confidence':statistics.mean(d['confidence'] for d in ds)}
   if best is None:tracks.append({'first_seen':t,'last_seen':t,'cy':g['cy'],'observations':[obs]});used.add(len(tracks)-1)
   else:
    tr=tracks[best[1]];tr['last_seen']=t;tr['cy']=g['cy'];tr['observations'].append(obs);used.add(best[1])
 tracks.sort(key=lambda x:(x['first_seen'],x['cy']))
 for i,tr in enumerate(tracks,1):
  variants=Counter(o['text'] for o in tr['observations']);tr.update(track_id=f'line_{i:03}',start=tr['first_seen'],end=min(duration,tr['last_seen']+.25),variants=dict(variants))
  tr['text']=max(variants,key=lambda text:(variants[text],max(o['confidence'] for o in tr['observations'] if o['text']==text)))
  tr['bbox_median']=[statistics.median(o['bbox'][j] for o in tr['observations']) for j in range(4)]
  tr['uncertainties']=[]
  if len(variants)>1:tr['uncertainties'].append('含识别变体，主文本取最高频观测，未经人工改字')
  if len(tr['observations'])<=2:tr['uncertainties'].append('短暂观测，不因短暂自动删除')
  if any(o['confidence']<.8 for o in tr['observations']):tr['uncertainties'].append('含低置信度区域')
  tr['start_boundary_bounds']=[max(0,tr['first_seen']-.25),tr['first_seen']];tr['end_boundary_bounds']=[tr['last_seen'],min(duration,tr['last_seen']+.25)]
 return tracks,excluded
ZH={
 '02_wakui_runway':[
 '［句首对白含义待校订］','好帅！','真的好帅！／好帅！','真的，就是这个！［待校订］','很厉害吧。','嗯。','会一直心动啊。','怎么办，要是再这样被她爱着……［语意待校订］','一直在说［内容不明］。','对，不知怎么就懂了，已经……［待校订］','不想再陷得更深了……［后半待校订］','对优桑。［姓名读音待校订］'],
 '03_noriko_lap':[
 '好可爱。好可爱。好可爱。／要是不小心坐到她腿上，她会生气吗？',
 '应该不会生气吧，可也不会“不小心”坐上去吧。',
 '［人名待校订］会生气哦。／那就由我来原谅。［重叠待校订］',
 '反正又不在那儿。／在的。／不，不在。［快速接话待校订］',
 '无处不在。／确实感觉到处都有。［否定与接话待校订］']}
NOTES={
 '02_wakui_runway':{1:'开头ASR与旧候选均不完整；不能用舞台中文补写未知日文。',2:'极短尖叫；核对实际字词，不要求逐个辨认发言人。',3:'多次かっこいい可能重叠；斜杠表示候选并行内容，不证明喊声数量。',4:'旧候选补入的短句；需要音频确认，画面译文可能是风格化意译。',6:'旧候选短回应，不要因OCR没有字幕就自动删掉。',8:'本句“被爱”与后面“爱上她”不是同一句意；字幕时间跨越不同短句，需要听校叠说与边界。',9:'原ASR“世に”不可靠，旧候选保留未知，继续传递。',10:'重叠/不完整表达，不能靠上下文补完。',11:'原ASR与旧候选在肯否定和句尾上有分歧。',12:'只保留声音文本中的人名候选，不据此标注发言人。'},
 '03_noriko_lap':{1:'三次かわいい与后一句可能叠说；需听音切分，不把字幕出现次数当作发言次数。',2:'重点核对“不生气”和“不可能搞错”的两层否定。',3:'“我会生气”与“我来原谅”是两路接话；人名字形未人工确认。另有画面“那谁知道呢”未被既有ASR完整保留，勿按中文补写日语。',4:'います／いない／いません快速接话，需核对顺序和否定。',5:'原ASR含“どこにでもいません”，旧候选为“います”；不能自动升级为确认的正向台词。'}}
def main():
 conf=json.loads(CONFIG.read_text());work=ROOT/conf['output_root'];report=[]
 for clip in conf['clips']:
  path=work/clip['id'];meta=json.loads((path/'input_manifest.json').read_text());duration=meta['container_duration_seconds'];raw=[json.loads(l) for l in (path/'ocr_raw.jsonl').read_text().splitlines()]
  assert len(raw)==meta['frame_count'] and all(r['error'] is None for r in raw)
  tracks,excluded=build_tracks(raw,duration);doc={'sample_interval_seconds':.25,'time_basis':'clip_seconds','source_offset_seconds':None,'tracks':tracks,'excluded_regions':excluded,'rule':'Chinese rows grouped by y position, normalized string similarity and continuity; no cross-language text invention.'}
  (path/'chinese_line_tracks.json').write_text(json.dumps(doc,ensure_ascii=False,indent=2))
  asr=json.loads((path/'japanese_asr.json').read_text())['segments'];cues=parse_srt(ROOT/clip['baseline_srt']);assert len(cues)==len(ZH[clip['id']])
  for c,zh in zip(cues,ZH[clip['id']]):
   c.update(zh=zh,note=NOTES[clip['id']].get(c['id'],''),human_verified=False,source='existing_round2_candidate',content_decision='未审',timing_decision='未验收')
   if clip['id']=='03_noriko_lap' and c['id']==3:c['ja']=c['ja'].replace('峯田','ミネダ［人名待校訂］')+'［重なり待校訂］'
   if clip['id']=='03_noriko_lap' and c['id'] in (4,5):c['ja']+='［否定・応答待校訂］'
   if clip['id']=='02_wakui_runway' and c['id'] in (4,8,10,12) and '待校訂' not in c['ja']:c['ja']+='［待校訂］'
   c['ocr_tracks']=[tr['track_id'] for tr in tracks if tr['start']<c['end'] and c['start']<tr['end']]
   c['asr_evidence']=[{'start':a['start'],'end':a['end'],'text':a['text']} for a in asr if a['start']<c['end'] and c['start']<a['end']]
   c['semantic_match_human_verified']=False
  (path/'bilingual_candidates.json').write_text(json.dumps(cues,ensure_ascii=False,indent=2))
  (path/'bilingual_preview_candidate.srt').write_text('\n\n'.join(f"{c['id']}\n{stamp(c['start'],True)} --> {stamp(c['end'],True)}\n{c['ja']}\n{c['zh']}" for c in cues)+'\n',encoding='utf-8-sig')
  candidates=[]
  for tr in tracks:
   possible=[]
   for c in cues:
    overlap=max(0,min(tr['end'],c['end'])-max(tr['start'],c['start']));gap=max(c['start']-tr['end'],tr['start']-c['end'],0)
    if overlap or gap<=.5:possible.append({'candidate_cue_id':c['id'],'overlap_seconds':round(overlap,3),'gap_seconds':round(gap,3)})
   candidates.append({'track_id':tr['track_id'],'text':tr['text'],'start':tr['start'],'end':tr['end'],'candidates':sorted(possible,key=lambda p:(-p['overlap_seconds'],p['gap_seconds'])),'status':'UNKNOWN' if not possible else '仅时间候选；需听音/语义复核'})
  (path/'ja_zh_alignment_candidates.json').write_text(json.dumps({'many_to_many_allowed':True,'all_human_approved':False,'alignments':candidates},ensure_ascii=False,indent=2))
  md=[f"# {clip['title']}：中文显示时间线与听校入口",'',f"容器时长 {duration:.6f} 秒；音轨时长 {meta['audio_stream_duration_seconds']:.6f} 秒。{len(raw)} 帧、{len(tracks)} 条逐行显示候选，非独立对白句数。源片偏移未验证，仅用片段时间。",'', '中文列是他人熟肉画面参考，不能证明日语逐词正确；双语预览中文根据日语候选另译。','','| 行 | 采样显示区间 | OCR中文参考 | 状态 |','|---|---|---|---|']
  for tr in tracks:md.append(f"| {tr['track_id']} | {stamp(tr['start'])[3:]}–{stamp(tr['end'])[3:]} | {tr['text'].replace('|','／')} | {'；'.join(tr['uncertainties']) or '待人工确认'} |")
  md+=['','## 重点听校','']
  for c in cues:
   if c['note']:md.append(f"- 第{c['id']}条 {stamp(c['start'])[3:]}–{stamp(c['end'])[3:]}：{c['note']}")
  (path/'人工听校清单.md').write_text('\n'.join(md)+'\n')
  report.append({'id':clip['id'],'frames':len(raw),'detections':sum(len(r['detections']) for r in raw),'line_tracks':len(tracks),'excluded_regions':len(excluded),'baseline_cues':len(cues),'human_accepted':False})
  print('\nCLIP',clip['id'])
  for tr in tracks:print(tr['track_id'],tr['start'],tr['end'],tr['text'],tr['uncertainties'])
 (work/'preparation_summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2));print('SUMMARY',json.dumps(report,ensure_ascii=False))
if __name__=='__main__':main()
