"""Screen subtitle structure/readability; thresholds are triage, never an acoustic verdict."""
import re
from pathlib import Path
try:
 from .prepare_m1_short_clip_review import time_sec
except ImportError:
 from prepare_m1_short_clip_review import time_sec

def inspect_srt(path):
 cues=[];issues=[];prior=None
 for block in re.split(r'\n\s*\n',Path(path).read_text(encoding='utf-8-sig').strip()):
  lines=block.splitlines();a,z=lines[1].split(' --> ');start,end=time_sec(a),time_sec(z);ms=round((end-start)*1000);ja=lines[2] if len(lines)>2 else '';zh='\n'.join(lines[3:]);han=len(re.findall(r'[\u3400-\u4dbf\u4e00-\u9fff]',zh));n=int(lines[0]);flags=[]
  if ms<=0:flags.append('invalid_duration')
  if ms<=1000:flags.append('display_le_1s')
  if ms>0 and han*1000>6*ms:flags.append('zh_han_per_second_gt_6')
  if prior and prior['end']>start+.0005:flags.append('overlap')
  if not ja.strip() or not zh.strip():flags.append('missing_language')
  if re.search('待校|未確認|不明|待听|待确认',ja+' '+zh):flags.append('uncertain_text')
  row=dict(id=n,start=start,end=end,duration_ms=ms,zh_han=han,zh_han_per_second=round(han*1000/ms,3) if ms>0 else None,flags=flags)
  cues.append(row);prior=row
  if flags:issues.append(row)
 return dict(source=str(path),cue_count=len(cues),sequence_contiguous=[r['id'] for r in cues]==list(range(1,len(cues)+1)),display_le_1s=sum('display_le_1s' in r['flags'] for r in cues),zh_han_per_second_gt_6=sum('zh_han_per_second_gt_6' in r['flags'] for r in cues),overlap_count=sum('overlap' in r['flags'] for r in cues),issues=issues,threshold_policy='screen_only_no_auto_time_extension',han_definition='CJK Unified/Extension A characters in displayed Chinese, including visible uncertainty annotations; punctuation/Latin/digits excluded; millisecond duration rounded before threshold')
