"""Deterministic risk signals over independent raw ASR. No model/Gold reads."""
import difflib
import hashlib
import json
import re
import unicodedata
import zlib
from pathlib import Path

from m2_v2_core import coverage_gaps, norm


def read(path):
    return json.loads(Path(path).read_text())


def text_at(records, start, end):
    return ''.join(r['text'] for r in records if r['end_ms'] > start and r['start_ms'] < end)


def similarity(a, b):
    return difflib.SequenceMatcher(None, norm(a), norm(b), autojunk=False).ratio()


def has_negative_form(text):
    return negative_form_count(text) > 0


def negative_form_count(text):
    # Conservative surface cues, not a morphological parse or semantic count.
    # 出ない/来ない must count, while みんな + いつでも / 少ない must not.
    pattern = (r'なかった|ません|じゃない|ではない|なく(?:て|ても|ちゃ)|'
               r'(?:て|で|し|せ|れ|ら|か|き|く|け|こ|が|げ|さ|た|ち|つ|と|ば|べ|ま|め|も|り|る|わ|え|い|う|お|出|来|見|居)ない|^ない')
    # Removing punctuation would turn 「かな。いいね」 into a spurious 「かない」.
    return len(re.findall(pattern, unicodedata.normalize('NFKC', text).lower()))


def repetition(text):
    value = norm(text)
    longest, unit, count = 0, '', 0
    for match in re.finditer(r'(.{1,8}?)\1{2,}', value):
        if len(match[0]) > longest:
            longest, unit = len(match[0]), match[1]
            count = longest // len(unit)
    raw = value.encode()
    return {'normalized_chars': len(value), 'repeat_unit': unit, 'repeat_count': count,
            'repeat_fraction': longest / max(1, len(value)),
            'computed_utf8_zlib_ratio': len(raw) / max(1, len(zlib.compress(raw)))}


def load_sources(project):
    project = Path(project)
    meta = read(project / 'raw/fw/metadata.json')
    origin = meta['source_start_ms']
    result = {'origin_ms': origin, 'end_ms': meta['source_end_ms'], 'records': {}, 'segments': {},
              'files': {}, 'missing_fields': []}
    def track(path):
        result['files'][str(path.resolve())] = hashlib.sha256(path.read_bytes()).hexdigest()
        return read(path)
    track(project / 'raw/fw/metadata.json')
    qmeta = track(project / 'raw/qwen/metadata.json')
    smeta = track(project / 'raw/scribe/scribe_meta.json')
    scribe_absent = smeta.get('provider_status') == 'absent'
    if (qmeta['audio_sha256'] != meta['audio_sha256']
            or qmeta['source_start_ms'] != origin or qmeta['source_end_ms'] != meta['source_end_ms']
            or smeta['source_audio_sha256'] != meta['audio_sha256'] or smeta['origin_ms'] != origin):
        raise ValueError('Independent raw ASR sources must use the same audio hash and origin')
    if scribe_absent and (project / 'raw/scribe/scribe_raw.json').exists():
        raise ValueError('Scribe declared absent but a raw result file exists; remove one contradiction')
    result['audio_sha256'] = meta['audio_sha256']
    for engine, path, key in [('fw', 'raw/fw/raw.json', 'segments'), ('qwen', 'raw/qwen/raw.json', 'chunks')]:
        raw = track(project / path)
        segments, records = [], []
        for i, row in enumerate(raw[key]):
            row = dict(row, id=f'{engine}-{i:05d}', start_ms=origin+round(row['start']*1000),
                       end_ms=origin+round(row['end']*1000), engine=engine)
            segments.append(row)
            if engine == 'fw':
                for j, word in enumerate(row.get('words', [])):
                    records.append({'id': f'{row["id"]}-w{j:04d}', 'text': word.get('text', word.get('word', '')),
                                    'start_ms': origin+round(word['start']*1000),
                                    'end_ms': origin+round(word['end']*1000), 'precision': 'model_word_estimate'})
                if 'compression_ratio' not in row:
                    result['missing_fields'].append(f'{row["id"]}:compression_ratio')
            else:
                records.append({**row, 'precision': 'coarse_input_chunk'})
        result['segments'][engine], result['records'][engine] = segments, records
    if scribe_absent:
        result['records']['scribe'] = []
        result['missing_fields'].append('scribe:absent:' + str(smeta.get('absence_reason', 'unspecified')))
    else:
        scribe = track(project / 'raw/scribe/scribe_raw.json')
        result['records']['scribe'] = [
        {'id': f'scribe-w{i:05d}', 'text': w['text'], 'start_ms': origin+round(w['start']*1000),
         'end_ms': origin+round(w['end']*1000), 'precision': 'model_word_estimate'}
            for i, w in enumerate(scribe['words']) if w.get('type', 'word') == 'word'
            and isinstance(w.get('start'), (int, float)) and isinstance(w.get('end'), (int, float))]
    vad_path = project / 'raw/fw/vad.json'
    result['vad'] = track(vad_path)['intervals'] if vad_path.exists() else None
    if result['vad'] is None:
        result['missing_fields'].append('vad:unavailable')
    return result


