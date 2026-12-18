"""Prepare reversible Japanese subtitle candidates from already attached evidence.

The engine edits text only. Model families, text placement and prior spelling
are separate evidence. Nearby words can raise a question, never authorize an edit.
"""
import hashlib
import json
import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from asr_anomaly_detector import negative_form_count
from content_risk_rules import VOICE_FORM
from review_ui.editorial_sources import protected

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / 'config/review_ui/preedit_terms.json'
FAST = ('hydrogen', 'flash')
TIMED = ('scribe', 'fw', 'fw_short')
PUNCT = re.compile(r'[\s、。！？!?「」『』・,，.〜～ー]')
NAME = r'[一-龯々ぁ-ゖァ-ヺー]{1,12}?'
INTRO = re.compile(r'^(?:(?:は[ーぁ]?い|どうも|こんにちは|こんばんは)[、。！!\s]*)?'
                   rf'(?P<pair>(?P<character>{NAME})(?:の)?役(?:の)?(?P<actor>{NAME}))'
                   r'(?:で[ーぇ]?す|と申します)[。！!\s]*$')
# For corroboration a timed cue may cut the copula after で; the two names still count.
HEARD_PAIR = re.compile(rf'(?:は[ーぁ]?い[、。！!\s]*)?(?P<character>{NAME})(?:の)?役(?:の)?(?P<actor>{NAME})'
                        r'(?:で[ーぇ]?(?:す)?|と申します)?[。、！!\s]*$')
REACTION = re.compile(r'^(?:う[ーん]+|え[ーんっ]+|はい|あ[ーっ]+|そう|そうそう|そうだね|見せて|あげる|やった|いいよ)$')
SPLIT = re.compile(r'[。！？!?、\s]+')
# Only scoped, surface-specific substitutions are eligible for automatic editing.
# Other grammatical, entity and acoustic differences become suggestions or issues.
LEXICAL = (
    ('ウィク','ウインク',r'ウィク(?=し)','动作词缺少拨音「ン」','ウインク'),
    ('ピンク','ウインク',r'ピンク(?=サービス)','同段在谈眨眼，同句多个声学来源均为「ウインクサービス」','ウインク'),
    ('赤いバー','アーカイブ',r'(?<=まだ)赤いバー(?=ある)','回看录像的上下文，词界被切成了颜色和物件',None),
    ('効きいっちゃう','聞き入っちゃう',r'効きいっちゃう','听得入神的复合动词被拆成了「効き」',None),
    ('待っとた','待っとった',r'待っとた(?=よ)','「待っとった」的促音脱落',None),
    ('改正','快晴',r'(?<=ここは今)改正(?=だ)','前句谈天气和雨报，本句指此处天气',None),
)
SEMANTIC = (
    (r'そのあなたの',r'その(?:後|あと)の', '「あなたの」指人，「その後の」指后面的时间'),
    (r'目が来る',r'目(?:が)?(?:合ってる|合う)', '視線の动作与镜中人是否对上眼'),
    (r'着てた|着た',r'[聴聞]けた', '穿着衣服与听到演出的动作不同'),
    (r'戻って',r'踊って', '返回与跳舞是不同动作'),
    (r'歌ない',r'歌えない', '是否能唱的可能形缺失'),
    (r'同じ曲',r'同じ(?:意見|キー|キャンディング|キャンプ)', '谈同一首歌、相同意见或相同调性会改变意思'),
)
TITLE_CONTEXT = re.compile(r'(?P<term>[ァ-ヺー]{3,12})(?=はこれだ)|(?P<title>晴れ晴れ)(?=の時に|歌って)')
NICKNAME = re.compile(r'(?P<name>[ァ-ヺー]{2,8})(?=ちゃん|さん)')
SENTENCE_END = re.compile(r'(?:です|ます|ね|よ|た|る|て)[。！？!]?$')


def compact(text):
    return PUNCT.sub('', unicodedata.normalize('NFKC', text))


def reading(text):
    return ''.join(chr(ord(c)-96) if 'ァ' <= c <= 'ヶ' else c
                   for c in compact(text).replace('櫻','桜'))


