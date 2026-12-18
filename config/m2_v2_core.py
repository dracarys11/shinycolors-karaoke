"""Small, explainable evidence processing primitives. No model or cloud calls."""
import difflib
import hashlib
import json
import re
import unicodedata
from array import array

SCHEMA = 'm2-evidence-review-v2'


def norm(text):
    text = unicodedata.normalize('NFKC', text).lower()
    text = re.sub(r'[\[（(](?:聞き取り不明|聞き取り待ち|笑い声|笑い|笑)[\]）)]', '', text)
    return ''.join(c for c in text if not c.isspace() and unicodedata.category(c)[0] not in 'PSZC')


def version(events):
    body = [{k: e.get(k) for k in ('id','start_ms','end_ms','ja','zh','protected_human','exclude_from_srt')} for e in events]
    return hashlib.sha256(json.dumps(body,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def stream(records):
    chars=[]
    for r in records:
        for pos,c in enumerate(r['text']):
            for n in norm(c):
                chars.append(dict(char=n,record_id=r['id'],pos=pos,start_ms=r['start_ms'],end_ms=r['end_ms']))
    return chars


def align_many(anchor_events, records):
    """Monotone edit alignment with time gating, retaining many-to-many record links.

    Coarse Qwen/AGY ranges constrain alignment but are never promoted to word times.
    Insertions attach only within a record that also has an aligned character.
    Entirely unmapped records remain explicit orphans.
    """
    anchors=stream([dict(id=e['id'],text=e['ja'],start_ms=e['start_ms'],end_ms=e['end_ms']) for e in anchor_events])
    source=stream(records);n,m=len(anchors),len(source)
    rows=[array('H',range(m+1))]
    for i,a in enumerate(anchors,1):
        prev=rows[-1];row=array('H',[i])
        for j,b in enumerate(source,1):
            distant=a['start_ms']>b['end_ms']+2000 or b['start_ms']>a['end_ms']+2000
            diagonal=prev[j-1]+(3 if distant else int(a['char']!=b['char']))
            row.append(min(diagonal,prev[j]+1,row[j-1]+1))
        rows.append(row)
    mapping={};i,j=n,m
    while i or j:
        if i and j:
            a,b=anchors[i-1],source[j-1]
            distant=a['start_ms']>b['end_ms']+2000 or b['start_ms']>a['end_ms']+2000
            cost=3 if distant else int(a['char']!=b['char'])
            if rows[i][j]==rows[i-1][j-1]+cost and not distant:
                mapping[j-1]=i-1;i-=1;j-=1;continue
        if i and rows[i][j]==rows[i-1][j]+1:i-=1
        else:j-=1
    by_record={}
    for ix,ch in enumerate(source):by_record.setdefault(ch['record_id'],[]).append(ix)
    for indexes in by_record.values():
        assigned=[ix for ix in indexes if ix in mapping]
        if not assigned:continue
        for ix in indexes:
            if ix not in mapping:
                nearest=min(assigned,key=lambda a:abs(a-ix))
                mapping[ix]=mapping[nearest]
    ids={r['id']:r for r in records};record_order={r['id']:i for i,r in enumerate(records)}
    buckets={e['id']:{} for e in anchor_events}
    for ix,target in mapping.items():
        s=source[ix];eid=anchors[target]['record_id']
        buckets[eid].setdefault(s['record_id'],[]).append(s['pos'])
    linked={}
    for eid,recs in buckets.items():
        fragments=[];links=[]
        for rid in sorted(recs,key=record_order.get):
            positions=recs[rid]
            r=ids[rid];a,b=min(positions),max(positions)+1
            fragments.append(r['text'][a:b]);links.append(dict(record_id=rid,char_start=a,char_end=b,
                source_start_ms=r['start_ms'],source_end_ms=r['end_ms'],precision=r['precision']))
        linked[eid]=dict(text=''.join(fragments),links=links,alignment='text_edit_plus_time_gate',
                         estimated_alignment=True)
    mapped_records={source[ix]['record_id'] for ix in mapping}
    orphans=[r for r in records if norm(r['text']) and r['id'] not in mapped_records]
    return linked,orphans


def classify(event):
    texts={k:v['text'] for k,v in event.get('evidence',{}).items() if k in ('fw','qwen','scribe')}
    vals=[norm(texts.get(k,'')) for k in ('fw','qwen','scribe')]
    reasons=[]
    def flag(priority,code,description):reasons.append(dict(priority=priority,code=code,description=description))
    known=[s for s in vals if s]
    consensus=len(known)==3 and len(set(vals))==1
    if event.get('protected_human'):
        if any(s!=norm(event['ja']) for s in known):
            flag('P2','protected_human_conflict','模型与此前已接受正文不同；保留人工正文，不自动重开验收。')
        return reasons or [dict(priority='P2',code='protected_human',description='沿用此前人工接受正文；本批时间映射仍是候选。')],consensus
    if event.get('kind')=='coverage_gap':
        flag('P0','vad_without_fine_text','VAD提示人声，但FW/Scribe细时间文字未覆盖；Qwen只有粗切块，可能共同漏句，也可能背景人声/音乐或时间误差。')
        return reasons,consensus
    if len(norm(event.get('ja','')))>=6 and len(known)<3:
        flag('P0','possible_missing_utterance','至少一路无对应文本；可能漏句或对齐失败，不能直接补写。')
    if len(known)>1:
        negative=lambda s:bool(re.search(r'ない|なかった|ません|なく|ずに|ぬ$',s))
        passive=lambda s:bool(re.search(r'され|られ|させ',s))
        if len({negative(s) for s in known})>1:
            flag('P0','negation_conflict','否定形式不一致，可能改变句义；规则只作风险提示。')
        if len({passive(s) for s in known})>1:
            flag('P0','voice_conflict','受身/使役形式候选不一致，需核对施受关系。')
        for family in [('終わる','おる'),('歌うと','歌と','歌あと'),('触った','触って','食べ物'),('拭いて','吹いて')]:
            sets=[tuple(w for w in family if w in s) for s in known]
            if len(set(sets))>1 and any(sets):
                flag('P0','key_action_conflict','关键动作/条件表达候选不同：'+'／'.join(family))
        names=('三川','三河','美琴','峯田','峰田','芹沢','鶴崎','小糸','小鳥','霧子','切り込','羽那','はな','ハルキ','はるき')
        fourth=norm(event.get('evidence',{}).get('agy',{}).get('text',''))
        observed=[set(w for w in names if w in s) for s in known+([fourth] if fourth else [])]
        if len({tuple(sorted(s)) for s in observed if s})>1:
            flag('P0','identity_term_conflict','人物或角色称呼存在不同候选，不据模型票数指定身份。')
        distance=max(1-difflib.SequenceMatcher(None,a,b,autojunk=False).ratio()
                     for i,a in enumerate(known) for b in known[i+1:])
        if distance>=0.32:
            flag('P1','text_disagreement','归一化文本差异明显；也可能包含分句和对齐误差。')
        elif len(set(known))>1:
            def content(s):
                s=re.sub(r'^(?:あの|えっと|ええ|まあ|うん|え|あ)+','',s)
                return re.sub(r'(?:うん|ね|よ)+$','',s)
            if len({content(s) for s in known if content(s)})>1:
                flag('P1','lexical_content_disagreement','即使只差少数字符，内容词仍有不同候选；不只按最大字符差筛选。')
        if fourth and any(negative(s)!=negative(fourth) for s in known) and consensus:
            flag('P0','fourth_negation_conflict','三路一致但与AGY否定形式不同；保留第四方独立分歧，不让共识裁决。')
        if fourth and consensus:
            for family in [('終わる','おる'),('歌うと','歌と','歌あと')]:
                if tuple(w for w in family if w in known[0])!=tuple(w for w in family if w in fourth) and any(w in joined_text for w in family for joined_text in (known[0],fourth)):
                    flag('P0','fourth_action_conflict','三路一致但第四方动作/条件候选不同：'+'／'.join(family))
    joined=' '.join(known)
    if re.search(r'歌あと|東新大|セクステップ|行き継ぎ',joined):
        flag('P0','suspicious_homophone','出现已知音近误识型词形；即使模型一致也需语义复核，不自动纠正。')
    if re.search(r'［|\[|聞き取り|待校|不明',event.get('ja','')):
        flag('P1','uncertain_text','保留明确不确定标记。')
    if consensus and re.search(r'ない|され|られ|終わ|触|食べ',joined):
        flag('P1','critical_consensus','模型一致但涉及否定、施受或动作；共识不是声学正确证明。')
    if consensus and known[0]!=norm(event.get('ja','')):
        flag('P1','consensus_reference_disagreement','三模型一致但与既有文字参考不同；参考和共识都不能直接代替原音裁决。')
    if re.search(r'ちゃん|さん|衣装|アンティーカ|エースライブ|イマジナリー',joined) and not consensus:
        flag('P1','term_or_nickname','专名、昵称或节目用语存在差异，优先按语境核对。')
    return reasons or [dict(priority='P2',code='normal_candidate',description='未触发规则；仍须整段播放验收，不能排除共同误识。')],consensus


def union_ranges(ranges):
    result=[]
    for a,b in sorted(ranges):
        if b<=a:continue
        if result and a<=result[-1][1]:result[-1][1]=max(result[-1][1],b)
        else:result.append([a,b])
    return result


def coverage_gaps(vad_ranges, fine_ranges, minimum_ms=500):
    fine=union_ranges(fine_ranges);result=[]
    for a,b in vad_ranges:
        pieces=[[a,b]]
        for x,y in fine:
            next_pieces=[]
            for p,q in pieces:
                if y<=p or x>=q:next_pieces.append([p,q])
                else:
                    if x>p:next_pieces.append([p,min(x,q)])
                    if y<q:next_pieces.append([max(y,p),q])
            pieces=next_pieces
            if not pieces:break
        result.extend([p,q] for p,q in pieces if q-p>=minimum_ms)
    return union_ranges(result)


def context_windows(events, pad_ms=5000, lower=0, upper=10**9):
    """15–30s proposed tasks; preserve boundaries and reasons; no submission here."""
    windows=[]
    for e in events:
        if e.get('priority')!='P0' or e.get('protected_human'):continue
        a=max(lower,e['start_ms']-pad_ms);b=min(upper,e['end_ms']+pad_ms)
        if b-a<15000:
            extra=15000-(b-a);a=max(lower,a-extra//2);b=min(upper,max(b,a+15000))
        if b-a>30000:b=a+30000
        if windows and a<=windows[-1]['end_ms']+1000 and max(b,windows[-1]['end_ms'])-windows[-1]['start_ms']<=30000:
            windows[-1]['end_ms']=max(b,windows[-1]['end_ms']);windows[-1]['event_ids'].append(e['id'])
        else:windows.append(dict(start_ms=a,end_ms=b,event_ids=[e['id']]))
    return windows


def merge_human_record(base_event, incoming, *, actor):
    """A model refresh cannot overwrite human acceptance; human edits require explicit override."""
    if actor not in ('human','model'):
        raise ValueError('Unknown actor')
    protected=base_event.get('protected_human') or base_event.get('acceptance')=='HumanAccepted'
    changed=any(incoming.get(k,base_event.get(k))!=base_event.get(k) for k in ('ja','zh','start_ms','end_ms','exclude_from_srt'))
    if protected and changed and (actor!='human' or not incoming.get('human_override')):
        raise ValueError('Human-accepted content is protected')
    if actor=='model' and incoming.get('acceptance') in ('HumanAccepted','AudioVerified'):
        raise ValueError('Model output cannot assert human acceptance or audio verification')
    result={**base_event,**incoming}
    if result.get('audio_verification'):
        v=result['audio_verification']
        if actor!='human' or not v.get('declared_by_reviewer') or not v.get('audio_sha256') or not v.get('reviewer'):
            raise ValueError('AudioVerified requires an explicit reviewer record and audio provenance')
    return result
