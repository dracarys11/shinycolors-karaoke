"""Map existing continuation evidence to the Run 02 data schema."""
import json
from pathlib import Path
import subprocess

ORIGINS = {'batch09': 3610872, 'blind01': 3920872, 'm1': 4230872, 'real05': 4530872}


def build(source, output):
    records = json.loads((source / 'subtitle_mapping.json').read_text())
    axes = {axis['id']: axis for axis in json.loads((source / 'axis_evidence.json').read_text())}
    windows = {}
    parents = {}
    rows = []
    for record in records:
        row_id = record['id']
        start, end = record['start_ms'], record['end_ms']
        origin = max(value for value in ORIGINS.values() if value <= start)
        slot = (start - origin) // 20000
        bounds = (origin + slot * 20000, min(origin + 300000, origin + (slot + 1) * 20000))
        window = windows.setdefault(bounds, {'start_ms': bounds[0], 'end_ms': bounds[1], 'parents': []})
        window['parents'].append(row_id)
        intervals = sorted((axes[key] for key in record['axis_evidence']), key=lambda axis: axis['start_ms'])
        parents[row_id] = dict(id=row_id, ja=record['ja'], zh=record['zh'], intervals=[
            {**axis, 'source_start_ms': axis['start_ms'], 'source_end_ms': axis['end_ms']}
            for axis in intervals
        ])
        native = record.get('native', {})
        checked = {
            'identity': False,
            'text': record.get('native_human_accepted') is True and all(record[k] == native.get(k) for k in ('ja', 'zh')),
            'timing': record.get('native_audio_verified') is True and all(record[k] == native.get(k) for k in ('start_ms', 'end_ms')),
        }
        pending = [label for field, label in [('identity', '人物待核'), ('text', '文本待核'), ('timing', '时间待核')] if not checked[field]]
        rows.append(dict(id=row_id, parent=row_id, start_ms=start, end_ms=end, ja=record['ja'],
                         zh=record['zh'], speaker=record['person_candidate'] or '',
                         source='continuation_acoustic_candidate', status='Draft',
                         pending=pending + record['pending'], history=[], review=checked,
                         identity_acceptance_current=False, note='', evidence=record))
    data = dict(schema='speaker-workbench-v2', audio_origin_ms=min(ORIGINS.values()),
                audio_end_ms=max(ORIGINS.values()) + 300000, parents=parents, rows=rows,
                windows=[windows[key] for key in sorted(windows)], synthetic=False)
    (output / 'workbench_data.json').write_text(json.dumps(data, ensure_ascii=False))
    (output / 'legacy_output_ids.json').write_text('{}')
    filters, inputs, parts = [], [], []
    for index, (name, origin) in enumerate(ORIGINS.items()):
        if index and origin > previous_end:
            gap = (origin - previous_end) / 1000
            filters.append(f'anullsrc=r=16000:cl=mono:d={gap}[gap{index}]')
            parts.append(f'[gap{index}]')
        inputs.extend(['-i', str(source / name / 'vocals.wav')])
        filters.append(f'[{index}:a]aresample=16000,aformat=channel_layouts=mono,apad,atrim=duration=300[s{index}]')
        parts.append(f'[s{index}]')
        previous_end = origin + 300000
    filters.append(''.join(parts) + f'concat=n={len(parts)}:v=0:a=1[out]')
    subprocess.run(['ffmpeg', '-v', 'error', *inputs, '-filter_complex', ';'.join(filters),
                    '-map', '[out]', str(output / 'review_audio.wav')], check=True)
    header = (source / '三人声学候选_待核.ass').read_text(encoding='utf-8-sig')
    (output / 'ass_header.json').write_text(json.dumps(header.split('[Events]', 1)[0], ensure_ascii=False))