@lru_cache(maxsize=1)
def project_knowledge():
    def read(path):
        data = path.read_bytes()
        return json.loads(data), dict(path=str(path.relative_to(ROOT)), sha256=hashlib.sha256(data).hexdigest())
    terms, _ = read(CONFIG)
    cast, cast_ref = read(ROOT/terms['cast'])
    titles, titles_ref = read(ROOT/terms['project_terms'])
    return dict(terms, members=cast['members'], cast_ref=cast_ref, titles=titles, titles_ref=titles_ref)


def excerpt(item, **extra):
    return {**{k:item[k] for k in ('model','text','ref','precision','record','records','chars','start_ms','end_ms')
                if k in item}, **extra}


def attached(row, sources):
    """Only local anchored spans/words contribute votes. Six-second context stays in the source drawer."""
    lo, hi = row['start_ms'], row['end_ms']
    evidence = {}
    for role, records in sources.items():
        if role == 'unplaced':
            continue
        valid = []
        for r in records:
            if not r.get('ref') or not r.get('text') or r.get('precision') in ('unplaced', 'nearby'):
                continue
            if r.get('start_ms',hi) >= hi or r.get('end_ms',lo) <= lo:
                continue
            item = excerpt(r)
            if r.get('words') is not None:
                words = [w for w in r['words'] if 2*lo <= w['start_ms']+w['end_ms'] < 2*hi]
                if not words:
                    continue
                item.update(text=''.join(w['text'] for w in words), records=[w['record'] for w in words],
                            start_ms=words[0]['start_ms'],end_ms=words[-1]['end_ms'])
            elif role in TIMED and not (lo <= (r['start_ms']+r['end_ms'])/2 < hi):
                continue
            valid.append(item)
        evidence[role] = valid
    return evidence


def items(ev, roles):
    return [x for k in roles for x in ev.get(k, ())]


def matches(ev, roles, pattern):
    return [x for x in items(ev,roles) if re.search(pattern, x['text'])]


def in_slot(before, span, observed, target):
    """Require the replacement at this occurrence, never elsewhere in the same sentence."""
    a,b=span
    left,old,right = [reading(t) for t in (before[:a],before[a:b],before[b:])]
    original=left+old+right
    line=reading(observed)
    if not line or line==original:
        return False
    align=SequenceMatcher(None,original,line,autojunk=False)
    if any(i <= len(left) and len(left)+len(old) <= i+n for i,j,n in align.get_matching_blocks()):
        return False
    for m in re.finditer(target,line):
        new=m[0]
        if new in original and line.count(new)<=original.count(new):
            continue
        # Multiple equal seed tokens may only borrow as many replacement occurrences
        # as the source actually locates. A partial line with one echo cannot prove two.
        if left.count(old) >= line.count(new):
            continue
        if line==new and original.count(old)==1 and len(old)*3>=len(original)*2:
            return True
        if not left and not right:
            if m.span()==(0,len(line)):
                return True
            continue
        l=next((n for n in range(min(5,len(left),m.start()),0,-1) if left[-n:]==line[m.start()-n:m.start()]),0)
        r=next((n for n in range(min(5,len(right),len(line)-m.end()),0,-1) if right[:n]==line[m.end():m.end()+n]),0)
        if l>=2 or r>=2 or (l+r>=1 and (not left or not right) and len(line)-len(new)<=2):
            return True
    return False


def for_spelling(ev, roles):
    candidates=items(ev,roles)
    for role in roles:
        group=ev.get(role,[])
        if len(group)<2 or role not in FAST:
            continue
        if any(not str(r.get('record','')).isdigit() or r['ref']!=group[0]['ref'] or
               (r['start_ms'],r['end_ms'])!=(group[0]['start_ms'],group[0]['end_ms']) for r in group):
            continue
        order=[int(r['record']) for r in group]
        if order==list(range(order[0],order[0]+len(group))):
            candidates.append(dict(model=group[0]['model'],text=''.join(r['text'] for r in group),
                ref=group[0]['ref'], records=order, source_spans=[excerpt(r) for r in group],
                precision='window', start_ms=group[0]['start_ms'],end_ms=group[0]['end_ms']))
    return candidates


