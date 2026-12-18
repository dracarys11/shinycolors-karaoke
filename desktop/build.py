"""Build a portable app with an isolated python-build-standalone distribution."""
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys

mac = sys.platform == 'darwin'
assert (mac and platform.machine() == 'arm64') or sys.platform == 'win32'
work = Path(sys.argv[1]).resolve()
release = work / 'dist'
release.mkdir(exist_ok=True, parents=True)
app = work / ('ShinyColors Studio.app' if mac else 'ShinyColors Studio')
root = app / 'Contents' if mac else app
assets = root / 'Resources'
uv = str(work/'build/bin/uv') if (work/'build/bin/uv').exists() else 'uv'


def run(*cmd):
    subprocess.run(cmd, check=True)


if not (work/'python').exists():
    run(uv, 'python', 'install', '3.13', '--install-dir', work/'python', '--no-bin')
runtime = next((work/'python').glob('cpython-3.13.*-*'))
python = runtime / ('bin/python3.13' if mac else 'python.exe')
packages = work/'packages'
if not packages.exists():
    specs = ['studio', 'whisper', 'parakeet'] + (['qwen'] if mac else [])
    run(uv, 'pip', 'install', '--python', python, '--target', packages, '--link-mode', 'copy',
        '--only-binary', ':all:', 'certifi', *[a for s in specs for a in ('-r', f'requirements/{s}.txt')])
if not app.exists():
    shutil.copytree(runtime, assets/'runtime', symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
    site = assets/'runtime'/('lib/python3.13' if mac else 'Lib')/'site-packages'
    for p in packages.iterdir():
        if p.name in ('bin', 'Scripts', '__pycache__') or p.name.startswith('.'):
            continue
        if p.is_dir():
            shutil.copytree(p, site/p.name, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copy2(p, site/p.name)

# Only files already tracked by the public repository may enter the app.
files = subprocess.check_output(['git','ls-files','-z','config','tests/export_roundtrip_check.py',
                                 'projects','Apache-2.0.txt']).decode().split('\0')
for name in filter(None, files):
    dest = assets/name
    dest.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(name, dest)
run(sys.executable, 'config/studio_fonts.py', assets/'fonts')
if mac:
    binary = root/'MacOS/Studio'
    binary.parent.mkdir(exist_ok=True)
    run('swiftc', '-O', 'desktop/Studio.swift', '-o', binary)
    (root/'Info.plist').write_bytes(plistlib.dumps(dict(
        CFBundleExecutable='Studio', CFBundleName='ShinyColors Studio', CFBundlePackageType='APPL',
        CFBundleIdentifier='io.github.dracarys11.shinycolors-studio',
        CFBundleShortVersionString='1.1.0', CFBundleVersion='2', NSHighResolutionCapable=True)))
    run('codesign', '--force', '--sign', '-', app)
    run('codesign', '--verify', '--strict', app)
    run('ditto','-c','-k','--keepParent',app,release/'ShinyColors-Studio-macOS-arm64.zip')
else:
    compiler = Path(os.environ['WINDIR'])/'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    run(compiler, '/target:winexe','/platform:x64','/r:System.Windows.Forms.dll','/r:System.Drawing.dll',
        '/out:'+str(root/'ShinyColors Studio.exe'), Path('desktop/Studio.cs').resolve())
    shutil.make_archive(str(release/'ShinyColors-Studio-Windows-x64'), 'zip', work, app.name)
