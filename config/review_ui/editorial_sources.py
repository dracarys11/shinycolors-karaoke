"""Bind cached ASR to the shared editor. All times are original-media milliseconds."""
import hashlib
import json
from bisect import bisect_left
from pathlib import Path

from m2_v2_core import align_many, norm

QWEN = 'Qwen3-ASR-1.7B'
HYDROGEN = 'gemini-4-hydrogen-low'
FLASH = 'gemini-3.8-flash-low'
SCRIBE = 'scribe_v2'
TRANSCRIBE = 'gemini-3.5-transcribe'
ASR_ROLES = {QWEN: 'qwen', HYDROGEN: 'hydrogen', FLASH: 'flash', SCRIBE: 'scribe', TRANSCRIBE: 'transcribe'}
ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def text_of(value):
    return value.get('text', '') if isinstance(value, dict) else value or ''


def protected(row):
    return (row.get('protected_human') or row.get('human_accepted') or row.get('review_confirmed_at')
            or row.get('acceptance') == 'HumanAccepted' or row.get('status') in ('HumanConfirmed','HumanDecisionRecorded')
            or row.get('legacy_record')
            or (row.get('review') or {}).get('text') or row.get('history') or row.get('review_saved_at')
            or row.get('review_submissions') or row.get('source', '').startswith(('human', 'manual_')))


def audio_hashes(audio_sha, base):
    hashes = {audio_sha}
    if audio_sha == base.get('audio_sha256') and base.get('input_audio_sha256'):
        hashes.add(base['input_audio_sha256'])
    return hashes


def discover(directory, audio_sha, base):
    """Only use a raw run bound by its own metadata to the review WAV or its known input."""
    if not directory:
        return []
    root = Path(directory)
    specs = []
    hashes = audio_hashes(audio_sha, base)
    for raw, meta, key, origin, model in (
        ('qwen/raw.json', 'qwen/metadata.json', 'audio_sha256', 'source_start_ms', QWEN),
        ('scribe/scribe_raw.json', 'scribe/scribe_meta.json', 'source_audio_sha256', 'origin_ms', SCRIBE),
    ):
        path, metadata = root/'raw'/raw, root/'raw'/meta
        if not path.is_file() or not metadata.is_file():
            continue
        receipt = read(metadata)
        if receipt.get(key) not in hashes or not isinstance(receipt.get(origin), (int, float)):
            continue
        if model == SCRIBE and receipt.get('model_id') != SCRIBE:
            continue
        if model == QWEN and Path(str(receipt.get('model', ''))).name.lower() != QWEN.lower():
            continue
        specs.append(dict(model=model, path=path, origin_ms=receipt[origin]))
    return specs


def fast_ja_source(transcript, audio_sha, base):
    if not transcript:
        return []
    path = Path(transcript)
    receipt_file, jobs_file = path.parent/'summary_receipt.json', path.parent/'manifest.json'
    if not all(p.is_file() for p in (path, receipt_file, jobs_file)):
        return []
    receipt = read(receipt_file)
    model = receipt.get('model')
    if (model not in (HYDROGEN, FLASH) or not receipt.get('processing_complete')
            or receipt.get('source_audio_sha256') not in audio_hashes(audio_sha, base)):
        return []
    manifest = read(jobs_file)
    if manifest.get('model') != model or manifest.get('source_audio_sha256') != receipt['source_audio_sha256']:
        return []
    origin = round(receipt.get('source_start_offset_seconds', 0)*1000)
    return [dict(model=model, path=path, jobs=manifest['jobs'], origin_ms=origin)]


def cached_sources(manifest, directory, audio_sha, base, transcript):
    if manifest is None and directory and (Path(directory)/'editorial_sources.json').is_file():
        manifest = Path(directory)/'editorial_sources.json'
    specs = []
    if manifest:
        manifest = Path(manifest)
        data = read(manifest)
        if data.get('audio_sha256') != audio_sha:
            raise ValueError('逐句证据与审核音频的 SHA-256 不同')
        for item in data['sources']:
            path = manifest.parent/item['path']
            if item['model'] not in ASR_ROLES or sha(path) != item['sha256']:
                raise ValueError(f'证据模型或文件摘要不匹配 {path}')
            specs.append(dict(item, path=path))
    explicit = {item['model'] for item in specs}
    archived = discover(directory, audio_sha, base) + fast_ja_source(transcript, audio_sha, base)
    return specs + [item for item in archived if item['model'] not in explicit]