def prior(knowledge, term, row):
    history = knowledge['history']
    sample = history['examples'].get(term)
    if not sample or (row['start_ms'] < sample['end_ms'] and sample['start_ms'] < row['end_ms']):
        return []
    return [dict(model='历史人工接受稿', text=sample['text'], ref=dict(path=history['path'],
        sha256=history['sha256'],cue=sample['cue']), start_ms=sample['start_ms'],
        end_ms=sample['end_ms'], precision='spelling_prior')]


def cast_fact(knowledge, member):
    return dict(model='项目角色与声优表', text=member['character_jp']+' ／ '+member['actor'],
                ref=knowledge['cast_ref'],precision='spelling_prior')


def names(knowledge, term):
    return {reading(s) for s in (term, *knowledge['readings'].get(term,()))}


def intro_support(knowledge, ev, member):
    character, actor = member['character_jp'], member['actor']
    possible = []
    for r in items(ev, FAST):
        line = INTRO.fullmatch(r['text'].strip())
        if line and line['character'] == character and line['actor'] == actor:
            possible.append(r)
    if not possible:
        return []
    # A short pause or the last syllable of です can be outside the cue.
    # Require the *same local source* to hear both sides of 役 and the actual actor.
    aliases = names(knowledge, character)
    aligned = [r for r in items(ev,TIMED) if any(alias+'役の'+reading(actor) in reading(r['text'])
                                                   for alias in aliases)]
    return [*possible,*aligned,cast_fact(knowledge, member)] if aligned else []


