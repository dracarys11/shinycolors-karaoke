"""Pin Noto CJK Medium from the upstream Sans2.004 Git tree, including OFL."""
from pathlib import Path
import hashlib
import urllib.request
import tempfile

FILES = {
    'LICENSE': 'd952d62c065f3f35fb83a173496e90b21525aef3',
    'Sans/OTF/Japanese/NotoSansCJKjp-Medium.otf': '56c4d176a23b99dba743e9132763395a79994326',
    'Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Medium.otf': '00b01dff38ff8d0a345c53d64a71bfcf9ec55522',
}


def install(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name, digest in FILES.items():
        path = directory / Path(name).name
        if path.exists() and valid(path.read_bytes(), digest):
            continue
        for url in ('https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/',
                    'https://cdn.jsdelivr.net/gh/notofonts/noto-cjk@Sans2.004/'):
            try:
                with urllib.request.urlopen(url+name, timeout=60) as response:
                    data = response.read(17000000)
                if valid(data, digest):
                    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
                        out.write(data)
                    Path(out.name).replace(path)
                    break
            except OSError:
                continue
        else:
            raise OSError('字体下载或校验失败 '+name)
    return directory


def valid(data, digest):
    return hashlib.sha1(f'blob {len(data)}\0'.encode()+data).hexdigest() == digest


if __name__ == '__main__':
    import sys
    install(Path(sys.argv[1]))
