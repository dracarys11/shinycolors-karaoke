"""Release entry for new subtitle review workbenches."""
import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from review_ui.continuation import build as continuation
from review_ui.editorial_sources import populate
from review_ui.preedit import apply_preedit

ROOT = Path(__file__).resolve().parents[1]
MODULES = ROOT / 'config/review_ui'
SHARED = ROOT / 'projects/shared_review_workbench/build'
UX = ROOT / 'projects/run02_ux_workbench_2026-11-06'
ASSETS = {'review.html', 'core.js', 'extension.js', 'timeline.js',
          'speaker_progress_migration.js', 'workbench_data.json',
          'legacy_output_ids.json', 'review_audio.wav', 'peaks.json', 'ass_header.json'}
REGISTRY = MODULES / 'components.json'
REFERENCE = ROOT / 'projects/three_speaker_continuation_20261105/run_04_fw25/workbench'
STORAGE = [REFERENCE / 'progress_codec.js', REFERENCE / 'progress_lossless_storage.js',
           MODULES / 'progress_storage.js']


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def registry():
    components = json.loads(REGISTRY.read_text())
    for relative, expected in components.items():
        if digest(ROOT / relative) != expected:
            raise ValueError(f'组件版本不匹配 {relative}')
    return components


def apply_reference_split(core):
    """Keep the frozen Blind01 split interaction and its undo behavior together."""
    reference = (REFERENCE / 'core.js').read_text()
    for pattern in (
        r'^function splitPreview\(r\)\{[\s\S]*?^\}',
        r'^function undoOperation\(\)\{[^\n]*',
    ):
        implementations = re.findall(pattern, reference, re.MULTILINE)
        if len(implementations) != 1:
            raise ValueError('无法定位唯一的 Blind01 拆分或撤销实现')
        core, count = re.subn(pattern, lambda _: implementations[0], core, flags=re.MULTILINE)
        if count != 1:
            raise ValueError('无法定位唯一的共享工作台拆分或撤销入口')
    return core


def canonical_files():
    html = (SHARED / 'review.html').read_text()
    html = html.replace('定位 Gold #', '定位原句 #')
    html = html.replace('</html>', '<script src="timeline.js"></script><script src="extension.js"></script></html>')
    core = apply_reference_split((SHARED / 'core.js').read_text())
    core = core.replace('Gold #', '原句 #')
    core = core.replace('const test=true;', "const test=new URLSearchParams(location.search).get('test')==='1';")
    # Retain actual overlaps and avoid an inherited start at or beyond the end.
    core = core.replace('r.start_ms===prev.end_ms)continue;', 
                        'r.start_ms===prev.end_ms||prev.end_ms>=r.end_ms||r.timing_candidate_provenance?.source_start_ms!=null)continue;')
    # Coverage is about source text order, independent of audition/overlap ordering.
    core = core.replace('.sort((a,b)=>a.start_ms-b.start_ms);let exclusion=', 
                        ';let exclusion=')
    core = core.replace('syncSplitStarts();', '')
    # Optional, source-bound progress for an isolated review handoff.
    core = core.replace('let hash=await crypto.subtle.digest', 
                        'const handoff=D.review_handoff;delete D.review_handoff;let hash=await crypto.subtle.digest')
    core = core.replace("D.windows.forEach((w,i)=>",
                        "if(!test&&!old&&handoff?.progress?.binding===binding&&handoff.progress.synthetic===false)"
                        "S=clone(handoff.progress);else if(!old){try{const prior=priorPreeditProgress(D,binding,test);"
                        "if(prior){S=prior;msg('已沿用上一版人工进度并更新未编辑的候选')}}"
                        "catch{msg('旧版进度读取失败，可用原审核包备份恢复。')}}D.windows.forEach((w,i)=>")
    core = core.replace("if(p.binding!==S.binding||p.synthetic!==test)",
                        "p=rebasePreeditProgress(p,D,S.binding,test);if(p.binding!==S.binding||p.synthetic!==test)")
    core = core.replace("a.src='review_audio.wav';setWindow(0)", 
                        "a.src='review_audio.wav';setWindow(!test&&!old&&handoff?.progress?.binding===binding&&D.windows[handoff.window]?handoff.window:0)")

    core = core.replace('function mergePreview(r){', 'function mergePreview(r, picked){')
    core = core.replace("if(!next){msg('没有下一条可合并发言')", 
                        "next=picked||next;if(!next){msg('没有下一条可合并发言')")
    core = core.replace("let box=document.createElement('section');box.className='panel';let title=",
                        "if(!DraftExport.isDialogue(r)||!DraftExport.isDialogue(next)){msg('待核覆盖窗不能合并为字幕。');return}"
                        "let box=document.createElement('section');box.className='panel';let title=", 1)
    # The active SRT and ASS handlers live together in the extension.
    core = ''.join(line for line in core.splitlines(keepends=True) if not line.startswith("$('srt').onclick="))
    # Large saved progress falls back to the reference lossless storage codec.
    for old, new in [('localStorage.setItem(key,JSON.stringify(S))', 'storeProgress(key,S)'),
                     ("JSON.parse(localStorage.getItem(key)||'null')", 'decodeProgress(localStorage.getItem(key))'),
                     ('S=JSON.parse(old)', 'S=decodeProgress(old)'),
                     ('JSON.parse(e.newValue).revision', 'decodeProgress(e.newValue).revision')]:
        if core.count(old) != 1:
            raise ValueError(f'核心存储调用不唯一 {old}')
        core = core.replace(old, new)
    storage = ''.join(path.read_text() + '\n' for path in STORAGE)
    core = storage + (ROOT/'projects/shared_review_workbench/src/draft_export.js').read_text() + '\n' + core
    timeline = (MODULES / 'timeline.js').read_text()
    extension = (MODULES/'sentence_editor.js').read_text() + '\n' + (MODULES/'extension.js').read_text()
    return {'review.html': html, 'core.js': core, 'timeline.js': timeline, 'extension.js': extension}