def unique(items_):
    seen, result = set(), []
    for item in items_:
        key = (item.get('model'),item.get('text'),item.get('start_ms'),item.get('end_ms'),str(item.get('ref')))
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def analyze(row, parent, ev, context, established, knowledge):
    source = parent['editorial']['sources']
    before = row['ja']
    original = ''.join(x['text'] for x in source.get('qwen', ())) or None
    edits, issues = [], []
    recommendation = None
    locked = bool(protected(row) or row.get('review_only') or row.get('kind') == 'coverage_gap'
                  or parent['editorial'].get('seed') == 'saved')
    editorial = parent['editorial'].get('seed') == 'editorial'
    uncertain_overlap = bool(row.get('overlap') or re.search('重叠|叠音|overlap|多人同时',
            str(row.get('content_risk_flags',[]))+str(row.get('pending',[])),re.I))
    def edit(a,b,value,reason,evidence):
        if locked or uncertain_overlap or before[a:b] == value or any(a < e['end'] and e['start'] < b for e in edits):
            return
        edits.append(dict(start=a,end=b,before=before[a:b],after=value,reason=reason,
                          evidence=unique(evidence),confidence='high',needs_human=False))
    def issue(kind,reason,fragment,alternatives,scope='text', **kw):
        issues.append(dict(kind=kind,scope=scope,reason=reason,draft_fragment=fragment,
            alternatives=unique(alternatives),needs_human=True,start_ms=kw.pop('start_ms', row['start_ms']),
            end_ms=kw.pop('end_ms', row['end_ms']),**kw))
    def favor(a,b,replacement,reason,evidence):
        nonlocal recommendation
        if not recommendation and not locked and before[a:b] != replacement:
            recommendation=dict(text=before[:a]+replacement+before[b:], start=a,end=b,
                before=before[a:b],after=replacement,reason=reason,evidence=unique(evidence),confidence='moderate')
    intro = INTRO.fullmatch(before.strip()) if before == before.strip() else None
    if intro and not locked and not editorial:
        pairs = [(member,proof) for member in knowledge['members'] if (proof:=intro_support(knowledge,ev,member))]
        candidate_set = {m['character_jp']+'役の'+m['actor'] for m,p in pairs}
        local_intro = items(ev,TIMED)
        # A fully attested competing pair or a second introduction is a real identity-of-the-text ambiguity.
        competing = [x for x in items(ev, FAST+TIMED) if x['text'].count('役')>1 or
                     any(m['actor'] in x['text'] and '役' in x['text'] and
                         m['character_jp']+'役の'+m['actor'] not in candidate_set for m in knowledge['members'])]
        if pairs:
            agreed = pairs[0][0]
            for x in local_intro:
                other=HEARD_PAIR.fullmatch(x['text'].strip())
                if (other and 'の' not in other['actor'] and
                        reading(other['character'])==reading(intro['character']) and
                        reading(other['actor'])==reading(intro['actor']) and
                        (reading(intro['character']) not in names(knowledge,agreed['character_jp'])
                         or reading(intro['actor'])!=reading(agreed['actor']))):
                    competing.append(x)
        if len(pairs)==1 and not competing and not any(m['character_jp'] == intro['character'] and
                m['actor'] == intro['actor'] and m != pairs[0][0] for m in knowledge['members']):
            member, proof = pairs[0]
            a,b = intro.span('pair')
            edit(a,b,member['character_jp']+'役の'+member['actor'],
                 '同一自我介绍内角色与声优词序相符，原片词时轴支持读音，按角色表恢复正式写法。',proof)
            if not uncertain_overlap:
                established.append((row['start_ms'],member,proof,row.get('source_id'),row.get('audio_sha256')))
        elif not any(intro['character']==m['character_jp'] and intro['actor']==m['actor'] for m in knowledge['members']):
            issue('cast_pair','自我介绍未与项目角色及声优对应，需核对同一句的两个名字。',intro['pair'],
                  items(ev,FAST)+local_intro)
    if not locked and not editorial:
        for old,new,pattern,reason,historical in LEXICAL:
            for m in re.finditer(pattern,before):
                if old=='改正' and not re.search('天気|雨予報|青空|晴れ間',context):
                    continue
                if old=='ピンク' and not re.search('ウ[ィイ]ンク|ウィク',context):
                    continue
                target = r'う[ぃい]んく' if new=='ウインク' else re.escape(reading(new))
                def at_slot(roles):
                    return [x for x in for_spelling(ev,roles) if in_slot(before,m.span(),x['text'],target)]
                fw,scribe,fast = at_slot(('fw','fw_short')),at_slot(('scribe',)),at_slot(FAST)
                retained = [x for x in items(ev,TIMED) if reading(x['text'])==reading(before)]
                # If a plausible incumbent is independently heard at precisely this slot,
                # leave a recommendation, even when the alternatives agree with each other.
                supported = ((fast and (fw or scribe)) or (scribe and fw)) and not retained
                if supported:
                    proof = [*fast,*scribe,*fw,*prior(knowledge,historical,row)]
                    edit(*m.span(),new,reason,proof)
                elif fast or fw or scribe:
                    issue('lexical_reading',reason+'。同窗证据不足以直接落笔。',old,[*fast,*scribe,*fw])
                    favor(*m.span(),new,reason,[*fast,*scribe,*fw])
        for member in knowledge['members']:
            short = next((k for k in knowledge['readings'] if k!=member['character_jp']
                          and member['character_jp'].endswith(k)), None)
            if short is None:
                continue
            for m in re.finditer(r'([ァ-ヺー]{2,8}|[一-龯]{2})(?=について|の衣装|ちゃん|さん)',before):
                old = m[0]
                if old==short:
                    continue
                named = [x for x in items(ev,FAST) if in_slot(before,m.span(),x['text'],re.escape(reading(short)))]
                if not named:
                    continue
                local = [x for x in items(ev,TIMED) if any(in_slot(before,m.span(),x['text'],re.escape(n)) for n in names(knowledge,short))]
                antecedents = [p for t,mm,p,s,a in established if mm==member and 0 < row['start_ms']-t < 16000
                               and s==row.get('source_id') and a==row.get('audio_sha256')]
                same_sound = reading(old) in names(knowledge,short)
                preview=before[:m.start()]+short+before[m.end():]
                retained=[x for x in items(ev,TIMED) if reading(old) != reading(short) and
                    (reading(x['text'])==reading(before) or
                     in_slot(preview,(m.start(),m.start()+len(short)),x['text'],re.escape(reading(old))))]
                if retained and not same_sound:
                    issue('conflicting_name','同一位置另有声学依据支持原称呼，不能据角色表替换。',old,[*retained,*named,*local])
                elif (local and (same_sound or short[0]==old[0])) or (same_sound and antecedents):
                    edit(*m.span(),short,'同句位置和角色表支持该角色名的正式写法。',
                         [*named,*local,*(antecedents[-1] if antecedents else []),cast_fact(knowledge,member),
                          *prior(knowledge,short,row)])
        for wrong,other,reason in SEMANTIC:
            for m in re.finditer(wrong,before):
                found=[(x,match[0]) for x in items(ev,FAST+TIMED) if (match:=re.search(other,x['text']))]
                if found:
                    issue('semantic_conflict',reason+'，请核听标出的词。',m[0],[x for x,_ in found])
                    values={v for _,v in found}
                    # A preferred reading requires an independently located corroboration.
                    # One partial Scribe/main-vocal read cannot rank an inaudible sung phrase.
                    independent = any(x in items(ev,FAST) for x,_ in found) and any(x in items(ev,TIMED) for x,_ in found)
                    if len(values)==1 and independent:
                        choice=next((v for x,v in found if x in items(ev,('scribe',))),found[0][1])
                        favor(*m.span(),choice,reason,[x for x,v in found if v==choice])
        for m in TITLE_CONTEXT.finditer(before):
            term = m.group('term') or m.group('title')
            if term in knowledge['titles']:
                continue
            alternatives=items(ev,FAST+TIMED)
            if any(compact(term) not in compact(x['text']) for x in alternatives):
                issue('title_reading','在歌名或演出段落语境中有不同读法，需确认正式标题。',term,alternatives)
        for m in NICKNAME.finditer(before):
            if any(e['start']<=m.start() and e['end']>=m.end() for e in edits):
                continue
            variants = [x for x in items(ev,FAST+TIMED) if re.search('[ぁ-んァ-ヺ]{2,7}ちゃん',x['text'])
                        and reading(m[0]+'ちゃん') not in reading(x['text'])]
            if variants:
                issue('nickname','昵称音节有分歧，需核对称呼及项目读法。',m[0],variants)
        for m in re.finditer(r'[ァ-ヺぁ-ん]{2,5}(?=[。！!？?]?$)',before):
            if not re.search(r'来ました[。！!、]',before[:m.start()]) or m[0] in ('ました','でした'):
                continue
            alternatives=[x for x in items(ev,FAST+TIMED)+source.get('unplaced',[]) if re.search('りん|リン|かり|果凛',x['text'],re.I)]
            if alternatives:
                issue('possible_nickname','登场时的呼称被截断，不同来源给出不同名字。',m[0],alternatives)
        diagnose(row, before, ev, source, context, edits, issues, issue, favor, knowledge)
    if editorial:
        alternatives = items(ev, ('qwen', 'fw', 'flash', 'hydrogen', 'scribe'))
        for question in row.get('editorial_review_questions', []):
            issue(question['kind'], question['question'], before, alternatives,
                  id=question['id'], start_ms=question['start_ms'], end_ms=question['end_ms'])
        if not row.get('editorial_review_questions'):
            # Identify conflicting readings at the same anchor, ignoring only spacing and punctuation.
            qwen = compact(original or '')
            fw = compact(''.join(x['text'] for x in source.get('fw', [])))
            flash = compact(''.join(x['text'] for x in source.get('flash', [])))
            if qwen and fw and fw == flash and fw != qwen:
                issue('aligned_readings', '同位置 FW 和 Flash 的读法一致，Qwen 投影不同。请结合原音核对。', before, alternatives)
    # Content knowledge cannot identify a voice. Keep identity and text on different queues.
    identity_accepted = (row.get('identity_acceptance_current') is True and row.get('speaker') and
            (row.get('identity_acceptance') or {}).get('speaker') == row['speaker']) or (
            row.get('status')=='HumanConfirmed' and row.get('identity_acceptance_current') is not False and row.get('speaker'))
    if not row.get('review_only') and not identity_accepted:
        issue('speaker_unassigned','声音身份待归属。','',[],scope='identity')
    candidate=before
    for e in sorted(edits,key=lambda e:e['start'],reverse=True):
        candidate=candidate[:e['start']]+e['after']+candidate[e['end']:]
    # A partial suggestion must preserve all independently settled changes in the same cue.
    if recommendation and edits:
        a,b=recommendation['start'],recommendation['end']
        if any(e['start']<b and a<e['end'] for e in edits):
            recommendation=None
        else:
            offset=sum(len(e['after'])-(e['end']-e['start']) for e in edits if e['end']<=a)
            recommendation['text']=candidate[:a+offset]+recommendation['after']+candidate[b+offset:]
    text_pending=any(i['scope']=='text' for i in issues)
    level='HUMAN_DECISION' if any(i['scope'] in ('text','timing') for i in issues) else (
        'AUTO_CORRECT' if edits else 'RECOMMENDED_CORRECTION')
    disposition = ('PROTECTED_DRAFT' if locked else 'NEEDS_DECISION' if level=='HUMAN_DECISION'
                   else 'CORRECTED' if edits else 'SUGGEST_CHANGE' if recommendation else 'KEEP_DRAFT')
    return dict(reviewed_by='mainbrain', level=level,disposition=disposition, original_qwen=original,before=before,candidate=candidate,
                edits=sorted(edits,key=lambda e:e['start']),issues=issues,recommendation=recommendation,
                text_needs_human=text_pending,protected=locked,confidence='review' if text_pending else 'candidate',
                offset_unit='unicode_codepoint', offset_interval='[start,end)')


