"""Independent round-trip check: saved Workbench progress -> exported draft SRT/ASS.

Run from the repository root. The checker does not import the JavaScript exporter.
It re-derives export eligibility from the saved progress, parses the subtitle files
strictly and compares every cue exactly. The only SRT text normalization allowed is
the draft contract's: trim, CRLF to LF and collapsing blank lines inside a field.

SRT carries no row ID. Cues are paired with rows by exact millisecond interval and
exact cue body (multiset, with counts). Rows that share both interval and body are
interchangeable and reported as such; nothing else is paired by order or by set.

    python3 tests/export_roundtrip_check.py --progress P.json --bounds 0,300000 \
        --srt out.srt [--ass out.ass] [--core core.js] [--out report.json]
    python3 tests/export_roundtrip_check.py --compare-progress before.json after.json
    python3 tests/export_roundtrip_check.py --self-test
"""
import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

PLACEHOLDERS = {'［待翻译］', '[待翻译]'}
DEFAULT_NAMES = {'A': '峯田茉優', 'B': '田嶌紗蘭', 'C': '三川華月'}
ASS_STYLES = {'A': '巡', 'B': '纱兰兰', 'C': '羽那'}
# ECMAScript String.prototype.trim: WhiteSpace + LineTerminator.
JS_SPACE = '\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008' \
           '\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
SRT_TIME = re.compile(r'^(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> (\d{2}):(\d{2}):(\d{2}),(\d{3})$')
# Fields whose drift after save/restore would change what a reviewer approved.
DRIFT_FIELDS = ('ja', 'zh', 'speaker', 'start_ms', 'end_ms', 'deleted', 'review_only',
                'promote_review_only', 'split_from', 'merge_parents', 'review',
                'identity_acceptance_current', 'status', 'parent')


def js_trim(value):
    return value.strip(JS_SPACE)


def has_text(value):
    return isinstance(value, str) and js_trim(value) != ''


def has_translation(row):
    return has_text(row.get('zh')) and js_trim(row['zh']) not in PLACEHOLDERS


def normalize(value):
    value = js_trim(value).replace('\r\n', '\n').replace('\r', '\n')
    return re.sub(r'\n[ \t]*\n+', '\n', value)


def is_dialogue(row):
    if not isinstance(row, dict):
        return False
    if row.get('review_only'):
        return row.get('promote_review_only') is True
    source = row.get('source_original')
    return not source or is_dialogue(source)


def valid_row_id(row):
    return isinstance(row, dict) and has_text(row.get('id'))


def valid_merge_sources(row):
    if not isinstance(row, dict):
        return False
    ms = row.get('merge_sources')
    return ms is None or (isinstance(ms, list) and all(valid_row_id(s) for s in ms))


def speaker_names(core):
    if not core:
        return dict(DEFAULT_NAMES)
    match = re.search(r'SPEAKER_NAMES=Object\.freeze\((\{[^}]*\})\)', Path(core).read_text())
    if not match:
        raise ValueError('SPEAKER_NAMES not found in ' + str(core))
    return dict(re.findall(r"(\w+):'([^']*)'", match.group(1)))


def classify(progress, bounds):
    """Contract categories for every saved row. Mirrors no JS code; see EXPORT_CONTRACT_MATRIX."""
    if not isinstance(progress, dict):
        return {'structural': ['rows missing or invalid id'], 'rows': {}}
    rows = progress.get('rows')
    origin, end = bounds
    structural = []
    if not isinstance(rows, list) or any(not valid_row_id(r) for r in rows):
        return {'structural': ['rows missing or invalid id'], 'rows': {}}
    ids = Counter(r['id'] for r in rows)
    structural += ['duplicate id ' + i for i, n in ids.items() if n > 1]
    if any(not valid_merge_sources(r) for r in rows):
        structural.append('invalid merge_sources')
    consumed = {s['id'] for r in rows if not r.get('deleted') and valid_merge_sources(r)
                for s in r.get('merge_sources') or []}
    result = {}
    for r in rows:
        if r.get('deleted'):
            category = 'NOT_ELIGIBLE_DELETED'
        elif r['id'] in consumed:
            category = 'NOT_ELIGIBLE_MERGE_SOURCE'
        elif not is_dialogue(r):
            category = 'NOT_ELIGIBLE_DIAGNOSTIC'
        elif not (isinstance(r.get('start_ms'), int) and isinstance(r.get('end_ms'), int)
                  and not isinstance(r['start_ms'], bool) and not isinstance(r['end_ms'], bool)
                  and r['start_ms'] >= origin
                  and r['end_ms'] <= end and r['end_ms'] > r['start_ms']):
            category = 'BLOCKING_INVALID_TIME'
        elif not valid_merge_sources(r) or any(not is_dialogue(s) for s in r.get('merge_sources') or []):
            category = 'BLOCKING_DIAGNOSTIC_MERGE'
        elif not has_translation(r):
            category = 'NOT_ELIGIBLE_PENDING_TRANSLATION'
        elif not has_text(r.get('ja')):
            category = 'BLOCKING_EMPTY_JA'
        else:
            category = 'ELIGIBLE'
        result.setdefault(r['id'], category)
    return {'structural': structural, 'rows': result}


