import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'config'))
import studio_models as models


class StudioModels(unittest.TestCase):
    def test_resume_verify_and_reuse(self):
        data = b'abcdefgh'
        digest = hashlib.sha256(data).hexdigest()

        def response(request, timeout):
            self.assertEqual(request.get_header('Range'), 'bytes=4-7')
            reply = io.BytesIO(data[4:])
            reply.headers = {'Content-Range': 'bytes 4-7/8'}
            return reply

        with tempfile.TemporaryDirectory() as folder, patch.object(models, 'BLOCK', 4):
            path = Path(folder) / 'model.bin'
            parts = Path(folder) / 'model.bin.parts'
            parts.mkdir()
            (parts / '0').write_bytes(data[:4])
            with patch('urllib.request.urlopen', side_effect=response) as get:
                for _ in range(2):
                    models.fetch_file(path, 'https://example.invalid/model', 8, digest, lambda _: None)
                get.assert_called_once()
            self.assertEqual(path.read_bytes(), data)
            self.assertFalse(parts.exists())

    def test_bad_model_never_installed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'model.bin'
            with patch('urllib.request.urlopen', return_value=io.BytesIO(b'bad')):
                with self.assertRaises(ValueError):
                    models.fetch_file(path, 'https://example.invalid/model', 3, '0'*64, lambda _: None)
            self.assertFalse(path.exists())

    def test_git_blob(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_bytes(b'{}')
            self.assertTrue(models.valid(path, 2, hashlib.sha1(b'blob 2\0{}').hexdigest()))
