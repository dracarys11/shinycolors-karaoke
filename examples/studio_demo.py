"""Build an offline Studio run with original bilingual examples and synthetic tones."""
import argparse
import json
import math
import struct
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_production_fast_draft import make_fast_ja_dir, sample_base, pfd

LINES = [
    ("今日はどこまで歩きましょうか。", "今天我们走到哪儿呢？"),
    ("川沿いの道を通って、駅まで行こう。", "沿着河边那条路，一直走到车站吧。"),
    ("あ、向こうに小さな橋が見えるよ。", "看，那边有座小桥。"),
    ("この前来たときは、まだ工事中だったよね。", "上次来的时候，这里还在施工吧。"),
    ("うん。ちょっと渡ってみようか。", "嗯。要不要过去看看？"),
    ("橋の上から、電車が見える！", "站在桥上能看到火车！"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New local demo directory")
    d = parser.parse_args().directory.resolve()
    d.mkdir(parents=True, exist_ok=False)
    base = sample_base()
    base.update(batch="Studio Demo", run_id="riverside")
    base["events"] = [
        dict(base["events"][0], id=f"demo-{i+1:02}", ja=ja, zh=zh,
             start_ms=1000400 + i*4000, end_ms=1003600 + i*4000)
        for i, (ja, zh) in enumerate(LINES)
    ]
    src = d / "review_base.json"
    src.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    fast = make_fast_ja_dir(d, [(ja, 0) for ja, _ in LINES], [(0, 24)])
    # Reuse the test schema only. No ASR provider was contacted.
    (fast / "summary_receipt.json").write_text(json.dumps(dict(
        model="synthetic-demo", status="COMPLETED", total_utterances=len(LINES),
        seam_audit=dict(total_pending_seams=0, total_dropped_duplicates=0))))
    audio = d / "tones.wav"
    with wave.open(str(audio), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        samples = bytearray()
        for n in range(24 * 16000):
            t = n / 16000
            x = t % 4 - .4
            envelope = math.sin(math.pi * x / 3.2)**2 if 0 < x < 3.2 else 0
            level = envelope * (.15 + .85 * math.sin(11*t + math.sin(5*t))**2)
            tone = math.sin(2 * math.pi * (262, 330, 392)[int(t // 4) % 3] * t)
            samples.extend(struct.pack("<h", round(5500 * tone * level)))
        w.writeframes(samples)
    pfd.build(src, fast, None, audio, 1000000, 1024000, d / "run", "Studio Demo", "riverside")
    print(d / "run")


if __name__ == "__main__":
    main()