def srt_body(row, names):
    prefix = '【' + names.get(row['speaker'], '待归属') + '】' if row.get('speaker') else ''
    return normalize(row['ja']) + '\n' + prefix + normalize(row['zh'])


def parse_srt(text):
    problems = []
    if text.startswith('\ufeff'):
        problems.append('BOM present')
        text = text[1:]
    if '\r' in text:
        problems.append('CR characters present')
        text = text.replace('\r\n', '\n')
    if not text.endswith('\n'):
        problems.append('missing final newline')
    blocks = text.rstrip('\n').split('\n\n') if text.strip() else []
    cues = []
    for n, block in enumerate(blocks, 1):
        lines = block.split('\n')
        if len(lines) < 3 or not lines[0].isdigit():
            problems.append(f'malformed block {n}')
            continue
        match = SRT_TIME.match(lines[1])
        if not match:
            problems.append(f'bad time line in cue {lines[0]}')
            continue
        g = [int(x) for x in match.groups()]
        start = ((g[0] * 60 + g[1]) * 60 + g[2]) * 1000 + g[3]
        stop = ((g[4] * 60 + g[5]) * 60 + g[6]) * 1000 + g[7]
        cues.append({'index': int(lines[0]), 'start_ms': start, 'end_ms': stop,
                     'body': '\n'.join(lines[2:]), 'lines': lines[2:]})
    return cues, problems


def pair(expected, actual, others, names):
    """Pair by (interval, body); then explain each leftover without guessing."""
    report = defaultdict(list)
    exp_groups, act_groups = defaultdict(list), defaultdict(list)
    for row in expected:
        exp_groups[(row['start_ms'], row['end_ms'])].append(row)
    for cue in actual:
        act_groups[(cue['start_ms'], cue['end_ms'])].append(cue)
    left_exp, left_act = [], []
    mapping = []
    for key in sorted(set(exp_groups) | set(act_groups)):
        rows, cues = exp_groups.get(key, []), list(act_groups.get(key, []))
        by_body = defaultdict(list)
        for row in rows:
            by_body[srt_body(row, names)].append(row)
        for body, same in by_body.items():
            hits = [c for c in cues if c['body'] == body][:len(same)]
            for c in hits:
                cues.remove(c)
            ids = [r['id'] for r in same]
            for c in hits:
                mapping.append({'cue': c['index'], 'row_ids': ids, 'unique': len(ids) == 1})
            if len(same) > 1:
                report['identical_rows_interchangeable'].append(ids)
            left_exp += same[len(hits):]
        left_act += cues
    # Same body at another interval: a timestamp defect, pairable only if unique.
    for row in list(left_exp):
        body = srt_body(row, names)
        cands = [c for c in left_act if c['body'] == body]
        rivals = [r for r in left_exp if srt_body(r, names) == body]
        if len(cands) == 1 and len(rivals) == 1:
            c = cands[0]
            report['timestamp_mismatch'].append({'row': row['id'], 'cue': c['index'],
                'expected': [row['start_ms'], row['end_ms']], 'actual': [c['start_ms'], c['end_ms']]})
            left_exp.remove(row)
            left_act.remove(c)
    # Same interval, different body: a content defect, pairable only if 1:1 in that interval.
    for row in list(left_exp):
        key = (row['start_ms'], row['end_ms'])
        rows_here = [r for r in left_exp if (r['start_ms'], r['end_ms']) == key]
        cues_here = [c for c in left_act if (c['start_ms'], c['end_ms']) == key]
        if len(rows_here) == 1 and len(cues_here) == 1:
            c = cues_here[0]
            ja_lines = normalize(row['ja']).split('\n')
            expected_zh = srt_body(row, names).split('\n')[len(ja_lines):]
            report['content_mismatch'].append({'row': row['id'], 'cue': c['index'],
                'ja_mismatch': c['lines'][:len(ja_lines)] != ja_lines,
                'zh_mismatch': c['lines'][len(ja_lines):] != expected_zh})
            left_exp.remove(row)
            left_act.remove(c)
        elif len(rows_here) > 1 and cues_here:
            report['ambiguous_unmatched_interval'].append({'interval': list(key),
                'rows': [r['id'] for r in rows_here], 'cues': [c['index'] for c in cues_here]})
    report['missing'] = [r['id'] for r in left_exp]
    for c in left_act:
        key = (c['start_ms'], c['end_ms'])
        # A leak is an exact rendering of a row the contract excludes, at that row's interval.
        source = [o for o in others
                  if not isinstance(o['row'].get('start_ms'), bool)
                  and not isinstance(o['row'].get('end_ms'), bool)
                  and (o['row'].get('start_ms'), o['row'].get('end_ms')) == key
                  and isinstance(o['row'].get('ja'), str) and isinstance(o['row'].get('zh'), str)
                  and c['body'] == srt_body(o['row'], names)]
        kind = source[0]['category'] if source else 'ORPHAN'
        report['extra'].append({'cue': c['index'], 'kind': kind,
                                'rows': [o['row']['id'] for o in source]})
    report['mapping'] = mapping
    return report


