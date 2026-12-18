"""Verified final-Gold sidecar; does not mutate the separate GM-1 SQLite store."""
import csv
import hashlib
import json
from pathlib import Path
import re

from m2_v2_core import norm
from srt_to_ass import parse_srt_text


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def object_hash(obj):
    return hashlib.sha256(json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def snapshot(record):
    return {k:record.get(k) for k in ('id','start_ms','end_ms','ja','zh')}


def build_memory(root, catalog):
    root = Path(root).resolve()
    cases, versions = [], []
    for entry in catalog['entries']:
        folder = (root/entry['directory']).resolve()
        if not folder.is_relative_to(root):
            raise ValueError('Gold source must remain inside the project root')
        manifest_path = folder/'manifest_sha256.json'
        if sha(manifest_path) != entry['manifest_sha256']:
            raise ValueError('Pinned freeze manifest hash mismatch')
        manifest = json.loads(manifest_path.read_text())['files']
        provenance = {}
        for role in ('gold_srt','freeze_decision','event_mapping','human_feedback','intermediate_applied'):
            relative = entry[role]
            path = (folder/relative).resolve()
            if not path.is_relative_to(folder) or relative not in manifest or sha(path) != manifest[relative]:
                raise ValueError(f'Unverified Gold lineage: {role}')
            provenance[role] = {'path':str(path.relative_to(root)),'sha256':sha(path)}
        if provenance['gold_srt']['sha256'] != entry['gold_sha256']:
            raise ValueError('Final Gold does not match registered accepted version')
        decision = json.loads((folder/entry['freeze_decision']).read_text())
        if decision['status'] != 'Gold':
            raise ValueError('No explicit artifact-level Gold acceptance')
        mapping_data = json.loads((folder/entry['event_mapping']).read_text())
        events = sorted([e for e in mapping_data['events'] if not e.get('review_only') and not e.get('exclude_from_srt')],key=lambda e:e['start_ms'])
        human = {e['id']:e for e in json.loads((folder/entry['human_feedback']).read_text())['events']}
        intermediate = {e['id']:e for e in json.loads((folder/entry['intermediate_applied']).read_text())['events']}
        text = (folder/entry['gold_srt']).read_text(encoding='utf-8-sig')
        parsed = parse_srt_text(text)
        blocks = re.split(r'\n\s*\n',text.strip('\n'))
        if len(parsed) != entry['expected_cues'] or len(events) != len(parsed) or len(blocks) != len(parsed):
            raise ValueError('Ambiguous cue/event mapping or unexpected Gold cue count')
        if len({e['id'] for e in events}) != len(events):
            raise ValueError('Duplicate event IDs in freeze mapping')
        for cue,event,block in zip(parsed,events,blocks):
            if cue.start_ms != event['start_ms']:
                raise ValueError('Cue/event start mismatch; explicit remapping is required')
            lines = block.splitlines()[2:]
            if entry['bilingual_layout'] != 'equal_grouped_ja_then_zh' or len(lines)%2:
                raise ValueError('Ambiguous bilingual layout; do not infer training labels')
            half = len(lines)//2
            target = {'cue_index':cue.index,'start_ms':cue.start_ms,'end_ms':cue.end_ms,
                      'body_lines':lines,'ja':'\n'.join(lines[:half]),'zh':'\n'.join(lines[half:]),
                      'truth_scope':'user_accepted_production_content_not_independent_audio_truth',
                      'audio_verified':False,'source':provenance['gold_srt'],
                      'freeze_decision_source':provenance['freeze_decision']}
            eid = event['id']
            layers = {'human_feedback':{'value':snapshot(human[eid]) if eid in human else None,
                                         'source':provenance['human_feedback'],'role':'historical_event_not_training_target'},
                      'intermediate_applied':{'value':snapshot(intermediate[eid]) if eid in intermediate else None,
                                              'source':provenance['intermediate_applied'],'role':'intermediate_not_training_target'},
                      'final_gold':target}
            conflicts = {}
            for role in ('human_feedback','intermediate_applied'):
                value = layers[role]['value']
                conflicts[role] = [k for k in ('ja','zh','start_ms','end_ms') if value is not None and value.get(k)!=target[k]]
            cases.append({'case_id':entry['batch']+':'+eid+':'+entry['gold_sha256'][:12],
                          'batch':entry['batch'],'event_id':eid,'layers':layers,'lineage_differences':conflicts,
                          'canonical_target_role':'final_gold','canonical_target_sha256':object_hash(target),
                          'retrieval_enabled':True,'automatic_global_replacement_enabled':False})
        versions.append({'batch':entry['batch'],'current':not bool(catalog.get('current_overlay')),'gold_sha256':entry['gold_sha256'],
                         'manifest_sha256':entry['manifest_sha256'],'cue_count':len(parsed),'sources':provenance})
    overlay = catalog.get('current_overlay')
    if overlay:
        folder = (root/overlay['directory']).resolve()
        if not folder.is_relative_to(root):
            raise ValueError('Current Gold outside project')
        refs = {}
        for role in ('srt','mapping','decision'):
            p = (folder/overlay[role]).resolve()
            if not p.is_relative_to(folder) or sha(p) != overlay[role+'_sha256']:
                raise ValueError('Current Gold lineage hash mismatch: '+role)
            refs[role] = {'path':str(p.relative_to(root)),'sha256':sha(p)}
        decision = json.loads((folder/overlay['decision']).read_text())
        if decision['frozen_srt_sha256'] != overlay['srt_sha256'] or sha(root/decision['source_gold']) != overlay['parent_cumulative_sha256']:
            raise ValueError('Current freeze parent/hash mismatch')
        current_text = (folder/overlay['srt']).read_text(encoding='utf-8-sig')
        current = parse_srt_text(current_text)
        current_blocks = re.split(r'\n\s*\n',current_text.strip('\n'))
        if len(current) != overlay['expected_cues']:
            raise ValueError('Current Gold count mismatch')
        with (folder/overlay['mapping']).open(encoding='utf-8-sig',newline='') as f:
            rows = list(csv.DictReader(f))
        if [int(r['original_gold_id']) for r in rows] != list(range(1,decision['source_gold_cues']+1)):
            raise ValueError('Current version mapping is incomplete or ambiguous')
        mapped = [int(r['frozen_gold_id']) for r in rows if r['frozen_gold_id']]
        if sorted(mapped) != list(range(1,len(current)+1)):
            raise ValueError('Current mapping is not one-to-one')
        mapping = {int(r['original_gold_id']):r for r in rows}
        offsets = {e['batch']:e['parent_cumulative_offset'] for e in catalog['entries']}
        active_cases = []
        for case in cases:
            checkpoint = case['layers']['final_gold']
            original_index = offsets[case['batch']]+checkpoint['cue_index']
            row = mapping[original_index]
            case['layers']['accepted_gold_checkpoint'] = checkpoint
            if not row['frozen_gold_id']:
                case['retrieval_enabled'] = False
                case['current_disposition'] = 'omitted_in_current_gold'
                case['layers']['final_gold'] = None
                case['canonical_target_sha256'] = object_hash(None)
                active_cases.append(case)
                continue
            n = int(row['frozen_gold_id'])
            cue = current[n-1]
            lines = current_blocks[n-1].splitlines()[2:]
            if len(lines)%2:
                raise ValueError('Ambiguous current Batch07 bilingual target')
            half = len(lines)//2
            target = {**checkpoint,'cue_index':n,'batch_cue_index':checkpoint['cue_index'],
                      'original_cumulative_cue_index':original_index,'start_ms':cue.start_ms,'end_ms':cue.end_ms,
                      'body_lines':lines,'ja':'\n'.join(lines[:half]),'zh':'\n'.join(lines[half:]),
                      'source':refs['srt'],'freeze_decision_source':refs['decision'],
                      'mapping_source':refs['mapping']}
            case['layers']['final_gold'] = target
            case['case_id'] = case['batch']+':'+case['event_id']+':'+overlay['srt_sha256'][:12]
            case['canonical_target_sha256'] = object_hash(target)
            for role in ('human_feedback','intermediate_applied'):
                value = case['layers'][role]['value']
                case['lineage_differences'][role] = [k for k in ('ja','zh','start_ms','end_ms') if value is not None and value.get(k)!=target[k]]
            active_cases.append(case)
        cases = active_cases
        versions.append({'current':True,'gold_sha256':overlay['srt_sha256'],'cue_count':len(current),'sources':refs})
    return {'schema':'m2-gold-memory-1','cases':cases,'versions':versions,'catalog_sha256':object_hash(catalog),
            'policy':'Retrieve only final_gold targets; historical after-fields cannot override frozen content.'}


def validate_memory(memory, root, catalog):
    rebuilt = build_memory(root,catalog)
    if memory != rebuilt:
        raise ValueError('Memory differs from verified frozen source reconstruction')
    return True


def retrieve(memory, query, *, exclude_batch=None, limit=3):
    q = norm(query)
    qgrams = {q[i:i+2] for i in range(max(0,len(q)-1))}
    scored = []
    for case in memory['cases']:
        if case['batch']==exclude_batch or not case['retrieval_enabled']:
            continue
        gold = case['layers']['final_gold']
        text = norm(gold['ja'])
        grams = {text[i:i+2] for i in range(max(0,len(text)-1))}
        shared = len(qgrams & grams)
        if shared < 2:
            continue
        score = 2*shared/max(1,len(qgrams)+len(grams))
        scored.append((score,case['case_id'],{'case_id':case['case_id'],'score':score,
                       'event_id':case['event_id'],'batch':case['batch'],
                       'final_gold':gold,'canonical_target_sha256':case['canonical_target_sha256'],
                       'use_limit':'Context-specific spelling/editorial example; not evidence this new audio says the same thing.'}))
    return [x[2] for x in sorted(scored,key=lambda x:(-x[0],x[1]))[:limit]]