def source_range(item, origin):
    return [round(origin + item[key]*1000) for key in ('start', 'end')]


def project_utterances(cues, output, model, ref, start, end, utterances):
    """Slice verbatim spans using FW anchors. A line without an anchor stays window evidence."""
    anchors = [c for c in cues if c['start_ms'] < end and start < c['end_ms']]
    if not anchors:
        return
    records = [dict(id=str(i), text=t, start_ms=start, end_ms=end, precision='coarse_audio_chunk')
               for i, t in utterances if norm(t)]
    if not records:
        return
    linked, orphans = align_many(anchors, records)
    texts = {r['id']: r['text'] for r in records}
    owners = {}
    for c in anchors:
        for link in linked[c['id']]['links']:
            idx = link['record_id']
            owners.setdefault(idx, []).append(c['id'])
            raw = texts[idx]
            a, b = link['char_start'], link['char_end']
            # Normalization drops punctuation for matching. Preserve it in the original slice.
            if not norm(raw[:a]):
                a = 0
            while b < len(raw) and not norm(raw[b]):
                b += 1
            source = dict(model=model, text=raw[a:b], start_ms=start, end_ms=end,
                          precision='window', ref=ref, record=idx, chars=[a, b])
            role = ASR_ROLES[model]
            if not set(norm(source['text'])).intersection(norm(c['ja'])):
                role, source['precision'] = 'unplaced', 'unplaced'
            output[c['id']].setdefault(role, []).append(source)
    # Place orphan response lines next to the nearest linked utterance in transcript order.
    # The source window, not a precise cue assignment, is preserved for the editor.
    for r in orphans:
        idx = int(r['id'])
        neighbor = min(owners, key=lambda k: abs(int(k)-idx), default=None)
        cue = owners[neighbor][-1 if int(neighbor) < idx else 0] if neighbor else anchors[0]['id']
        output[cue].setdefault('unplaced', []).append(dict(model=model, text=r['text'],
            start_ms=start, end_ms=end, precision='unplaced', ref=ref, record=r['id']))


def add_scribe(cues, output, data, origin, ref):
    words = []
    for i, word in enumerate(data['words']):
        start, end = source_range(word, origin)
        if end < start:
            raise ValueError('Scribe 词时间倒置')
        words.append(dict(text=word['text'], start_ms=start, end_ms=end, record=i))
    attach_words(cues, output, words, SCRIBE, ref, context_ms=6000)


def attach_words(cues, output, words, model, ref, *, context_ms=0):
    words.sort(key=lambda w: (w['start_ms']+w['end_ms'], w['record']))
    centers = [(w['start_ms']+w['end_ms'])/2 for w in words]
    for cue in cues:
        lo, hi = cue['start_ms'], cue['end_ms']
        a, b = bisect_left(centers, lo), bisect_left(centers, hi)
        left, right = bisect_left(centers, lo-context_ms), bisect_left(centers, hi+context_ms)
        if left == right:
            continue
        local = words[a:b]
        evidence = dict(model=model, ref=ref, words=words[left:right],
                        text=''.join(w['text'] for w in local), precision='word',
                        records=[w['record'] for w in local],
                        start_ms=local[0]['start_ms'] if local else lo,
                        end_ms=local[-1]['end_ms'] if local else hi)
        output[cue['id']].setdefault(ASR_ROLES[model], []).append(evidence)


def aligned_qwen(row):
    block = (row.get('evidence') or {}).get('qwen')
    if not isinstance(block, dict) or not block.get('text'):
        return None
    links = block.get('links') or []
    fields = {'record_id', 'char_start', 'char_end', 'source_start_ms', 'source_end_ms'}
    if not links or not all(isinstance(x, dict) and fields <= x.keys() for x in links):
        return None
    return dict(model='Qwen ASR', text=block['text'], precision='window',
                start_ms=min(x['source_start_ms'] for x in links), end_ms=max(x['source_end_ms'] for x in links),
                ref=f"{row['id']}.evidence.qwen", links=links)


