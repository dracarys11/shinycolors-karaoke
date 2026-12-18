"""Loopback-only review server with byte ranges for accurate audio seeking."""
import argparse
import functools
import re
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

class ReviewHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        prefix='/projects/m2_qa_agent_runs/Real05_human_labor_pilot_20261103/'
        if path.startswith(prefix):
            path='/'+path[len(prefix):]
        return super().translate_path(path)

    def send_head(self):
        self.byte_range=None
        path=Path(self.translate_path(self.path))
        value=self.headers.get('Range')
        if not value or not path.is_file():
            return super().send_head()
        size=path.stat().st_size
        match=re.fullmatch(r'bytes=(\d*)-(\d*)',value.strip())
        if not match or not any(match.groups()):
            self.send_error(416);return None
        left,right=match.groups()
        start=int(left) if left else max(0,size-int(right))
        end=min(size-1,int(right)) if left and right else size-1
        if start>=size or start>end:
            self.send_response(416)
            self.send_header('Content-Range',f'bytes */{size}')
            self.end_headers();return None
        stream=path.open('rb');stream.seek(start)
        self.byte_range=(start,end)
        self.send_response(206)
        self.send_header('Content-type',self.guess_type(str(path)))
        self.send_header('Content-Length',str(end-start+1))
        self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.send_header('Accept-Ranges','bytes')
        self.end_headers()
        return stream

    def end_headers(self):
        if self.path.split('?')[0].endswith('.html'):
            self.send_header('Cache-Control','no-store')
        super().end_headers()

    def copyfile(self,source,output):
        if not self.byte_range:
            return super().copyfile(source,output)
        remaining=self.byte_range[1]-self.byte_range[0]+1
        while remaining:
            data=source.read(min(65536,remaining))
            if not data:break
            output.write(data);remaining-=len(data)

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--directory',default=str(Path(__file__).resolve().parents[1]/'projects/m2_qa_agent_runs/Real05_human_labor_pilot_20261103'))
    parser.add_argument('--port',type=int,default=8766)
    args=parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    historical = {
        'projects/m2_qa_agent_runs/Real05_human_labor_pilot_20261103',
        'projects/m2_qa_agent_runs/Real05_feedback_editor_20261104',
        'projects/m2_qa_agent_runs/Real05_feedback_editor_final_20261104',
        'projects/m2_qa_agent_runs/Real05_gold_queue_20261104',
        'projects/m2_qa_agent_runs/Real05_human_action_20261104',
        'projects/real05_evidence_boundary_fix_20261105',
    }
    if Path(args.directory).resolve() not in {root / name for name in historical}:
        parser.exit(1, 'REVIEW_UI_CONTRACT_FAILED: 新审核入口须用 config/review_ui_contract.py serve 启动\n')
    ThreadingHTTPServer(('127.0.0.1',args.port),functools.partial(ReviewHandler,directory=args.directory)).serve_forever()
