"""Tests for parameterized Fast-to-HQ speaker pass."""
import json
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "config") not in sys.path:
    sys.path.insert(0, str(ROOT / "config"))

import hq_speaker_pass as hq


class TestHqMedia(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        homebrew = Path("/opt/homebrew/opt/ffmpeg-full/bin")
        ffmpeg = str(homebrew / "ffmpeg") if (homebrew / "ffmpeg").is_file() else shutil.which("ffmpeg")
        ffprobe = str(homebrew / "ffprobe") if (homebrew / "ffprobe").is_file() else shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            raise unittest.SkipTest("FFmpeg and ffprobe required")
        cls.python = sys.executable
        if not (find_spec("numpy") and find_spec("scipy")):
            runtime = ROOT / "tools/audio-runtime/bin/python"
            if not runtime.is_file():
                raise unittest.SkipTest("HQ media verification requires the project's NumPy/SciPy runtime")
            cls.python = str(runtime)

        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        cls.out = cls.folder / "out"
        source = cls.folder / "source.mkv"
        subprocess.run([
            ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=30",
            "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.15:seed=42:r=48000",
            "-t", "8", "-c:v", "libx264", "-c:a", "pcm_s16le", str(source),
        ], check=True)
        cues = cls.folder / "cues.json"
        cues.write_text(json.dumps([
            dict(id="A", start_ms=1100, end_ms=1800, ja="声", zh="声音", speaker="巡"),
            dict(id="B", start_ms=5100, end_ms=5800, ja="次", zh="下一段", speaker="巡"),
        ], ensure_ascii=False))
        styles = cls.folder / "base.ass"
        styles.write_text("Style: 巡,Arial,20,&H00FFFFFF,0,&H00000000\n")
        cls.manifest = {
            "ffmpeg": ffmpeg, "ffprobe": ffprobe, "source_video": str(source), "old_ass": str(styles),
            "output_dir": str(cls.out), "evidence_dir": str(cls.folder / "evidence"),
            "video_filename": "full.mp4", "cast": {"A": "巡"}, "fast_cues": [str(cues)],
            "ranges": [
                dict(source_start_ms=1000, source_end_ms=3000, watch_start_ms=0),
                dict(source_start_ms=5000, source_end_ms=7000, watch_start_ms=2000),
            ],
        }
        cls.cli("build")
        cls.cli("render")

    @classmethod
    def cli(cls, command, *options, changes=None, check=True):
        manifest_file = cls.folder / "manifest.json"
        manifest_file.write_text(json.dumps({**cls.manifest, **(changes or {})}, ensure_ascii=False))
        return subprocess.run([
            cls.python, "-B", str(ROOT / "config/hq_speaker_pass.py"), command,
            "--manifest", str(manifest_file), "--root", str(ROOT), *options,
        ], check=check, capture_output=True, text=True)

    def test_valid_media_uses_each_source_clock(self):
        result = json.loads(self.cli("verify").stdout)
        self.assertTrue(result["media_checked"])
        self.assertEqual(result["expected_duration_s"], 4)
        self.assertEqual(result["decoded_video_frames"], 120)
        samples = result["audio_alignment"]
        self.assertEqual([round(p["source_s"] - p["watch_s"]) for p in samples], [1, 1, 1, 3, 3, 3])

    def test_smoke_success_and_failures_preserve_both_outputs(self):
        full = self.out / "full.mp4"
        before = full.read_bytes()
        rendered = json.loads(self.cli("render", "--smoke-seconds", ".6").stdout)
        smoke = self.out / "full.smoke.mp4"
        self.assertEqual(Path(rendered["rendered"]), smoke)
        self.assertEqual(before, full.read_bytes())
        sample = smoke.read_bytes()
        reject = self.cli("verify", changes={"video_filename": smoke.name}, check=False)
        self.assertNotEqual(reject.returncode, 0)
        self.assertIn("duration", reject.stderr)
        for options in (["--smoke-seconds", ".6"], []):
            with self.subTest(options=options):
                failure = self.cli("render", *options, changes={"source_video": "missing.mkv"}, check=False)
                self.assertNotEqual(failure.returncode, 0)
                self.assertEqual(before, full.read_bytes())
                self.assertEqual(sample, smoke.read_bytes())
                self.assertFalse(list(self.out.glob(".hq-render-*")))
        ranges = [dict(source_start_ms=7500, source_end_ms=10500, watch_start_ms=0)]
        short_source = self.cli("render", changes={"ranges": ranges}, check=False)
        self.assertNotEqual(short_source.returncode, 0)
        self.assertIn("duration", short_source.stderr)
        self.assertEqual(before, full.read_bytes())

    def test_delivery_readback_is_bound_to_the_reviewed_files(self):
        with tempfile.TemporaryDirectory(dir=self.folder) as scratch:
            work = Path(scratch)
            review_options = ("--evidence-dir", str(work / "evidence"))
            evidence = work / "evidence"
            shutil.copytree(self.manifest["evidence_dir"], evidence)
            output = work / "output"
            shutil.copytree(self.out, output)
            verify_options = ("--output-dir", str(output), *review_options)
            missing_review = self.cli("verify", "--reviewed", *verify_options, check=False)
            self.assertNotEqual(missing_review.returncode, 0)

            sampled = json.loads(self.cli("review", "--at", ".35", "--at", "2.35", *verify_options).stdout)
            self.assertEqual([point["watch_s"] for point in sampled["frames"]], [.35, 2.35])
            self.assertTrue(all(Path(point["png"]).is_file() for point in sampled["frames"]))

            mp4 = output / "full.mp4"
            original = mp4.read_bytes()
            remux = work / "different.mp4"
            subprocess.run([
                self.manifest["ffmpeg"], "-nostdin", "-v", "error", "-i", str(mp4),
                "-map", "0", "-c", "copy", "-metadata", "comment=delivery test", str(remux),
            ], check=True)
            shutil.copyfile(remux, mp4)
            rejected = self.cli("verify", "--reviewed", *verify_options, check=False)
            self.assertIn("differ from the sampled version", rejected.stderr)
            receipt = evidence / hq.ACCEPTANCE_RECEIPT
            self.assertFalse(receipt.exists())
            mp4.write_bytes(original)

            verified = json.loads(self.cli("verify", "--reviewed", *verify_options).stdout)
            self.assertTrue(verified["media_checked"])
            self.assertEqual(Path(verified["acceptance_receipt"]), receipt.resolve())
            accepted = receipt.read_bytes()
            self.assertEqual(set(json.loads(accepted)["files"]), {"mp4", "watch_ass", "source_ass"})

            delivered = work / "delivered"
            shutil.copytree(output, delivered)
            args = (*verify_options, "--delivery-dir", str(delivered))
            self.assertEqual(json.loads(self.cli("readback", *args).stdout)["status"], "matched")

            for role, name, altered in (
                ("mp4", "full.mp4", remux.read_bytes()),
                ("watch_ass", hq.WATCH_ASS, b"incorrect subtitles"),
                ("source_ass", hq.SOURCE_ASS, None),
            ):
                with self.subTest(role=role):
                    target = delivered / name
                    if altered is None:
                        target.unlink()
                    else:
                        target.write_bytes(altered)
                    failed = self.cli("readback", *args, check=False)
                    result = json.loads(failed.stdout)
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertEqual(result["status"], "mismatch")
                    self.assertEqual([k for k, v in result["files"].items() if not v["matches"]], [role])
                    self.assertEqual(json.loads((evidence / hq.READBACK_RECEIPT).read_text()), result)
                    self.assertEqual(receipt.read_bytes(), accepted)
                    shutil.copyfile(output / name, target)

    def test_truncation_with_valid_header_is_rejected(self):
        full = (self.out / "full.mp4").read_bytes()
        broken = self.out / "truncated.mp4"
        broken.write_bytes(full[:len(full) * 3 // 4])
        probe = subprocess.check_output([
            self.manifest["ffprobe"], "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(broken),
        ], text=True)
        self.assertAlmostEqual(float(probe), 4, delta=.050)
        rejected = self.cli("verify", changes={"video_filename": broken.name}, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertRegex(rejected.stderr, "Incomplete decode|CalledProcessError")

    def test_wrong_audio_in_second_cut_is_rejected(self):
        first, second = self.manifest["ranges"]
        repeated = {**first, "watch_start_ms": second["watch_start_ms"]}
        name = "wrong-source.mp4"
        self.cli("render", changes={"ranges": [first, repeated], "video_filename": name})
        rejected = self.cli("verify", changes={"video_filename": name}, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Audio alignment failed at watch 2.", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