def reaction_context(source,row):
    near=[]
    for block in source.get('scribe',[]):
        phrase=[]
        for word in block.get('words',[]):
            if compact(word['text']):
                phrase.append(word)
                continue
            if not phrase:
                continue
            a,b=phrase[0]['start_ms'],phrase[-1]['end_ms']
            text=''.join(w['text'] for w in phrase)
            if (b<=row['start_ms'] or a>=row['end_ms']) and max(row['start_ms']-b,a-row['end_ms'])<=3000 and REACTION.fullmatch(text):
                near.append(dict(model=block['model'],text=text,ref=block.get('ref'),precision='nearby_unassigned',
                                 start_ms=a,end_ms=b,records=[w['record'] for w in phrase]))
            phrase=[]
    return near


def diagnose(row,before,ev,source,context,edits,issues,issue,favor,knowledge):
    q=compact(before)
    acoustic=items(ev,TIMED)
    fast=items(ev,FAST)
    backup=items(ev,('transcribe',))
    for risk in row.get('content_risk_flags') or ():
        code=risk.get('code','') if isinstance(risk,dict) else str(risk)
        if code.startswith(('negation_form_mismatch','voice_form_mismatch','unsourced_candidate','historical_misrecognition')):
            issue('existing_content_risk','原有正文检查提示 '+code+'，需核实这一句的读法。',before,acoustic+fast)
    if not q or (not acoustic and not fast) or (not items(ev,('qwen',)) and not row.get('review_only') and
                (len(q)<=6 or not acoustic)):
        issue('missing_draft','Qwen 没有可定位的正文。短句需核听，邻句词保留其实际时间。',
              before,fast+acoustic+reaction_context(source,row)+backup)
    if re.search(r'重叠|叠音|overlap|多人同时',str(row.get('content_risk_flags',[]))+str(row.get('pending',[])),re.I) or row.get('overlap'):
        issue('overlap','原片记录标有同时发言，需按原音确定能听清的内容。',before,acoustic+fast)
    for r in source.get('unplaced',[]):
        text=compact(r['text'])
        if len(text)>=7 and text not in q and text not in compact(context) and (
                any(k in text for k in ('ない','だよ','だった','でした','です','して','から','けど'))):
            issue('unplaced_turn','模型在本窗另有带谓语的发言，顺序和归句待听。',before,[excerpt(r),*acoustic])
            break
        if len(text)>=7 and text not in q and any(compact(x['text'])==text for x in source.get('unplaced',[]) if x.get('model')!=r.get('model')):
            issue('unplaced_turn','两份逐句转写把同一句放在邻窗，句序须按原音核对。',before,[excerpt(r),*acoustic])
            break
    if re.fullmatch(r'(この|その|あの)\1',q) and any(len(compact(x['text']))>len(q) and
            q not in compact(x['text']) for x in fast+acoustic):
        issue('sentence_boundary','指示词重复或接下句的名词被拆开，保留重复并连听两句。',before,fast+acoustic+backup)
    if len(q)<=9:
        different=[r for r in fast if len(compact(r['text']))>=2 and
                   not (q in compact(r['text']) or compact(r['text']) in q)]
        if different and (REACTION.fullmatch(q) or q in ('この','その','これ','かも') or
                          any(REACTION.fullmatch(compact(r['text'])) for r in different)):
            issue('short_response','短回应有不同听法或归句位置，仅凭相近模型不能补写。',before,different+acoustic+backup)
    trailing=re.search(r'[。！？!]([あえお]っ?)[、,]$',before)
    if trailing and any(compact(x['text']).endswith(q[:-len(trailing[1])]) for x in acoustic+backup):
        issue('clipped_reply','句尾只投影出一个感叹音，原音可能另起一轮。',trailing[1],fast+acoustic+backup,scope='timing')
    for x in acoustic:
        for m in re.finditer(r'([一-龯][ぁ-ん]{1,2}?)(?:の|、|\s)*\1',x['text']):
            if q.count(m[1])==1 and len(q)<=14 and not any(i['kind']=='lexical_repeat' for i in issues):
                issue('lexical_repeat','有逐句来源听到「'+m[1]+'」重复，请核对次数与接话顺序。',m[1],[x,*fast,*backup])
    if re.search(r'[,、]?[しは]$',before) and len(q)>2 and any(
            q[-1] not in compact(x['text'])[-2:] for x in acoustic if compact(x['text'])):
        issue('sentence_boundary','句尾的单音可能属于下一句。',before[-1:],acoustic+fast+backup,scope='timing')
    if q in ('かも','しか','い読める') and any('し'+q in compact(x['text']) or
            (q.startswith('い') and 'はい' in compact(x['text'])) for x in acoustic+fast+backup):
        issue('sentence_boundary','词首可能落在前句，须与前一句连听。',before,acoustic+fast+backup,scope='timing')
    # Detect additional reactions/repetition without swallowing the rest of the clause
    # or moving words between turns. A window-level "うん" alone never rewrites text.
    for token in ('ごめん','うん','そうそう','そうだね','いいよね','ありがとう','かわいい'):
        n=compact(before).count(token)
        extra=[r for r in fast+acoustic if compact(r['text']).count(token)>n and
               (len(q)>len(token) or len(q)==0)]
        real_repeat=len([r for r in extra if r in acoustic and compact(r['text']).count(token)>=n+2])
        corroborated=any(x in fast for x in extra) and any(x in acoustic for x in extra)
        if extra and (real_repeat or corroborated):
            issue('reply_count','同窗证据含额外的「'+token+'」，次数或轮次待听。',token,extra)
    for kind,measure in (('polarity',negative_form_count),('voice',lambda s:bool(VOICE_FORM.search(s))),
                         ('tense',lambda s:tuple(re.findall(r'(?:あった|ある|でした|だった)',s)))):
        opposed=[r for r in fast+acoustic if abs(len(compact(r['text']))-len(q)) <= max(4,len(q)//4)
                 and SequenceMatcher(None,compact(r['text']),q,autojunk=False).ratio()>=.70
                 and measure(r['text'])!=measure(before)]
        if any(r in fast for r in opposed) and any(r in acoustic for r in opposed):
            issue(kind,{'polarity':'否定或可能形有变化','voice':'使役或被动的读法有分歧','tense':'谓语时态或存在状态有分歧'}[kind]+'，请核听谓语。',before,opposed)
    # Near-identical, scoped readings with a stable common frame can rank an alternative
    # without silently replacing an unfamiliar noun or an ambiguous action.
    if not any(i['scope']=='text' for i in issues) and not edits and q:
        for r in fast:
            other=compact(r['text'])
            if len(other)<3 or other==q or not any(compact(x['text'])==other for x in acoustic):
                continue
            ops=SequenceMatcher(None,q,other,autojunk=False).get_opcodes()
            diff=[(i,j,a,b) for tag,i,j,a,b in ops if tag=='replace']
            if len(diff)!=1 or any(tag not in ('equal','replace') for tag,*_ in ops):
                continue
            i,j,a,b=diff[0]
            if len(q)-(j-i)<3 or before.count(q[i:j])!=1:
                continue
            pos=before.index(q[i:j])
            favor(pos,pos+j-i,other[a:b],'同窗有相同的词框与另一读法，保留原稿供编辑选择。',
                  [r,*[x for x in acoustic if compact(x['text'])==other]])
            break
    # Search the actual keyterm catalogue only when a near-homophone occurs
    # with the same local reconstruction. Directory membership alone never supplies speech.
    for term in knowledge['titles']:
        if len(term)<4 or term in before:
            continue
        proof=matches(ev,FAST,re.escape(term))
        if not proof:
            continue
        for token in re.findall('[ァ-ヺー]{3,}',before):
            if SequenceMatcher(None,reading(token),reading(term)).ratio()>=.70:
                issue('project_term','项目目录有接近的正式写法，须核对本句是否在说该词。',token,
                      [*proof,dict(model='项目词表',text=term,ref=knowledge['titles_ref'],precision='spelling_prior')])
                break


# Small grammar units that often straddle a projected chunk boundary. Only flag
# the pair if another located reading places the intact expression inside one cue.
BRIDGES = ((r'(当日|当時|本番|前日|昨日|今日)$',r'^((?:は|に|も)ね)'),
           (r'(し)$',r'^(かも)'), (r'(は)$',r'^(い)'), (r'(できま)$',r'^(した|す)'))


def check_boundaries(left,right,parents,evidence):
    if (left.get('source_id'),left.get('audio_sha256'))!=(right.get('source_id'),right.get('audio_sha256')):
        return
    if not -300 <= right['start_ms']-left['end_ms'] <= 650:
        return
    if any(parents[r['id']]['editorial'].get('seed') == 'editorial' for r in (left, right)):
        return  # Qwen-only chunk boundaries do not describe an edited bilingual draft.
    led=parents[left['id']]['editorial']['preedit']
    red=parents[right['id']]['editorial']['preedit']
    if not led['original_qwen'] or not red['original_qwen']:
        return
    a,b=compact(led['original_qwen']),compact(red['original_qwen'])
    for ending,opening in BRIDGES:
        tail,head=re.search(ending,a),re.search(opening,b)
        if not tail or not head:
            continue
        joined=tail[0]+head[0]
        references=[r for k in (left['id'],right['id']) for r in items(evidence[k],FAST+TIMED)
                    if joined in compact(r['text'])]
        if not references:
            continue
        for row,edit_record,fragment in [(left,led,tail[0]),(right,red,head[0])]:
            if edit_record['protected'] or any(i['kind']=='cross_cue_boundary' for i in edit_record['issues']):
                continue
            edit_record['issues'].append(dict(kind='cross_cue_boundary',scope='timing',needs_human=True,
                reason='「'+joined+'」被分到相邻两句，其他来源把这段话连在一起。请连听两句定界。',draft_fragment=fragment,
                alternatives=unique(references),start_ms=left['start_ms'],end_ms=right['end_ms']))
            edit_record['level']='HUMAN_DECISION'
            edit_record['disposition']='NEEDS_DECISION'
        return


def apply_preedit(rows, parents, *, knowledge=None):
    knowledge=project_knowledge() if knowledge is None else knowledge
    active = sorted(rows,key=lambda row:row['start_ms'])
    evidence={r['id']:attached(r,parents[r['id']]['editorial']['sources']) for r in active}
    established=[]
    for index,row in enumerate(active):
        parent=parents[row['id']]
        editorial=parent['editorial']
        # Re-rendering an unchanged candidate is idempotent. A later manual change
        # is authoritative and receives its own protected record.
        previous=editorial.get('preedit')
        if previous and row['ja']==previous['candidate'] and bool(protected(row))==previous.get('protected'):
            continue
        neighbors=[other for other in active[max(0,index-2):index+3]
                   if other.get('source_id')==row.get('source_id') and other.get('audio_sha256')==row.get('audio_sha256')
                   and other['start_ms'] < row['end_ms']+12000 and row['start_ms'] < other['end_ms']+12000]
        ctx=' '.join(x['text'] for n in neighbors for x in items(evidence[n['id']],('fw','scribe','qwen')))
        record=analyze(row,parent,evidence[row['id']],ctx,established,knowledge)
        row['ja']=record['candidate']
        editorial['preedit']=record
    for left,right in zip(active,active[1:]):
        check_boundaries(left,right,parents,evidence)
    return rows
