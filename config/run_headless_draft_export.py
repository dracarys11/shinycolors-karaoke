#!/usr/bin/env python3
"""Serve a shared Review Workbench bundle and export draft subtitles headlessly.

The exporter is the workbench page's own (core.js/extension.js); this wrapper
only serves the bundle on a loopback port with HTTP Range support and runs
config/review_ui/headless_draft_export.cjs against it. No exporter logic lives here.

    python3 config/run_headless_draft_export.py --bundle <dir> --out <dir> [--prefix draft]

Exit 0 only when the page reported EXPORTED and all three artifacts exist.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'config'))
from review_ui_contract import server  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True, help='workbench bundle directory')
    parser.add_argument('--out', type=Path, required=True, help='output directory for artifacts')
    parser.add_argument('--prefix', default='draft')
    parser.add_argument('--progress', type=Path,
                        help='saved speaker_review_progress.json imported through the page before exporting')
    parser.add_argument('--timeout', type=int, default=90)
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    proc = None
    with server(bundle, 0) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            argv = ['node', str(ROOT / 'config/review_ui/headless_draft_export.cjs'),
                    str(http.server_port), str(out), args.prefix]
            if args.progress:
                argv.append(str(args.progress.resolve()))
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=args.timeout, cwd=str(ROOT))
        except subprocess.TimeoutExpired:
            print(json.dumps({'status': 'FAILED', 'error': 'headless export timed out'}),
                  file=sys.stderr)
            return 1
        finally:
            http.shutdown()
            thread.join()
    result_path = out / 'export_result.json'
    result = json.loads(result_path.read_text()) if result_path.is_file() else None
    summary = {
        'node_exit_code': proc.returncode if proc else None,
        'node_stderr': (proc.stderr or '')[-2000:] if proc else '',
        'result': result,
    }
    print(json.dumps(summary, ensure_ascii=False))
    artifacts_ok = result is not None and result.get('status') == 'EXPORTED' and \
        (out / f'{args.prefix}_progress.json').is_file() and \
        (out / f'{args.prefix}.srt').is_file() and \
        (out / f'{args.prefix}.ass').is_file()
    return 0 if proc is not None and proc.returncode == 0 and artifacts_ok else 1


if __name__ == '__main__':
    sys.exit(main())
