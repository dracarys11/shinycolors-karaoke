"""Serve a source-bound Review Workbench, durable progress, and checked production exports."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from functools import partial
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Lock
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
from export_roundtrip_check import PLACEHOLDERS, classify, compare_progress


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
        data = read(source)
        # Same JSON.stringify and numeric representation as the browser, including handoff removal.
        js = ("const d=JSON.parse(require('fs').readFileSync(process.argv[1]));"
              "delete d.review_handoff;process.stdout.write(JSON.stringify(d))")
        self.binding = hashlib.sha256(subprocess.check_output(['node', '-e', js, str(source)])).hexdigest()
        self.bounds = data['audio_origin_ms'], data['audio_end_ms']
        self.progress = run / 'progress/speaker_review_progress.json'
        self.lock = Lock()
        self.export_lock = Lock()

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
            (edition / 'workbench').symlink_to(self.bundle, target_is_directory=True)
            progress = edition / 'submitted_progress.json'
            write_bytes(progress, json.dumps(p, ensure_ascii=False).encode())
            plan = {'mode':'pipeline', 'batch':'fresh_e2e_20261107'}
            write_bytes(edition / 'workflow_plan.json', json.dumps(plan).encode())
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'config/run_production_e2e_workflow.py'),
                                     'finalize', '--run-dir', str(edition), '--progress', str(progress)],
                                    cwd=ROOT, capture_output=True, text=True, timeout=360)
            delivery = edition / 'delivery'
            if result.returncode:
                detail = (result.stderr or result.stdout)[-500:]
                raise ValueError('生产导出未通过，详见 ' + str(edition) + ' ' + detail)
            receipt = read(delivery / 'SUBTITLE_DELIVERY_RECEIPT.json')
            diff = compare_progress(p, read(delivery / 'draft_progress.json'))
            write_bytes(delivery / 'progress_check.json', json.dumps(diff, ensure_ascii=False).encode())
            if (receipt['roundtrip_check']['status'] != 'PASS' or
                    count != receipt['deliverable_srt']['cues'] or diff['status'] != 'PASS'):
                raise ValueError('导出与保存的进度不一致，详见 ' + str(delivery))
            link = edition / 'publish'
            link.symlink_to(delivery, target_is_directory=True)
            link.replace(self.run / 'delivery')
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
            snapshot = json.dumps(self.delivery.current(), ensure_ascii=False)
            conflicts = self.delivery.progress.parent / 'conflicts'
            branches = sorted(p.name for p in conflicts.glob('*.json'))
            client = (ROOT / 'config/review_ui/delivery_client.js').read_text()
            return self.respond(200, ('const deliverySnapshot=' + snapshot + ';\n' +
                                     'const deliveryConflicts=' + json.dumps(branches) + ';\n' +
                                     client + '\n' + core).encode(), 'text/javascript; charset=utf-8')
        if path in ('/', '/review.html', '/review-classic.html'):
            folder = STUDIO if self.studio and path != '/review-classic.html' else self.delivery.bundle
            return self.respond(200, (folder / 'review.html').read_bytes(), 'text/html; charset=utf-8')
        if path.startswith('/ui/') and (asset := path.removeprefix('/ui/')) in STUDIO_MIME:
            return self.respond(200, (STUDIO / asset).read_bytes(), STUDIO_MIME[asset])
        if re.fullmatch(r'/conflicts/r[0-9]+-[0-9]+-[0-9a-f]{64}\.json', path):
            branch = self.delivery.progress.parent / path[1:]
            if branch.is_file():
                return self.respond(200, branch.read_bytes(), 'application/octet-stream')
            return self.send_error(404)
        if path == '/api/identity':
            return self.respond(200, {'run':str(self.delivery.run), 'binding':self.delivery.binding})
        if path == '/api/progress':
            return self.respond(200, self.delivery.current())
        if (path in ('/delivery/draft.srt', '/delivery/draft.ass') or
                re.fullmatch(r'/exports/r[0-9]+-[a-z0-9_]+/delivery/draft\.(?:srt|ass)', path)):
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
            if path == '/api/progress':
                self.delivery.save(value['progress'], value['base'])
                return self.respond(200, {'revision':value['progress']['revision']})
            if path == '/api/finalize':
                return self.respond(200, self.delivery.finalize(value['revision']))
            self.send_error(404)
        except FileExistsError as exc:
            self.respond(HTTPStatus.CONFLICT, {'error':str(exc)})
        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as exc:
            self.respond(HTTPStatus.UNPROCESSABLE_ENTITY, {'error':str(exc)})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', type=Path, required=True)
    parser.add_argument('--port', type=int, default=19392)
    parser.add_argument('--studio', action='store_true', help='Use the Studio interface at /review.html')
    args = parser.parse_args()
    state = Delivery(args.run_dir.resolve())
    handler = partial(Handler, delivery=state, studio=args.studio)
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler) as server:
        server.serve_forever()
