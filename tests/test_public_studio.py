import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'config'))
sys.path.insert(0, str(ROOT / 'examples'))
import studio_demo
from serve_editorial_delivery import Delivery
import local_fast_ja
from run_agy_transcription import main as transcribe


class PublicStudio(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'studio'
        with patch.object(sys, 'argv', ['studio_demo', str(self.root)]):
            studio_demo.main()
        self.run = self.root / 'run'
        with patch.dict(os.environ, PATH=''):
            self.service = Delivery(self.run)
        data = json.loads((self.run / 'workbench/workbench_data.json').read_bytes())
        self.progress = dict(schema='speaker-progress-v2', synthetic=False, revision=1,
                             binding=self.service.binding, rows=data['rows'])

    def test_whole_second_word_timestamps_without_node(self):
        path = self.run / 'workbench/workbench_data.json'
        data = json.loads(path.read_bytes())
        bindings = []
        with patch.dict(os.environ, PATH=''), patch('serve_editorial_delivery.validate'):
            for start in (0, 0.0):
                data['rows'][0]['words'] = [dict(start=start, end=0.54, text='今日は')]
                path.write_text(json.dumps(data), encoding='utf8')
                bindings.append(Delivery(self.run).binding)
        self.assertEqual(*bindings)

    def test_bilingual_download(self):
        rows = self.progress['rows']
        rows[0].update(zh='修改后，第一行\n第二行', speaker='A', end_ms=1004650)
        rows[1]['deleted'] = True
        rows[2]['start_ms'] = 1004500  # genuine overlap
        rows.reverse()
        self.service.save(self.progress, 0)
        result = self.service.finalize(1)
        self.assertEqual(result['cues'], 5)
        folder = self.run / 'exports' / result['edition'] / 'delivery'
        with zipfile.ZipFile(folder / 'bilingual.zip') as z:
            self.assertEqual(sorted(z.namelist()), ['draft.ass', 'draft.srt'])
            for name in z.namelist():
                self.assertEqual(z.read(name), (folder / name).read_bytes())
                content = z.read(name).decode()
                for text in ('今日はどこまで', '修改后，第一行', '第二行', '峯田茉優'):
                    self.assertIn(text, content)
                self.assertNotIn('川沿いの道', content)
            self.assertIn('00:16:44,650', z.read('draft.srt').decode())
            self.assertIn('0:16:44.65', z.read('draft.ass').decode())
            self.assertEqual(z.read('draft.ass').count(b'Dialogue: '), 5)

    def test_incomplete_or_stale_does_not_publish(self):
        self.progress['rows'][0]['zh'] = '［待翻译］'
        self.service.save(self.progress, 0)
        with self.assertRaises(FileExistsError):
            self.service.finalize(2)
        with self.assertRaises(ValueError):
            self.service.finalize(1)
        self.assertFalse((self.run / 'latest-export.txt').exists())

    def test_local_routes(self):
        import shutil
        if not shutil.which('ffmpeg'):
            self.skipTest('local ASR uses ffmpeg')
        for engine in local_fast_ja.MODELS:
            with self.subTest(engine=engine), patch.object(local_fast_ja, 'recognize',
                    return_value=[(0, 12, '一つ目の文章です。', []), (12, 24, '二つ目です。', [])]):
                out = self.root / engine
                code = transcribe(['--fast-ja', '--runner', engine, '--audio', str(self.root/'tones.wav'),
                                   '--model', str(self.root), '--out-dir', str(out), '--source-start', '10'])
                self.assertEqual(code, 0)
                data = json.loads((out/'run/workbench/workbench_data.json').read_bytes())
                self.assertEqual(data['audio_origin_ms'], 10000)
                self.assertEqual(len(data['rows']), 2)
                self.assertTrue(all(r['zh'] == '［待翻译］' for r in data['rows']))
                self.assertTrue(all('agy_audio' not in r['evidence'] for r in data['rows']))
                self.assertEqual(json.loads((out/'summary_receipt.json').read_bytes())['runner'], engine)
