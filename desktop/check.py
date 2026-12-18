"""Verify the shipping ZIP after extraction, including the native launcher."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

mac = sys.platform == 'darwin'
work = Path(sys.argv[1]).resolve()
archive, = (work/'dist').glob('*.zip')
dest = work/'unpacked'
if mac:
    subprocess.run(['ditto','-xk',archive,dest], check=True)
    app = dest/'ShinyColors Studio.app'
    subprocess.run(['codesign','--verify','--strict',app],check=True)
    exe = app/'Contents/MacOS/Studio'
else:
    shutil.unpack_archive(archive,dest)
    exe = dest/'ShinyColors Studio/ShinyColors Studio.exe'
data = work/'新项目 test'
assert not data.exists()
env = dict(os.environ, STUDIO_TEST_DIR=str(data))
env['PATH'] = '/usr/bin:/bin' if mac else str(Path(os.environ['SystemRoot'])/'System32')
p = subprocess.Popen([exe,'--no-browser'],env=env,cwd=work)
try:
    for attempt in range(45):
        assert p.poll() is None, 'launcher stopped'
        try:
            with urllib.request.urlopen('http://127.0.0.1:19491/api/jobs',timeout=2) as r:
                print(r.read(),flush=True)
                break
        except OSError as exc:
            if attempt % 10 == 0:
                print('Waiting for local server:', repr(exc),flush=True)
            time.sleep(1)
    else:
        raise RuntimeError('startup timeout')
    subprocess.run(['node','desktop/check.cjs'], check=True)
    assert list(data.glob('jobs/*/progress/speaker_review_progress.json'))
    with zipfile.ZipFile('delivery.zip') as z:
        assert sorted(z.namelist()) == ['draft.ass','draft.srt']
        for name in z.namelist():
            text = z.read(name).decode()
            assert text.index('駅まで行きましょう') < text.index('今天走多远？沿河走到车站吧。')
            assert any(f.read_bytes() == z.read(name) for f in data.glob('jobs/*/exports/*/delivery/'+name))
            print('PASS', name, 'matches saved export')
finally:
    for f in [*data.glob('server.log'), *data.glob('jobs/*/worker.log')]:
        print(f.read_text(encoding='utf8',errors='replace')[-2000:])
    if p.poll() is None:
        if mac:
            p.terminate()
        else:
            subprocess.run(['taskkill','/PID',str(p.pid),'/T','/F'])
        p.wait(timeout=15)
