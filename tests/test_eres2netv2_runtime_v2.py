"""Regression: the corrected local ERes2NetV2 (eres2netv2_runtime_v2) must reproduce
the official ModelScope implementation's outputs on golden seeded inputs, and the old
v1 runtime must NOT (guards against reintroducing the scale-branch carry bug).

Golden vectors were generated from the official ModelScope pipeline with checkpoint
pretrained_eres2netv2.ckpt (sha256 0eb4057106b2...bb963c). Skips when the checkpoint
or golden fixture is unavailable so other environments still run the suite.
"""
import sys
import unittest
from pathlib import Path

import numpy as np
import torch

ROOT = Path(__file__).resolve().parents[1]
CKPT = Path.home() / ('.cache/modelscope/hub/models/iic/speech_eres2netv2_sv_zh-cn_16k-common/pretrained_eres2netv2.ckpt')
GOLDEN = ROOT / 'tests/fixtures/eres2netv2_official_golden.npz'


def _load(module, class_name):
    model = getattr(module, class_name)(feat_dim=80, embedding_size=192,
                                        baseWidth=26, scale=2, expansion=2)
    model.load_state_dict(torch.load(CKPT, map_location='cpu', weights_only=True), strict=True)
    model.eval()
    return model


@unittest.skipUnless(CKPT.exists() and GOLDEN.exists(), 'checkpoint or golden fixture unavailable')
class TestERes2NetV2RuntimeV2(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / 'config'))
        import eres2netv2_runtime_v2 as v2mod
        import patch11_eres2net_runtime as v1mod
        cls.v2 = _load(v2mod, 'ERes2NetV2')
        cls.v1 = _load(v1mod, 'ERes2NetV2')
        cls.golden = np.load(GOLDEN)

    def test_v2_matches_official_golden(self):
        for i in (0, 1):
            feat = torch.from_numpy(self.golden[f'input_{i}']).float()
            with torch.inference_mode():
                out = self.v2(feat).detach().cpu().numpy().reshape(-1)
            ref = self.golden[f'golden_{i}']
            self.assertEqual(out.shape, ref.shape)
            self.assertLess(float(np.abs(out - ref).max()), 1e-2,
                            f'input_{i} max abs {float(np.abs(out - ref).max())}')
            cos = float(out @ ref / (np.linalg.norm(out) * np.linalg.norm(ref)))
            self.assertGreater(cos, 0.999999, f'input_{i} cosine {cos}')

    def test_v1_differs_from_official_golden(self):
        """Documents the historical bug: v1 must NOT match official outputs. If this
        ever fails (v1 now matches), either v1 was fixed — merge it with v2 — or the
        golden/regression data drifted; both need manual attention."""
        feat = torch.from_numpy(self.golden['input_0']).float()
        with torch.inference_mode():
            out = self.v1(feat).detach().cpu().numpy().reshape(-1)
        ref = self.golden['golden_0']
        cos = float(out @ ref / (np.linalg.norm(out) * np.linalg.norm(ref)))
        self.assertLess(cos, 0.9, f'v1 unexpectedly matches official (cosine {cos})')


if __name__ == '__main__':
    unittest.main()