def js_round(value):
    return math.floor(value + 0.5)  # JS Math.round, not banker's rounding


def ass_time(ms):
    cs = js_round(ms / 10)
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f'{h}:{m:02}:{s:02}.{c:02}'


def check_ass(text, rows, names):
    lines = [line for line in text.split('\n') if line.startswith('Dialogue: ')]
    expected = Counter()
    for r in rows:
        stop = max(r['end_ms'], js_round(r['start_ms'] / 10) * 10 + 10)
        body = r['zh'].replace('{', '｛').replace('}', '｝').replace('\r\n', '\n').replace('\n', '\\N')
        expected[f"Dialogue: 0,{ass_time(r['start_ms'])},{ass_time(stop)},"
                 f"{ASS_STYLES.get(r.get('speaker'), '待归属')},{names.get(r.get('speaker'), '待归属')},"
                 f"0,0,0,,{body}"] += 1
    actual = Counter(line.rstrip('\r') for line in lines)
    return {'expected_events': sum(expected.values()), 'actual_events': len(lines),
            'missing': sum((expected - actual).values()), 'extra': sum((actual - expected).values())}


def check(progress, bounds, srt_text=None, ass_text=None, names=None):
    names = names or dict(DEFAULT_NAMES)
    classes = classify(progress, bounds)
    raw_rows = progress.get('rows') if isinstance(progress, dict) else None
    row_list = raw_rows if isinstance(raw_rows, list) else []
    rows = {r['id']: r for r in row_list if valid_row_id(r)}
    counts = Counter(classes['rows'].values())
    blocking = classes['structural'] + [i for i, c in classes['rows'].items() if c.startswith('BLOCKING')]
    eligible = [rows[i] for i, c in classes['rows'].items() if c == 'ELIGIBLE']
    others = [{'row': rows[i], 'category': c} for i, c in classes['rows'].items() if c != 'ELIGIBLE']
    out = {'records': len(rows), 'categories': dict(sorted(counts.items())),
           'eligible_rows': len(eligible), 'expected_blocked': bool(blocking),
           'blocking_reasons': blocking[:50],
           'pending_translation_rows': counts['NOT_ELIGIBLE_PENDING_TRANSLATION']}
    defects = []
    if srt_text is None:
        out['srt_exported'] = False
        if not blocking:
            defects.append('export missing although nothing blocks it')
    else:
        out['srt_exported'] = True
        if blocking:
            defects.append('export produced although contract requires blocking')
        cues, problems = parse_srt(srt_text)
        r = pair(eligible, cues, others, names)
        indexes = [c['index'] for c in cues]
        order = [(c['start_ms'], c['end_ms']) for c in cues]
        extra_kinds = Counter(e['kind'] for e in r['extra'])
        mismatches = r['content_mismatch']
        out.update({
            'exported_cues': len(cues), 'format_problems': problems,
            'index_sequential': indexes == list(range(1, len(cues) + 1)),
            'time_ordered': order == sorted(order),
            'invalid_cue_time': sum(1 for c in cues if c['end_ms'] <= c['start_ms']),
            'exact_matches': len(r['mapping']),
            'uniquely_identified_cues': sum(1 for m in r['mapping'] if m['unique']),
            'identical_row_groups': r['identical_rows_interchangeable'],
            'missing_eligible_rows': r['missing'],
            'ja_mismatch': sum(1 for m in mismatches if m['ja_mismatch']),
            'zh_mismatch': sum(1 for m in mismatches if m['zh_mismatch']),
            'content_mismatch': mismatches,
            'timestamp_mismatch': r['timestamp_mismatch'],
            'ambiguous_unmatched_interval': r['ambiguous_unmatched_interval'],
            'deleted_leak': extra_kinds['NOT_ELIGIBLE_DELETED'] + extra_kinds['NOT_ELIGIBLE_MERGE_SOURCE'],
            'diagnostic_leak': extra_kinds['NOT_ELIGIBLE_DIAGNOSTIC'],
            'pending_translation_leak': extra_kinds['NOT_ELIGIBLE_PENDING_TRANSLATION'],
            'blocked_row_leak': sum(n for k, n in extra_kinds.items() if k.startswith('BLOCKING')),
            'orphan_cues': extra_kinds['ORPHAN'],
            'empty_ja_cues': sum(1 for c in cues if not js_trim(c['lines'][0])),
            'mapping': r['mapping'],
        })
        for name in ('format_problems', 'missing_eligible_rows', 'content_mismatch',
                     'timestamp_mismatch', 'ambiguous_unmatched_interval'):
            if out[name]:
                defects.append(name)
        for name in ('deleted_leak', 'diagnostic_leak', 'pending_translation_leak',
                     'blocked_row_leak', 'orphan_cues', 'invalid_cue_time', 'empty_ja_cues'):
            if out[name]:
                defects.append(name)
        if not out['index_sequential'] or not out['time_ordered']:
            defects.append('cue numbering or order')
        if len(cues) != len(eligible) and 'missing_eligible_rows' not in defects:
            defects.append('cue count differs from eligible rows')
    if ass_text is not None:
        ass_rows = [rows[i] for i, c in classes['rows'].items()
                    if c in ('ELIGIBLE', 'BLOCKING_EMPTY_JA')]
        out['ass'] = check_ass(ass_text, ass_rows, names)
        if out['ass']['missing'] or out['ass']['extra']:
            defects.append('ass_mismatch')
    out['defects'] = defects
    out['status'] = 'PASS' if not defects else 'FAIL'
    return out


