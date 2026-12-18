"""Double-click launcher and loopback-only media intake for Studio."""
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid
import webbrowser

from serve_editorial_delivery import Delivery, Handler, ROOT, STUDIO, write_bytes
from studio_models import CATALOG, SOURCES, prepare

DESKTOP = '--desktop' in sys.argv
PORT = 19491 if DESKTOP else 19490
DATA = ROOT / '.studio-local'
if DESKTOP:
    import certifi
    os.environ['SSL_CERT_FILE'] = certifi.where()
    support = Path(os.environ['LOCALAPPDATA']) if os.name == 'nt' else Path.home()/'Library/Application Support'
    DATA = support / 'ShinyColors Studio'
    if '--no-browser' in sys.argv and os.environ.get('STUDIO_TEST_DIR'):
        DATA = Path(os.environ['STUDIO_TEST_DIR'])
    # Windows GUI launchers have no console. BaseHTTPRequestHandler writes
    # every response to stderr, even when stdout is disconnected.
    if sys.stderr is None:
        DATA.mkdir(parents=True, exist_ok=True)
        sys.stderr = (DATA/'server.log').open('w', encoding='utf8', buffering=1)
    if sys.stdout is None:
        sys.stdout = sys.stderr
    os.environ['PYTHONNOUSERSITE'] = '1'
    os.environ.pop('PYTHONPATH', None)
    os.environ.pop('PYTHONHOME', None)
    # Only use the runtime bundled with the application.
    os.environ['PATH'] = os.defpath if os.name != 'nt' else str(Path(os.environ['SystemRoot'])/'System32')
JOBS = DATA / 'jobs'
MAC_ARM = sys.platform == 'darwin' and platform.machine() == 'arm64'
ENGINES = ('tiny', 'whisper', 'parakeet') + (('qwen',) if MAC_ARM else ())
busy = threading.Lock()
editors = {}
editor_lock = threading.Lock()


def runtime(engine, notify):
    if DESKTOP:
        return Path(sys.executable)
    engine = 'whisper' if engine == 'tiny' else engine
    env = DATA / f'{engine}-py{sys.version_info.major}{sys.version_info.minor}'
    python = env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    specs = [ROOT / 'requirements' / (s + '.txt') for s in ('studio', engine)]
    stamp = hashlib.sha256(b''.join(p.read_bytes() for p in specs)).hexdigest()
    marker = env / 'installed'
    if python.exists() and marker.exists() and marker.read_text() == stamp:
        return python
    notify('首次初始化 · 创建独立的 Python 环境')
    subprocess.run([sys.executable, '-m', 'venv', str(env)], check=True)
    notify('安装本地转写、翻译和音频组件')
    subprocess.run([str(python), '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--only-binary=:all:', '-r', str(specs[0]), '-r', str(specs[1])], check=True)
    marker.write_text(stamp)
    return python


def run_job(folder, state):
    def update(message, status='running'):
        state.update(message=message, status=status)
        write_bytes(folder/'status.json', json.dumps(state, ensure_ascii=False).encode())
    try:
        engine = state['engine']
        update('检查运行环境')
        python = runtime(engine, update)
        def model(key):
            title = '日译中' if key == 'translation' else engine.title()
            return prepare(DATA/'models', key, state['source'], lambda msg: update(title + ' · ' + msg))
        asr = model(engine)
        mt = model('translation') if state['translate'] else ''
        update('打开媒体文件')
        with (folder/'worker.log').open('w', encoding='utf8') as log:
            command = [str(python), '-Bu', str(ROOT/'config/studio_worker.py'),
                       str(folder), engine, str(asr), str(mt)]
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, text=True,
                                  encoding='utf8', errors='replace',
                                  env={**os.environ, 'PYTHONUTF8':'1'}) as proc:
                for line in proc.stdout:
                    update(line.strip()[:180])
                if proc.wait():
                    error = (folder/'worker.log').read_text(encoding='utf8', errors='replace').splitlines()
                    raise ValueError(error[-1][:220] if error else '请检查文件是否包含音轨')
        Delivery(folder)
        update('字幕已生成', 'ready')
    except Exception as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            message = '无法安装组件，请检查网络与 Python 版本，建议使用 64 位 Python 3.13。'
        else:
            message = str(exc)[:280]
        update(message or '处理失败，请重新选择文件', 'error')
    finally:
        (folder/'input').unlink(missing_ok=True)
        busy.release()


