"""Fetch only the pinned data files Studio knows how to load."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import time
import urllib.request

CATALOG = json.loads(Path(__file__).with_name('studio_models.json').read_bytes())
SOURCES = {'official': 'https://huggingface.co', 'mirror': 'https://hf-mirror.com'}
BLOCK = 8 * 1024 * 1024


def valid(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    # Small Hugging Face files use Git blob IDs instead of LFS sha256.
    h = hashlib.sha256() if len(digest) == 64 else hashlib.sha1(f'blob {size}\0'.encode())
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest() == digest


def fetch_file(path, url, size, digest, progress):
    if valid(path, size, digest):
        return
    parts = path.with_suffix(path.suffix + '.parts')
    parts.mkdir(exist_ok=True)

    def get(start):
        stop = min(start + BLOCK, size)
        piece = parts / str(start)
        if piece.exists() and piece.stat().st_size == stop - start:
            return piece
        for attempt in range(4):
            try:
                req = urllib.request.Request(url)
                if size > BLOCK:
                    req = urllib.request.Request(url + f'?part={start // BLOCK}&retry={attempt}',
                        headers={'Range': f'bytes={start}-{stop-1}'})
                with urllib.request.urlopen(req, timeout=24) as response:
                    if size > BLOCK and response.headers.get('Content-Range') != f'bytes {start}-{stop-1}/{size}':
                        raise OSError('模型服务器未返回所请求的分段')
                    data = response.read(stop - start + 1)
                if len(data) != stop - start:
                    raise OSError('下载不完整')
                piece.write_bytes(data)
                return piece
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(1 + attempt)

    temp = parts / 'assembled'
    with ThreadPoolExecutor(max_workers=4) as pool, temp.open('wb') as out:
        for piece in pool.map(get, range(0, size, BLOCK)):
            out.write(piece.read_bytes())
            progress(f'{path.name} · {out.tell()/1e6:.1f} / {size/1e6:.1f} MB')
    if not valid(temp, size, digest):
        for piece in parts.iterdir():
            if piece.name.isdigit():
                piece.unlink()
        raise ValueError(f'{path.name} 文件校验失败，请切换下载源')
    temp.replace(path)
    for piece in parts.iterdir():
        if piece.name.isdigit():
            piece.unlink()
    parts.rmdir()


def prepare(root, engine, source, progress):
    spec = CATALOG[engine]
    folder = root / engine / spec['revision']
    folder.mkdir(parents=True, exist_ok=True)
    base = f"{SOURCES[source]}/{spec['repo']}/resolve/{spec['revision']}"
    for name, (size, digest) in spec['files'].items():
        progress(f'检查 {name}')
        fetch_file(folder / name, f'{base}/{name}', size, digest, progress)
    return folder