def deep_differences(before, after, path=()):
    """Every differing JSON path, with types compared strictly (True is not 1)."""
    if type(before) is not type(after):
        return [path]
    if isinstance(before, dict):
        return [d for key in sorted(set(before) | set(after), key=str)
                for d in (deep_differences(before[key], after[key], path + (key,))
                          if key in before and key in after else [path + (key,)])]
    if isinstance(before, list):
        if len(before) != len(after):
            return [path + ('length',)]
        return [d for i, (x, y) in enumerate(zip(before, after)) for d in deep_differences(x, y, path + (i,))]
    return [] if before == after else [path]


def allowed_change(path, before, after):
    """The only accepted differences between a saved progress file and its restored copy."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    if path == ('revision',):
        b_rev, a_rev = before.get('revision'), after.get('revision')
        return (isinstance(b_rev, int) and not isinstance(b_rev, bool)
                and isinstance(a_rev, int) and not isinstance(a_rev, bool)
                and a_rev >= b_rev)
    if path in (('updated_at',), ('unsaved',)):
        return True
    # Core compactOldOperations() drops the row-ID snapshot of finished operations on every load;
    # it is consumed only for the active operation (to derive created_ids).
    if len(path) == 3 and path[0] == 'operations' and isinstance(path[1], int) and path[2] == 'prior_ids':
        b_ops, a_ops = before.get('operations'), after.get('operations')
        if (isinstance(b_ops, list) and isinstance(a_ops, list)
                and path[1] < len(b_ops) and path[1] < len(a_ops)):
            op, after_op = b_ops[path[1]], a_ops[path[1]]
            if isinstance(op, dict) and isinstance(after_op, dict):
                return 'prior_ids' not in after_op and op.get('id') != before.get('active_operation')
    return False


def _progress_row_map(progress):
    if not isinstance(progress, dict) or not isinstance(progress.get('rows'), list):
        return {}, 0, ['rows missing or invalid id']
    rows = progress['rows']
    structural = []
    if any(not valid_row_id(r) for r in rows):
        structural.append('rows missing or invalid id')
    valid = [r for r in rows if valid_row_id(r)]
    ids = Counter(r['id'] for r in valid)
    structural += ['duplicate id ' + i for i, n in ids.items() if n > 1]
    if any(isinstance(r, dict) and not valid_merge_sources(r) for r in rows):
        structural.append('invalid merge_sources')
    mapping = {}
    for r in valid:
        mapping.setdefault(r['id'], r)
    return mapping, len(rows), structural


def compare_progress(before, after):
    old, rows_before, struct_before = _progress_row_map(before)
    new, rows_after, struct_after = _progress_row_map(after)
    drift = []
    sources = lambda r: ([s['id'] for s in r.get('merge_sources') or []]
                         if valid_merge_sources(r) else ['<invalid_merge_sources>'])
    for i in sorted(set(old) | set(new)):
        if i not in old or i not in new:
            drift.append({'id': i, 'field': 'presence'})
            continue
        for field in DRIFT_FIELDS:
            if old[i].get(field) != new[i].get(field):
                drift.append({'id': i, 'field': field})
        if sources(old[i]) != sources(new[i]):
            drift.append({'id': i, 'field': 'merge_sources'})
    b_dict = before if isinstance(before, dict) else {}
    a_dict = after if isinstance(after, dict) else {}
    meta = [k for k in ('binding', 'synthetic', 'schema') if b_dict.get(k) != a_dict.get(k)]
    # Full fidelity: the whole JSON (history, pending, operations, exclusions,
    # text_replacements, legacy_sources, metrics ...) must match except the allowed paths.
    changes = deep_differences(before, after)
    allowed = Counter('.'.join(str(p) if not isinstance(p, int) else '*' for p in path)
                      for path in changes if allowed_change(path, before, after))
    unexpected = [list(path) for path in changes if not allowed_change(path, before, after)]
    deep = {'paths_compared': 'entire document', 'unexpected_differences': len(unexpected),
            'unexpected': unexpected[:50], 'allowed_differences': dict(allowed),
            'revision': [b_dict.get('revision'), a_dict.get('revision')]}
    passed = not struct_before and not struct_after and not drift and not meta and not unexpected
    out = {'rows_before': rows_before, 'rows_after': rows_after, 'field_drift': len(drift),
           'drift': drift[:50], 'metadata_drift': meta, 'deep': deep,
           'status': 'PASS' if passed else 'FAIL'}
    if struct_before or struct_after:
        out['structural_problems'] = {'before': struct_before, 'after': struct_after}
    return out


def self_test():
    """Seeded defects that a correct exporter must not produce; each must be caught."""
    names = dict(DEFAULT_NAMES)
    base = {'schema': 'speaker-progress-v2', 'rows': [
        {'id': 'a', 'start_ms': 1000, 'end_ms': 2000, 'ja': 'はい', 'zh': '是的', 'speaker': 'A'},
        {'id': 'b', 'start_ms': 1500, 'end_ms': 2500, 'ja': 'うん', 'zh': '嗯', 'speaker': 'B'},
        {'id': 'c', 'start_ms': 3000, 'end_ms': 4000, 'ja': 'そう', 'zh': '对', 'speaker': ''},
        {'id': 'd', 'start_ms': 5000, 'end_ms': 6000, 'ja': '残り', 'zh': '［待翻译］'},
        {'id': 'e', 'start_ms': 7000, 'end_ms': 8000, 'ja': '消した', 'zh': '删了', 'deleted': True},
        {'id': 'g', 'start_ms': 9000, 'end_ms': 9500, 'ja': '診断', 'zh': '诊断', 'review_only': True},
        {'id': 'x', 'start_ms': 3000, 'end_ms': 4000, 'ja': 'そう', 'zh': '对', 'speaker': ''},
    ]}
    rows = {r['id']: r for r in base['rows']}
    cue = lambda n, r, body=None: (f"{n}\n{stamp(r['start_ms'])} --> {stamp(r['end_ms'])}\n"
                                   + (body if body is not None else srt_body(r, names)))
    good = '\n\n'.join(cue(i, rows[k]) for i, k in enumerate('abcx', 1)) + '\n'
    cases = {
        'clean': (good, []),
        'zh substring passes old check': (good.replace('是的', '是的吧'), ['content_mismatch']),
        'ja dropped': (good.replace('はい\n', ''), ['content_mismatch']),
        'empty ja line': (good.replace('はい', ' '), ['content_mismatch']),
        'cue lost, renumbered': ('\n\n'.join(cue(i, rows[k]) for i, k in enumerate('abc', 1)) + '\n',
                                 ['missing_eligible_rows']),
        'deleted leak': (good + '\n' + cue(5, rows['e']) + '\n', ['deleted_leak']),
        'diagnostic leak': (good + '\n' + cue(5, rows['g']) + '\n', ['diagnostic_leak']),
        'pending leak': (good + '\n' + cue(5, rows['d']) + '\n', ['pending_translation_leak']),
        'ms shift': (good.replace('00:00:01,000 --> 00:00:02,000', '00:00:01,001 --> 00:00:02,000'),
                     ['timestamp_mismatch']),
        'orphan': (good + '\n5\n00:00:10,000 --> 00:00:11,000\n他\n他\n', ['orphan_cues']),
    }
    failures = []
    for name, (text, expected) in cases.items():
        got = check(base, (0, 20000), text, names=names)
        if any(e not in got['defects'] for e in expected) or (not expected and got['defects']):
            failures.append((name, got['defects']))
    blocked = {'rows': base['rows'] + [{'id': 'z', 'start_ms': 9600, 'end_ms': 9900, 'ja': '', 'zh': '有中文'}]}
    if not check(blocked, (0, 20000), None)['expected_blocked']:
        failures.append(('empty ja must block', None))
    if 'export produced although contract requires blocking' not in check(blocked, (0, 20000), good)['defects']:
        failures.append(('empty ja export must fail', None))
    dup = {'rows': base['rows'] + [dict(rows['a'])]}
    if not check(dup, (0, 20000), None)['expected_blocked']:
        failures.append(('duplicate id must block', None))
    if compare_progress(base, base)['field_drift'] or not compare_progress(
            base, {'rows': [dict(r, zh='改') if r['id'] == 'a' else r for r in base['rows']]})['field_drift']:
        failures.append(('progress drift', None))
    # Audit lineage with unchanged subtitle text and time must still fail (independent review case).
    human = {'schema': 'speaker-progress-v2', 'binding': 'b', 'revision': 7, 'updated_at': 't1', 'unsaved': False,
             'active_operation': None, 'text_replacements': {'a': {'action': 'explicit_text_review_submission'}},
             'exclusions': {'g': {'reason': 'noise'}}, 'legacy_sources': [{'id': 'L1'}],
             'operations': [{'id': 'op1', 'kind': 'delete', 'prior_ids': ['a', 'e'], 'before_row': {'id': 'e'}}],
             'rows': [dict(r, history=[{'action': 'edit_text'}], pending=['文本待核']) for r in base['rows']]}
    def stripped(mutate):
        copy = json.loads(json.dumps(human))
        mutate(copy)
        return compare_progress(human, copy)['status']
    lineage = {
        'history cleared': lambda p: [r.update(history=[]) for r in p['rows']],
        'pending cleared': lambda p: [r.update(pending=[]) for r in p['rows']],
        'operations dropped': lambda p: p.update(operations=[]),
        'operation before_row lost': lambda p: p['operations'][0].pop('before_row'),
        'exclusions dropped': lambda p: p.pop('exclusions'),
        'text_replacements emptied': lambda p: p.update(text_replacements={}),
        'legacy_sources dropped': lambda p: p.update(legacy_sources=[]),
        'revision went back': lambda p: p.update(revision=6),
    }
    for name, mutate in lineage.items():
        if stripped(mutate) != 'FAIL':
            failures.append(('lineage loss not detected: ' + name, None))
    allowed = lambda p: (p.update(revision=8, updated_at='t2', unsaved=True), p['operations'][0].pop('prior_ids'))
    if stripped(allowed) != 'PASS':
        failures.append(('allowed restore changes rejected', None))
    bool_end = {'rows': [{'id': 'b-end', 'start_ms': 0, 'end_ms': True, 'ja': 'あ', 'zh': '啊'}]}
    if check(bool_end, (0, 20000), '1\n00:00:00,000 --> 00:00:00,001\nあ\n啊\n')['status'] != 'FAIL':
        failures.append(('bool end_ms must fail roundtrip check', None))
    if check({'rows': [{'start_ms': 1000, 'end_ms': 2000, 'ja': 'あ', 'zh': '啊'}]}, (0, 20000), good)['status'] != 'FAIL':
        failures.append(('missing id must fail roundtrip check without crash', None))
    if compare_progress(base, {'rows': [{'start_ms': 1000, 'end_ms': 2000, 'ja': 'あ', 'zh': '啊'}]})['status'] != 'FAIL':
        failures.append(('compare_progress missing id must fail without crash', None))
    if compare_progress(base, {'rows': None})['status'] != 'FAIL':
        failures.append(('compare_progress null rows must fail without crash', None))
    for bad_inner in ([], {}, None, True, '', '   '):
        bad_ms = {'rows': [{'id': 'm-bad', 'start_ms': 1000, 'end_ms': 2000, 'ja': 'あ', 'zh': '啊',
                            'merge_sources': [{'id': bad_inner}]}]}
        if 'invalid merge_sources' not in classify(bad_ms, (0, 20000))['structural']:
            failures.append((f'classify must reject merge_sources id={bad_inner!r}', None))
        if check(bad_ms, (0, 20000), '1\n00:00:01,000 --> 00:00:02,000\nあ\n啊\n')['status'] != 'FAIL':
            failures.append((f'check must reject merge_sources id={bad_inner!r}', None))
        if compare_progress(bad_ms, bad_ms)['status'] != 'FAIL':
            failures.append((f'compare_progress self must reject merge_sources id={bad_inner!r}', None))
    empty_ms = {'rows': [{'id': 'm-empty', 'start_ms': 1000, 'end_ms': 2000, 'ja': 'あ', 'zh': '啊', 'merge_sources': []}]}
    if check(empty_ms, (0, 20000), '1\n00:00:01,000 --> 00:00:02,000\nあ\n啊\n')['status'] != 'PASS':
        failures.append(('empty merge_sources list must pass', None))
    print(json.dumps({'self_test_cases': len(cases) + 16 + len(lineage), 'failures': failures}, ensure_ascii=False))
    return 1 if failures else 0


def stamp(ms):
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f'{h:02}:{m:02}:{s:02},{milli:03}'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--progress', type=Path)
    parser.add_argument('--bounds', help='audio_origin_ms,audio_end_ms')
    parser.add_argument('--workbench-data', type=Path, help='read bounds from workbench_data.json')
    parser.add_argument('--srt', type=Path)
    parser.add_argument('--ass', type=Path)
    parser.add_argument('--core', type=Path, help='built core.js; SPEAKER_NAMES are read from it')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--compare-progress', nargs=2, type=Path)
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if args.compare_progress:
        result = compare_progress(*(json.loads(p.read_text()) for p in args.compare_progress))
    else:
        if args.workbench_data:
            data = json.loads(args.workbench_data.read_text())
            bounds = (data['audio_origin_ms'], data['audio_end_ms'])
        else:
            bounds = tuple(int(x) for x in args.bounds.split(','))
        result = check(json.loads(args.progress.read_text()), bounds,
                       args.srt.read_text() if args.srt else None,
                       args.ass.read_text() if args.ass else None, speaker_names(args.core))
    text = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.out:
        args.out.write_text(text)
    summary = {k: v for k, v in result.items() if k not in ('mapping', 'drift', 'content_mismatch')}
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if result['status'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