def review_url(folder, home):
    with editor_lock:
        if folder not in editors:
            service = Delivery(folder)
            service.home = home
            meta = json.loads((folder/'status.json').read_bytes())
            def translate_one(text):
                with busy:
                    python = runtime(meta['engine'], lambda _: None)
                    model = prepare(DATA/'models', 'translation', meta['source'], lambda _: None)
                    result = subprocess.run([str(python), '-X', 'utf8', str(ROOT/'config/studio_worker.py'),
                                             '--translate', str(model)], input=text, capture_output=True,
                                            encoding='utf8', check=True, timeout=120)
                    return result.stdout.strip()
            service.translate = translate_one if meta['translate'] else None
            server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, delivery=service, studio=True))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            editors[folder] = server
        return f'http://127.0.0.1:{editors[folder].server_port}/review.html'


class Intake(BaseHTTPRequestHandler):
    @property
    def host(self):
        return f'127.0.0.1:{self.server.server_port}'

    def send_data(self, data, status=200, mime='application/json; charset=utf-8'):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get('Host') != self.host:
            return self.send_error(403)
        path = urlsplit(self.path).path
        if path == '/':
            page = (STUDIO/'import.html').read_bytes()
            if DESKTOP:
                page = page.replace('首次使用会联网安装所选组件、下载并校验模型。工作音频、字幕与进度保存在项目目录的 .studio-local 文件夹中。'.encode(),
                                    '应用已内置运行组件，首次使用会联网下载并校验模型。项目与进度保存在本机用户数据目录。'.encode())
            return self.send_data(page, mime='text/html; charset=utf-8')
        if path == '/api/jobs':
            jobs = [json.loads(p.read_bytes()) for p in sorted(JOBS.glob('*/status.json'), reverse=True)]
            for item in jobs:
                if item['status'] == 'running' and not busy.locked():
                    item.update(status='error', message='上次处理被中断，请重新导入')
            models = {}
            for name, spec in CATALOG.items():
                root = DATA/'models'/name/spec['revision']
                models[name] = sum(size for f, (size, _) in spec['files'].items()
                                   if not (root/f).is_file() or (root/f).stat().st_size != size)
            return self.send_data(dict(jobs=jobs, models=models, engines=ENGINES, busy=busy.locked()))
        self.send_error(404)

    def do_POST(self):
        if self.headers.get('Host') != self.host or self.headers.get('Origin') != 'http://' + self.host:
            return self.send_error(403)
        match = re.fullmatch(r'/open/(\d{14}-[0-9a-f]{12})', self.path)
        if match:
            folder = JOBS / match[1]
            if not (folder/'workbench/review_manifest.json').is_file():
                return self.send_error(404)
            try:
                return self.send_data(dict(url=review_url(folder, 'http://' + self.host + '/')))
            except (OSError, ValueError) as exc:
                return self.send_data(dict(error=str(exc)), 422)
        if self.path != '/import':
            return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            info = json.loads(self.headers.get('X-Media-Info', '{}'))
            engine, source, translate = info['engine'], info['source'], info['translate']
            if engine not in ENGINES or source not in SOURCES or type(translate) is not bool:
                raise ValueError()
            name = str(info['name'])[:180]
        except (KeyError, TypeError, ValueError):
            return self.send_data(dict(error='请重新选择文件和模型'), 400)
        if not 0 < length < shutil.disk_usage(DATA).free:
            return self.send_data(dict(error='文件为空或可用磁盘空间不足'), 413)
        if not busy.acquire(False):
            return self.send_data(dict(error='已有任务正在处理'), 409)
        key = time.strftime('%Y%m%d%H%M%S') + '-' + uuid.uuid4().hex[:12]
        folder = JOBS/key
        try:
            folder.mkdir()
            self.connection.settimeout(90)
            with (folder/'input').open('xb') as dest:
                while length:
                    chunk = self.rfile.read(min(1024 * 1024, length))
                    if not chunk:
                        raise OSError('文件传输中断')
                    dest.write(chunk)
                    length -= len(chunk)
            item = dict(id=key, name=name, engine=engine, translate=translate, source=source,
                        created=time.strftime('%m-%d %H:%M'), status='running', message='读取文件')
            write_bytes(folder/'status.json', json.dumps(item).encode())
            threading.Thread(target=run_job, args=(folder, item), daemon=True).start()
        except Exception as exc:
            busy.release()
            (folder/'input').unlink(missing_ok=True)
            return self.send_data(dict(error=str(exc)), 400)
        self.send_data(dict(id=key))


def main():
    JOBS.mkdir(parents=True, exist_ok=True)
    try:
        server = ThreadingHTTPServer(('127.0.0.1', PORT), Intake)
    except OSError:
        if '--no-browser' in sys.argv:
            raise
        import urllib.request
        with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/jobs', timeout=3) as reply:
            if 'engines' not in json.load(reply):
                raise
        webbrowser.open(f'http://127.0.0.1:{PORT}/')
        return
    with server:
        url = f'http://127.0.0.1:{server.server_port}/'
        print(url, flush=True)
        if '--no-browser' not in sys.argv:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