def detect(sources, policy):
    issues = []
    def add(code, start, end, engine, severity, evidence, description):
        start, end = max(sources['origin_ms'], start), min(sources['end_ms'], end)
        if end <= start:
            return
        key = f'{code}|{start}|{end}|{engine}'
        issues.append({'id': hashlib.sha256(key.encode()).hexdigest()[:16], 'code': code,
                       'start_ms': start, 'end_ms': end, 'engine': engine, 'severity': severity,
                       'evidence': evidence, 'description': description, 'is_confirmed_error': False})
    for engine in ('fw', 'qwen'):
        for row in sources['segments'][engine]:
            stats = repetition(row['text'])
            repeat = (stats['normalized_chars'] >= policy['repeat_min_chars']
                      and row['end_ms']-row['start_ms'] >= policy['repeat_min_duration_ms']
                      and ((stats['repeat_fraction'] >= policy['repeat_min_fraction']
                            and stats['repeat_count'] >= policy['repeat_min_count'])
                           or stats['computed_utf8_zlib_ratio'] >= policy['computed_compression_ratio']))
            if repeat or row.get('finish_reason') == 'repetition':
                add('asr_repetition', row['start_ms'], row['end_ms'], engine, 'high',
                    {'record_id': row['id'], 'text': row['text'], **stats,
                     'finish_reason': row.get('finish_reason'),
                     'native_compression_ratio': row.get('compression_ratio')},
                    '重复退化警报；计算的压缩比不是FW未保存的原生字段，重复应答也可能是真实发言。')
            if engine == 'fw' and row.get('avg_logprob', 0) < policy['low_fw_avg_logprob']:
                add('low_asr_confidence', row['start_ms'], row['end_ms'], engine, 'monitor',
                    {'record_id': row['id'], 'avg_logprob': row['avg_logprob'], 'text': row['text']},
                    '低模型分数，仅监测，不独立触发重跑。')
            if engine == 'fw' and re.search(r'ご視聴ありがとうございました|チャンネル登録', norm(row['text'])):
                other = text_at(sources['records']['scribe'], row['start_ms'], row['end_ms'])
                if len(norm(other)) >= policy['disagreement_min_chars'] and similarity(row['text'], other) < .4:
                    add('boilerplate_disagreement', row['start_ms'], row['end_ms'], engine, 'high',
                        {'record_id': row['id'], 'text': row['text'], 'scribe': other},
                        '模板句与另一识别候选冲突；可能幻觉，也可能真实台词，不自动删除。')
    for start in range(sources['origin_ms'], sources['end_ms'], policy['cell_ms']):
        end = min(start+policy['cell_ms'], sources['end_ms'])
        a, b = (text_at(sources['records'][m], start, end) for m in ('fw', 'scribe'))
        na, nb = norm(a), norm(b)
        if min(len(na), len(nb)) < policy['disagreement_min_chars']:
            continue
        sim = similarity(a, b)
        common = max((x.size for x in difflib.SequenceMatcher(None, na, nb, autojunk=False).get_matching_blocks()), default=0)
        if common >= policy['critical_min_common_chars'] and sim >= .45 and negative_form_count(a) != negative_form_count(b):
            add('negation_candidate_conflict', start, end, 'fw_scribe', 'critical',
                {'fw': a, 'scribe': b, 'similarity': sim, 'common_chars': common},
                '相近细时间候选中否定形式不同；仍可能是边界/对齐差，不是语义裁决。')
        elif (common >= policy['critical_min_common_chars'] and sim >= .45
              and bool(re.search(r'(?:され|られ|させ)(?:た|て|る|ない)', na)) != bool(re.search(r'(?:され|られ|させ)(?:た|て|る|ない)', nb))):
            add('voice_candidate_conflict', start, end, 'fw_scribe', 'critical',
                {'fw':a,'scribe':b,'similarity':sim,'common_chars':common},
                '受身/使役/可能形候选不同；形态多义，必须先作语义审计。')
        elif sim < policy['disagreement_similarity_below']:
            add('cross_model_divergence', start, end, 'fw_scribe', 'medium',
                {'fw': a, 'scribe': b, 'similarity': sim},
                'FW/Scribe差异显著；先检查对齐和语义，不将Qwen整块邻句当精确冲突。')
    if sources['vad'] is not None:
        fine = []
        for engine in ('fw', 'scribe'):
            for w in sources['records'][engine]:
                if norm(w['text']):
                    fine.append([w['start_ms']-policy['coverage_word_padding_ms'],
                                 max(w['end_ms'], w['start_ms']+20)+policy['coverage_word_padding_ms']])
        for a, b in coverage_gaps([(v['start_ms'], v['end_ms']) for v in sources['vad']], fine, policy['coverage_min_gap_ms']):
            add('vad_without_fine_text', a, b, 'audio_activity', 'high',
                {'source': 'stored_silero_vad', 'duration_ms': b-a},
                '存储VAD区间内两路细时间文本均缺失；可能背景歌唱/误报，不能证明漏句。')
    return sorted(issues, key=lambda x: (x['start_ms'], x['end_ms'], x['code']))


def timeline_audit(events, policy):
    """Separate display findings from content risk; never apply edits."""
    findings = []
    previous = None
    for event in sorted(events, key=lambda e: (e['start_ms'], e['end_ms'])):
        if event.get('review_only') or event.get('exclude_from_srt'):
            continue
        start, end = event['start_ms'], event['end_ms']
        reasons = []
        if end <= start:
            reasons.append('invalid_duration')
        if previous and start < previous['end_ms']:
            reasons.append('overlap')
        if 0 < end-start < policy['min_reading_duration_ms']:
            reasons.append('short_display')
        if len(norm(event.get('zh', ''))) / max(.001, (end-start)/1000) > policy['max_zh_chars_per_second']:
            reasons.append('high_zh_reading_density')
        if reasons:
            findings.append({'event_id': event['id'], 'start_ms': start, 'end_ms': end,
                             'reasons': reasons, 'auto_edit': False, 'causes_asr_retry': False})
        previous = event
    return findings