def server(directory, port):
    spec = importlib.util.spec_from_file_location('range_server', ROOT / 'config/serve_real05_pilot.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    class Handler(module.ReviewHandler):
        def send_head(self):
            if self.path.split('?', 1)[0] not in {'/' + name for name in ASSETS | {'review_manifest.json'}}:
                self.send_error(404)
                return None
            return super().send_head()

        def copyfile(self, source, output):
            try:
                super().copyfile(source, output)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Chrome may cancel a media range on seek.

    return ThreadingHTTPServer(('127.0.0.1', port), partial(Handler, directory=str(directory)))


def validate(directory, require_current=False):
    manifest = json.loads((directory / 'review_manifest.json').read_text())
    if require_current:
        if manifest['components'] != registry() or manifest['adapter'] not in ('continuation-v1', 'run02-data-v1'):
            raise ValueError('未注册的工作台版本或适配器')
        for name, expected in canonical_files().items():
            if (directory / name).read_text() != expected:
                raise ValueError(f'入口不由已注册核心生成 {name}')
        for name, src in [('speaker_progress_migration.js', SHARED / 'speaker_progress_migration.js')]:
            if digest(directory / name) != digest(src):
                raise ValueError(f'组件内容不符 {name}')
    if set(manifest['assets']) != ASSETS:
        raise ValueError('审核包资产清单不完整')
    for name, expected in manifest['assets'].items():
        if Path(name).name != name or digest(directory / name) != expected:
            raise ValueError(f'包内容变更 {name}')
    data = json.loads((directory / 'workbench_data.json').read_text())
    rows = data['rows']
    if (data['schema'] != 'speaker-workbench-v2' or len(rows) != manifest['expected_rows']
            or len({row['id'] for row in rows}) != len(rows)
            or any(row['parent'] not in data['parents'] for row in rows)):
        raise ValueError('适配器数据不满足审核合同')
    return manifest


def build(args):
    components = registry()
    args.directory.mkdir(parents=True)
    for name, contents in canonical_files().items():
        (args.directory / name).write_text(contents)
    shutil.copyfile(SHARED / 'speaker_progress_migration.js', args.directory / 'speaker_progress_migration.js')
    if args.adapter == 'continuation-v1':
        continuation(args.source, args.directory)
    else:
        for name in ('workbench_data.json', 'legacy_output_ids.json', 'review_audio.wav', 'ass_header.json'):
            shutil.copyfile(args.source / name, args.directory / name)
    # A directly supplied older candidate package can also contain cached ASR.
    # Repackage those untouched dialogue seeds through the same editor; historical
    # packages and already reviewed texts remain attributable to their original source.
    data_file = args.directory / 'workbench_data.json'
    packaged = json.loads(data_file.read_bytes())
    eligible = []
    for row in packaged['rows']:
        card = packaged['parents'][row['parent']].get('editorial')
        if card and 'preedit' not in card and row['id'] == row['parent'] and card.get('sources'):
            qwen = ''.join(x['text'] for x in card['sources'].get('qwen', ()))
            if card.get('seed') == 'qwen' and qwen and row['ja'] != qwen:
                card['seed'] = 'saved'
            eligible.append(row)
    if eligible:
        apply_preedit(eligible, packaged['parents'])
        write(data_file, packaged)
    source_file = args.source / ('subtitle_mapping.json' if args.adapter == 'continuation-v1' else 'workbench_data.json')
    native = json.loads(source_file.read_text())
    expected_rows = len(native if args.adapter == 'continuation-v1' else native['rows'])
    if expected_rows < 1:
        raise ValueError('适配器来源无记录')
    # Reuse the existing waveform producer against the isolated bundle.
    spec = importlib.util.spec_from_file_location('peaks', UX / 'tools/precompute_peaks.py')
    peaks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(peaks)
    peaks.WAV, peaks.OUT = args.directory / 'review_audio.wav', args.directory / 'peaks.json'
    if peaks.main():
        raise ValueError('波形生成失败')
    write(args.directory / 'review_manifest.json', {
        'version': 'Run02-shared-contract-v1', 'adapter': args.adapter,
        'expected_rows': expected_rows, 'source_sha256': digest(source_file),
        'components': components, 'source': str(args.source.resolve()),
        'assets': {name: digest(args.directory / name) for name in sorted(ASSETS)},
    })
    validate(args.directory)
    if getattr(args, "verify_browser", False):
        gate(args.directory)


def gate(directory):
    validate(directory, require_current=True)
    (directory / 'contract_receipt.json').unlink(missing_ok=True)
    with server(directory, 0) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(['node', str(MODULES / 'browser_gate.cjs'), str(http.server_port),
                            str(directory)], check=True, timeout=90)
        finally:
            http.shutdown()
            thread.join()
    write(directory / 'contract_receipt.json', {
        'status': 'REVIEW_UI_CONTRACT_PASSED',
        'manifest_sha256': digest(directory / 'review_manifest.json'),
        'browser_sha256': digest(directory / 'browser_evidence.json'),
        'test_sha256': digest(MODULES / 'browser_gate.cjs'),
    })


def _flag_label(flag):
    """Content risk flags arrive as plain strings (legacy) or structured dicts
    (Batch09-style checks); the workbench pending list needs display strings.
    The underlying event data is never modified."""
    if isinstance(flag, str):
        return flag
    if isinstance(flag, dict):
        code = flag.get('code') or flag.get('type') or 'risk_flag'
        detail = flag.get('detail') or flag.get('summary') or ''
        return f'{code}: {detail}' if detail else code
    return str(flag)


def predecessor_metadata(directory, data):
    """Permit progress migration only across editions with identical audio, cue IDs, clocks and raw seeds."""
    directory = Path(directory)
    validate(directory)
    path = directory / 'workbench_data.json'
    old = json.loads(path.read_bytes())
    coordinates = lambda item: [(r['id'], r['parent'], r['start_ms'], r['end_ms']) for r in item['rows']]
    if (old.get('audio_sha256', data['audio_sha256']) != data['audio_sha256'] or digest(directory/'review_audio.wav') != data['audio_sha256']
            or coordinates(old) != coordinates(data) or old['windows'] != data['windows']):
        raise ValueError('上一版审核包的音频或字幕范围不同')
    for row, current in zip(old['rows'], data['rows']):
        key = row['parent']
        a = old['parents'][key].get('editorial')
        b = data['parents'][key]['editorial']
        if a is None:
            # Early master-editor packages predate ASR cards. Verify the entire
            # bilingual base and exact WAV before carrying their bound edits forward.
            if b['seed'] in ('editorial', 'saved') and (row['ja'], row['zh']) == (current['ja'], current['zh']):
                continue
            raise ValueError('上一版双语底稿不匹配')
        if a['seed'] != b['seed'] or a['sources'].get('qwen') != b['sources'].get('qwen'):
            raise ValueError('上一版审核包的原始起稿不同')
    # Match the exact WebCrypto input, including ECMAScript number serialization.
    script = ("const d=JSON.parse(require('fs').readFileSync(process.argv[1]));delete d.review_handoff;"
              "process.stdout.write(require('crypto').createHash('sha256').update(JSON.stringify(d)).digest('hex'))")
    binding = subprocess.check_output(['node','-e',script,str(path)],text=True)
    return dict(binding=binding, audio_sha256=data['audio_sha256'],rows={r['id']:r['ja'] for r in old['rows']})


def render_working_base(base, directory, audio, *, evidence_dir=None, evidence_manifest=None, fast_ja_transcript=None, predecessor=None):
    """Use the registered Blind01/Run02 UI for an ordinary saved working base."""
    directory, audio = Path(directory), Path(audio)
    events = base['events']
    origin = base.get('audio_origin_ms', base.get('source_start_ms', 0))
    end = base.get('source_end_ms') or max(e['end_ms'] for e in events)
    rows, parents, windows = [], {}, {}
    for e in events:
        if e.get('exclude_from_srt'):
            continue
        triage = e.get('post_editorial_triage') or {}
        issue_summaries = [issue['summary'] for issue in triage.get('issues', []) if issue.get('summary')]
        pending = list(dict.fromkeys([*(_flag_label(f) for f in (e.get('content_risk_flags') or [])), *issue_summaries]))
        note = ' · '.join(dict.fromkeys(filter(None, [e.get('notes'), *issue_summaries])))
        row = dict(e, parent=e['id'], zh=e.get('zh') or '［待翻译］', speaker=e.get('speaker', ''),
                   source=e.get('source', 'production_fast_working'),
                   status=e.get('status', 'Draft'), history=e.get('history', []),
                   pending=pending,
                   review=e.get('review', {'identity': False,
                       'text': e.get('acceptance') == 'HumanAccepted' and e.get('human_accepted') is True,
                       'timing': False}),
                   note=note)
        rows.append(row)
        parents[e['id']] = dict(id=e['id'], ja=e['ja'], zh=row['zh'], intervals=[])
        slot = max(0, (e['start_ms'] - origin) // 20000)
        window = windows.setdefault(slot, dict(start_ms=origin+slot*20000,
            end_ms=min(end, origin+(slot+1)*20000), parents=[]))
        window['parents'].append(e['id'])
    data = dict(schema='speaker-workbench-v2', audio_origin_ms=origin,
                audio_end_ms=end, parents=parents, rows=rows,
                windows=[windows[k] for k in sorted(windows)], synthetic=False)
    audio_sha = digest(audio)
    existing = None
    if directory.exists():
        validate(directory)
        existing = json.loads((directory/'workbench_data.json').read_text())
        if digest(directory/'review_audio.wav') != audio_sha:
            raise ValueError('输出目录已有不同音频，请另选目录以保留编辑进度')
    populate(base, rows, parents, audio_sha, manifest=evidence_manifest, directory=evidence_dir,
             transcript=fast_ja_transcript)
    apply_preedit(rows, parents)
    data['audio_sha256'] = audio_sha
    if predecessor is not None:
        data['preedit_predecessor'] = predecessor_metadata(predecessor, data)
    if existing is not None:
        if existing != data:
            raise ValueError('输出目录已有不同工作稿，请另选目录以保留编辑进度')
        return directory/'review.html'
    # Reuse established ASS styles rather than create another style/editor system.
    header = ROOT/'projects/three_speaker_continuation_20261105/run_04_fw25/workbench/ass_header.json'
    with tempfile.TemporaryDirectory(prefix='production-workbench-') as staging:
        staging = Path(staging)
        write(staging/'workbench_data.json', data)
        write(staging/'legacy_output_ids.json', {})
        shutil.copyfile(header, staging/'ass_header.json')
        shutil.copyfile(audio, staging/'review_audio.wav')
        build(SimpleNamespace(directory=directory, source=staging,
                              adapter='run02-data-v1', verify_browser=False))
    return directory/'review.html'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['build', 'working', 'gate', 'serve'])
    parser.add_argument('directory', type=Path)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--audio', type=Path, help='working 使用的审核 WAV')
    parser.add_argument('--evidence-dir', type=Path, help='含 raw/ 和可选 editorial_sources.json 的已有材料目录')
    parser.add_argument('--editorial-sources', type=Path, help='绑定审核音频 SHA-256 的逐句证据清单')
    parser.add_argument('--adapter', choices=['continuation-v1', 'run02-data-v1'], default='continuation-v1')
    parser.add_argument('--port', type=int, default=18993)
    parser.add_argument('--verify-browser', action='store_true', help='run optional browser verification after build')
    args = parser.parse_args()
    try:
        if args.action == 'build':
            build(args)
        elif args.action == 'working':
            if not args.source or not args.audio:
                parser.error('working 需要 --source <review_base.json> 和 --audio <WAV>')
            render_working_base(json.loads(args.source.read_text()), args.directory, args.audio,
                                evidence_dir=args.evidence_dir, evidence_manifest=args.editorial_sources)
        elif args.action == 'gate':
            gate(args.directory)
        else:
            validate(args.directory)
            with server(args.directory, args.port) as http:
                print(f'http://127.0.0.1:{args.port}/review.html', flush=True)
                http.serve_forever()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f'REVIEW_UI_CONTRACT_FAILED: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