def populate(base, rows, parents, audio_sha, *, manifest=None, directory=None, transcript=None):
    output = {r['id']: {} for r in rows}
    anchors = []
    for row in rows:
        ev = row.get('evidence') or {}
        fw = text_of(ev.get('fw'))
        if row.get('review_only') or row.get('kind') == 'coverage_gap':
            continue
        cue = dict(id=row['id'], ja=fw or row['ja'], start_ms=row['start_ms'], end_ms=row['end_ms'])
        anchors.append(cue)
        if fw:
            fw_block = ev.get('fw')
            links = fw_block.get('links', []) if isinstance(fw_block, dict) else []
            timed = [x for x in links if isinstance(x, dict) and 'source_start_ms' in x and 'source_end_ms' in x]
            output[cue['id']]['fw'] = [dict(model='Faster-Whisper', text=fw,
                start_ms=min(x['source_start_ms'] for x in timed) if timed else cue['start_ms'],
                end_ms=max(x['source_end_ms'] for x in timed) if timed else cue['end_ms'],
                precision='word' if timed else 'cue', ref=ev.get('fw_record') or f"{cue['id']}.evidence.fw")]
    anchors.sort(key=lambda c: c['start_ms'])
    clip_start = base.get('audio_origin_ms', base.get('source_start_ms', 0))
    clip_end = base.get('source_end_ms') or max(r['end_ms'] for r in rows)
    for spec in cached_sources(manifest, directory, audio_sha, base, transcript):
        model = spec['model']
        raw = read(spec['path'])
        path = spec['path'].resolve()
        ref = dict(path=str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path),
                   sha256=spec.get('sha256') or sha(path))
        if model == SCRIBE:
            add_scribe(anchors, output, raw, spec['origin_ms'], ref)
        elif model == TRANSCRIBE:
            if abs(spec['start_ms']-clip_start)>1 or abs(spec['end_ms']-clip_end)>1:
                raise ValueError('Transcribe 备查词时轴必须绑定原请求音频范围')
            words = []
            for part in raw['candidates'][0]['content']['parts']:
                for word in part.get('audioTranscription', {}).get('words', []):
                    lo, hi = [round(spec['start_ms'] + float(word.get(k,'0s').removesuffix('s')) * 1000)
                              for k in ('startOffset','endOffset')]
                    if lo > hi or not clip_start - 1 <= lo <= hi <= clip_end + 1:
                        raise ValueError('Transcribe 词时轴超出原请求')
                    words.append(dict(text=word['word'],start_ms=lo,end_ms=hi,record=len(words)))
            attach_words(anchors, output, words, model, ref)
        elif model == QWEN:
            for i, chunk in enumerate(raw['chunks']):
                if 'chunk_index' in spec and i != spec['chunk_index']:
                    continue
                start, end = source_range(chunk, spec['origin_ms'])
                if start < clip_start - 1 or end > clip_end + 1:
                    continue  # The uncut text of a partially overlapping chunk crosses this audio.
                project_utterances(anchors, output, model, ref, start, end, [(i, chunk['text'])])
        elif 'jobs' in spec:
            for job in spec['jobs']:
                start, end = source_range(job, spec['origin_ms'])
                lines = [(i,u['ja']) for i,u in enumerate(raw['utterances']) if u.get('source_part') == job['part']]
                project_utterances(anchors, output, model, ref, start, end, lines)
        else:
            if spec['end_ms'] <= spec['start_ms']:
                raise ValueError('Fast-JA 的原片来源窗无效')
            if spec['start_ms'] < clip_start - 1 or spec['end_ms'] > clip_end + 1:
                raise ValueError('Fast-JA 无词时码，请提供审核音频范围内的来源窗')
            project_utterances(anchors, output, model, ref, spec['start_ms'], spec['end_ms'],
                               [(i, u['ja']) for i, u in enumerate(raw['utterances'])])
    for row in rows:
        sources = output[row['id']]
        if not row.get('review_only') and row.get('kind') != 'coverage_gap' and 'qwen' not in sources:
            archived = aligned_qwen(row)
            if archived:
                sources['qwen'] = [archived]
        seed = 'working_base'
        if protected(row):
            seed = 'saved'
        elif row.get('editorial_machine_candidate'):
            seed = 'editorial'
        elif sources.get('qwen'):
            row['ja'] = ''.join(item['text'] for item in sources['qwen'])
            seed = 'qwen'
        parents[row['id']]['editorial'] = dict(seed=seed, sources=sources)
