"""Serve a source-bound Review Workbench, durable progress, and checked production exports."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from functools import partial
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit

from review_ui_contract import ASSETS, validate
from serve_real05_pilot import ReviewHandler

ROOT = Path(__file__).resolve().parents[1]
STUDIO = Path(__file__).resolve().parent / 'review_ui/studio'
STUDIO_MIME = {
    'studio.css': 'text/css; charset=utf-8',
    'timeline_studio.js': 'text/javascript; charset=utf-8',
    'extension_studio.js': 'text/javascript; charset=utf-8',
    'studio.js': 'text/javascript; charset=utf-8',
}
sys.path.insert(0, str(ROOT / 'tests'))
from export_roundtrip_check import PLACEHOLDERS, classify, check, normalize, speaker_names, srt_body
from production_fast_draft import stamp
from srt_to_ass import Cue, DEFAULT_STYLE, build_ass, format_ass_time, format_line


def read(path):
    return json.loads(path.read_bytes())


def write_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Delivery:
    def __init__(self, run):
        self.run = run
        self.bundle = run / 'workbench'
        validate(self.bundle)
        source = self.bundle / 'workbench_data.json'
        # Same JSON.stringify and numeric representation as the browser, including handoff removal.
        js = ("const d=JSON.parse(require('fs').readFileSync(process.argv[1]));"
              "delete d.review_handoff;process.stdout.write(JSON.stringify(d))")
        if shutil.which('node'):
            data = read(source)
            serialized = subprocess.check_output(['node', '-e', js, str(source)])
        else:
            # JSON.stringify emits whole seconds in Whisper word timings as 0, not 0.0.
            def number(token):
                value = float(token)
                return int(value) if value.is_integer() and abs(value) < 2**53 else value
            data = json.loads(source.read_bytes(), parse_float=number)
            # Never accept mismatched bindings from other, legacy numeric encodings.
            data.pop('review_handoff', None)
            serialized = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
        self.binding = hashlib.sha256(serialized).hexdigest()
        self.bounds = data['audio_origin_ms'], data['audio_end_ms']
        self.progress = run / 'progress/speaker_review_progress.json'
        self.lock = Lock()
        self.export_lock = Lock()
        self.render_lock = Lock()
        self.render = None
        self.labels = None
        self.voice = self.voice_error = None
        self.active_render = None

    def burn(self, revision):
        if not self.render or not self.render_lock.acquire(False):
            raise ValueError('无视频或已有压制任务运行中')
        try:
            result = self.finalize(revision)
            path = self.run/'exports'/result['edition']/'delivery'
            self.active_render = result['edition']
            def worker():
                try:
                    self.render(path)
                finally:
                    self.active_render = None
                    self.render_lock.release()
            Thread(target=worker, daemon=True).start()
            return result
        except Exception:
            self.active_render = None
            self.render_lock.release()
            raise


    def current(self):
        return read(self.progress) if self.progress.exists() else None

    def save(self, p, base):
        if not isinstance(p, dict) or (p.get('schema'), p.get('binding'), p.get('synthetic')) != (
                'speaker-progress-v2', self.binding, False) or p.get('synthetic') is not False:
            raise ValueError('进度与本工作台来源不匹配')
        if type(base) is not int or base < 0 or type(p.get('revision')) is not int or not p.get('rows') or classify(p, self.bounds)['structural']:
            raise ValueError('进度版本或条目结构无效')
        with self.lock:
            old = self.current()
            if old == p:  # Retry after a response was lost.
                return
            if base != (old['revision'] if old else 0):
                body = json.dumps(p, ensure_ascii=False).encode()
                digest = hashlib.sha256(body).hexdigest()
                branch = self.progress.parent / 'conflicts' / f'r{base}-{p["revision"]}-{digest}.json'
                if not branch.exists():
                    write_bytes(branch, body)
                raise FileExistsError('其他会话已有更新。本页修改已另存为冲突副本，刷新后可下载。')
            if p['revision'] <= base:
                raise ValueError('进度版本必须递增')
            write_bytes(self.progress, json.dumps(p, ensure_ascii=False).encode())

    def finalize(self, revision):
        with self.export_lock:
            with self.lock:
                p = self.current()
            if not p or p['revision'] != revision:
                raise FileExistsError('待导出的进度版本已变化，请重试')
            classes = classify(p, self.bounds)
            bad = [i for i,c in classes['rows'].items()
                   if c.startswith('BLOCKING') or c == 'NOT_ELIGIBLE_PENDING_TRANSLATION']
            for row in p['rows']:
                if classes['rows'][row['id']] == 'ELIGIBLE' and any(
                        token in row[field] for token in PLACEHOLDERS for field in ('ja','zh')):
                    bad.append(row['id'])
            count = sum(c == 'ELIGIBLE' for c in classes['rows'].values())
            if classes['structural'] or bad or not count:
                raise ValueError('请补齐有效对白的翻译、正文和时间：' + '、'.join(bad[:20]))
            editions = self.run / 'exports'
            editions.mkdir(exist_ok=True)
            edition = Path(tempfile.mkdtemp(prefix=f'r{revision}-', dir=editions))
            write_bytes(edition / 'submitted_progress.json', json.dumps(p, ensure_ascii=False).encode())
            names = self.labels or speaker_names(self.bundle / 'core.js')
            rows = sorted((r for r in p['rows'] if classes['rows'][r['id']] == 'ELIGIBLE'),
                          key=lambda r: (r['start_ms'], r['end_ms']))
            cues, blocks = [], []
            for i, row in enumerate(rows, 1):
                start, end = row['start_ms'], row['end_ms']
                body = srt_body(row, names)
                blocks.append(f"{i}\n{stamp(start)} --> {stamp(end)}\n{body}")
                cues.append(Cue(i, start, end, tuple(body.split('\n')),
                                len(normalize(row['ja']).split('\n'))))
            style = read(DEFAULT_STYLE)
            # Keep both languages in one ASS event, even for simultaneous speakers.
            delivery = edition / 'delivery'
            write_bytes(delivery / 'draft.srt', ('\n\n'.join(blocks) + '\n').encode())
            write_bytes(delivery / 'draft.ass', build_ass(cues, style).encode())
            report = check(p, self.bounds, srt_text=(delivery / 'draft.srt').read_text(encoding='utf8'),
                           names=names)
            events = [line.split(',', 9) for line in (delivery / 'draft.ass').read_text(
                encoding='utf8').splitlines() if line.startswith('Dialogue:')]
            if report['status'] != 'PASS' or len(events) != count:
                raise ValueError('导出的字幕与保存进度不一致')
            for cue, event in zip(cues, events):
                expected = r'\N'.join(format_line(line, 'JP' if n < cue.japanese_lines else 'CN', style)
                                      for n, line in enumerate(cue.lines))
                if (len(event) != 10 or event[1:3] != [format_ass_time(cue.start_ms),
                                                      format_ass_time(cue.end_ms)] or event[9] != expected):
                    raise ValueError(f'第 {cue.index} 条 ASS 回读不一致')
            write_bytes(delivery / 'SUBTITLE_DELIVERY_RECEIPT.json', json.dumps(dict(
                revision=revision, roundtrip_check=report, bilingual_ass_events=len(events)
            ), ensure_ascii=False, indent=2).encode())
            with zipfile.ZipFile(delivery / 'bilingual.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
                for filename in ('draft.srt', 'draft.ass'):
                    archive.write(delivery / filename, filename)
            with self.lock:
                if self.current() != p:
                    raise FileExistsError('导出期间进度已更新，请重试')
                write_bytes(self.run / 'latest-export.txt', edition.name.encode())
            return {'revision':revision, 'cues':count, 'edition':edition.name}


class Handler(ReviewHandler):
    def __init__(self, *args, delivery, studio=False, **kwargs):
        self.delivery = delivery
        self.studio = studio
        super().__init__(*args, directory=str(delivery.bundle), **kwargs)

    def respond(self, code, body, mime='application/json'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def trusted_host(self):
        return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self.trusted_host():
            return self.send_error(403)
        if path == '/core.js':
            core = (self.delivery.bundle / 'core.js').read_text()
            restore = 'let old=localStorage.getItem(key);'
            if core.count(restore) != 1:
                return self.send_error(500, 'Unsupported workbench storage hook')
            core = core.replace(restore, 'let old=restoreDeliveryProgress(key,test);')
            if self.delivery.labels:
                labels = json.dumps(self.delivery.labels, ensure_ascii=False)
                core = re.sub(r'const SPEAKER_NAMES=Object.freeze\(\{[^}]+\}\);',
                              'const SPEAKER_NAMES=Object.freeze('+labels+');', core)
            snapshot = json.dumps(self.delivery.current(), ensure_ascii=False)
            conflicts = self.delivery.progress.parent / 'conflicts'
            branches = sorted(p.name for p in conflicts.glob('*.json'))
            client = (ROOT / 'config/review_ui/delivery_client.js').read_text()
            media = dict(video=bool(self.delivery.render), voice=self.delivery.voice, error=self.delivery.voice_error)
            return self.respond(200, ('const studioMedia=' + json.dumps(media) + ';\n' +
                                     'const deliveryBounds=' + json.dumps(self.delivery.bounds) + ';\n' +
                                     'const deliverySnapshot=' + snapshot + ';\n' +
                                     'const deliveryConflicts=' + json.dumps(branches) + ';\n' +
                                     client + '\n' + core).encode(), 'text/javascript; charset=utf-8')
        if path in ('/', '/review.html', '/review-classic.html'):
            folder = STUDIO if self.studio and path != '/review-classic.html' else self.delivery.bundle
            html = (folder / 'review.html').read_text(encoding='utf8')
            if folder == STUDIO and hasattr(self.delivery, 'home'):
                html = html.replace('Day1 听校工作台', '听校工作台').replace(
                    '<div class="brand-lockup">', '<div class="brand-lockup"><a class="btn btn-secondary btn-sm" href="' +
                    self.delivery.home + '">‹ 导入媒体</a>')
                if self.delivery.labels:
                    for key, name in speaker_names(self.delivery.bundle/'core.js').items():
                        if key in self.delivery.labels:
                            html = html.replace('>'+name+'<', '>'+self.delivery.labels[key]+'<').replace(
                                '</kbd> '+name+'<', '</kbd> '+self.delivery.labels[key]+'<')
                if self.delivery.translate:
                    html = html.replace('<span class="field-meta tabular" id="zhCount"', '<button type="button" class="btn btn-secondary btn-xs" id="translateCue">重译本句</button><span class="field-meta tabular" id="zhCount"')
            return self.respond(200, html.encode(), 'text/html; charset=utf-8')
        if path.startswith('/ui/') and (asset := path.removeprefix('/ui/')) in STUDIO_MIME:
            return self.respond(200, (STUDIO / asset).read_bytes(), STUDIO_MIME[asset])
        if re.fullmatch(r'/conflicts/r[0-9]+-[0-9]+-[0-9a-f]{64}\.json', path):
            branch = self.delivery.progress.parent / path[1:]
            if branch.is_file():
                return self.respond(200, branch.read_bytes(), 'application/octet-stream')
            return self.send_error(404)
        render = re.fullmatch(r'/render/(r[0-9]+-[a-z0-9_]+)/(status|bilingual\.mp4)', path)
        if render:
            directory = self.delivery.run/'exports'/render[1]/'delivery'
            video = directory/'bilingual.mp4'
            if render[2] == 'status':
                running = self.delivery.active_render == render[1]
                progress = directory/'progress.txt'
                seconds = 0
                if running and progress.exists():
                    with progress.open('rb') as f:
                        f.seek(max(0, progress.stat().st_size - 2048))
                        times = re.findall(rb'out_time_us=(\d+)', f.read())
                        if times:
                            seconds = int(times[-1])//1000000
                return self.respond(200, dict(ready=video.is_file(), running=running, seconds=seconds))
            if not video.is_file():
                return self.send_error(404)
            with video.open('rb') as stream:
                self.send_response(200)
                self.send_header('Content-Type','video/mp4')
                self.send_header('Content-Disposition','attachment; filename="bilingual.mp4"')
                self.send_header('Content-Length',str(video.stat().st_size))
                self.end_headers()
                if self.command != 'HEAD':
                    shutil.copyfileobj(stream,self.wfile,1024*1024)
                return
        if path == '/api/identity':
            return self.respond(200, {'run':str(self.delivery.run), 'binding':self.delivery.binding})
        if path == '/api/progress':
            return self.respond(200, self.delivery.current())
        if path in ('/delivery/draft.srt', '/delivery/draft.ass'):
            latest = self.delivery.run / 'latest-export.txt'
            if latest.exists():
                path = '/exports/' + latest.read_text() + path
        if re.fullmatch(r'/exports/r[0-9]+-[a-z0-9_]+/delivery/(?:draft\.(?:srt|ass)|bilingual\.zip)', path):
            artifact = self.delivery.run / path[1:]
            if artifact.is_file():
                return self.respond(200, artifact.read_bytes(), 'application/octet-stream')
        if path in {'/' + name for name in ASSETS | {'review_manifest.json'}}:
            return super().do_HEAD() if self.command == 'HEAD' else super().do_GET()
        self.send_error(404)

    do_HEAD = do_GET

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.trusted_host() or self.headers.get('Origin') != 'http://' + self.headers['Host']:
            return self.send_error(403)
        if self.headers.get('Content-Type') != 'application/json':
            return self.send_error(415)
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= 64 * 1024 * 1024:
                return self.send_error(413)
            value = json.loads(self.rfile.read(length))
            if path == '/api/translate' and getattr(self.delivery, 'translate', None):
                text = value['text']
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 1000:
                    raise ValueError('请先输入一条日文')
                return self.respond(200, {'zh': self.delivery.translate(text)})
            if path == '/api/progress':
                self.delivery.save(value['progress'], value['base'])
                return self.respond(200, {'revision':value['progress']['revision']})
            if path == '/api/burn':
                return self.respond(200, self.delivery.burn(value['revision']))
            if path == '/api/finalize':
                return self.respond(200, self.delivery.finalize(value['revision']))
            self.send_error(404)
        except FileExistsError as exc:
            self.respond(HTTPStatus.CONFLICT, {'error':str(exc)})
        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as exc:
            self.respond(HTTPStatus.UNPROCESSABLE_ENTITY, {'error':str(exc)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--run-dir', type=Path)
    target.add_argument('--demo', action='store_true', help='Create or resume a local offline Studio demo')
    parser.add_argument('--port', type=int, default=19392)
    parser.add_argument('--studio', action='store_true', help='Use the Studio interface at /review.html')
    args = parser.parse_args()
    if args.demo:
        demo = ROOT / '.studio-demo'
        if not demo.exists():
            subprocess.run([sys.executable, '-B', str(ROOT/'examples/studio_demo.py'), str(demo)], check=True)
        args.run_dir = demo / 'run'
        args.studio = True
    state = Delivery(args.run_dir.resolve())
    handler = partial(Handler, delivery=state, studio=args.studio)
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler) as server:
        print(f'http://127.0.0.1:{server.server_port}/review.html', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
