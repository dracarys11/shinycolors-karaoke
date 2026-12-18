#!/usr/bin/env python3
"""ALIGN-01.1 §4: WhisperX READ-ONLY Shadow adapter.

Contract (WHISPERX_SHADOW_CONTRACT.md):
  IN : confirmed ja text, audio location + origin, coarse axis, event id,
       review status (shadow_input.json)
  OUT: shadow_alignment.json — original axis UNTOUCHED, whisperx suggestion,
       deltas, word alignments, precheck flags/verdict, model+config version

HARD RULES (enforced here, asserted in tests/test_shadow_e2e.py):
  - never writes outside the --output file (no SRT/ASS, no Gold, no HUMAN)
  - never modifies input event times; suggestions live only under `suggestion`
  - text-rejected events never reach the model
  - every output row carries status, never `accepted` semantics
  - parent events' windows are never imposed on child/跨窗口 events (coarse
    axis is taken as given from input; adapter does not derive child windows)

Usage:
  <venv-whisperx>/bin/python shadow_align.py --input shadow_input.json \
      --output shadow_alignment.json [--fake-aligner]
"""
import argparse
import json
import subprocess
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from align_common import FFMPEG  # noqa: E402
from precheck import text_precheck  # noqa: E402
from shadow_gate import evaluate as gate_evaluate  # noqa: E402

ADAPTER_VERSION = "shadow-align-v1"
MODEL_ID = "whisperx/wav2vec2-large-xlsr-53-japanese (jonatasgrosman) via whisperx.align"


def read_wav_float32(path: Path):
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == 16000
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def probe_ms(path: Path):
    out = subprocess.run(["/opt/homebrew/bin/ffprobe", "-v", "error", "-show_entries",
                          "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                         capture_output=True, text=True)
    try:
        return int(round(float(out.stdout.strip()) * 1000))
    except ValueError:
        return None


def cut_crop(event, workdir: Path) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    out = workdir / f"{event['event_id']}.wav"
    if out.exists():
        return out
    crop_local = event["crop_start_ms"] - event["audio_origin_ms"]
    dur = event["crop_end_ms"] - event["crop_start_ms"]
    subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                    "-ss", f"{crop_local / 1000:.3f}", "-t", f"{dur / 1000:.3f}",
                    "-i", event["audio_path"], "-ar", "16000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(out)], check=True)
    return out


def fake_align(audio, seg_start, seg_end, text):
    """Deterministic stand-in for contract testing (no model). Words at 20%..80% of segment."""
    n = max(1, len([c for c in text if not c.isspace()]))
    span = (seg_end - seg_start) * 0.6
    chars = 3
    words = []
    t = seg_start + (seg_end - seg_start) * 0.2
    for i in range(chars):
        words.append({"text": text[i] if i < len(text) else "x",
                      "start_s": round(t + i * span / chars, 3),
                      "end_s": round(t + (i + 1) * span / chars, 3)})
    return words, {"fake": True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--fake-aligner", action="store_true")
    args = ap.parse_args()

    inp = json.loads(Path(args.input).read_text(encoding="utf-8"))
    vad = inp.get("vad_intervals") or {}
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    workdir = out_path.parent / "shadow_work_audio"

    align_model = align_meta = None
    if not args.fake_aligner:
        import whisperx
        align_model, align_meta = whisperx.load_align_model(language_code="ja", device="cpu")

    rows = []
    t_model = 0.0
    for ev in inp["events"]:
        row = {
            "event_id": ev["event_id"],
            "source": ev.get("source"),
            "review_status": ev.get("review_status", "unknown"),
            "original_start_ms": ev["coarse_start_ms"],
            "original_end_ms": ev["coarse_end_ms"],
            "adapter_version": ADAPTER_VERSION,
            "model": "fake-aligner" if args.fake_aligner else MODEL_ID,
            "status": None,
        }
        tv, reasons = text_precheck(ev.get("ja") or "")
        row["text_precheck"] = {"verdict": tv, "reasons": reasons}
        if tv == "TEXT_REJECTED":
            row["status"] = "UNALIGNABLE"
            row["status_reasons"] = reasons + ["TEXT_SIDE"]
            rows.append(row)
            print(f"{ev['event_id']}: UNALIGNABLE (text) {reasons}")
            continue

        crop = cut_crop(ev, workdir)
        crop_ms = probe_ms(crop)
        audio = read_wav_float32(crop)
        seg_s = (ev["coarse_start_ms"] - ev["crop_start_ms"]) / 1000
        seg_e = (ev["coarse_end_ms"] - ev["crop_start_ms"]) / 1000
        t0 = time.time()
        try:
            if args.fake_aligner:
                words, info = fake_align(audio, seg_s, seg_e, ev["ja"])
            else:
                import whisperx
                res = whisperx.align([{"start": seg_s, "end": seg_e, "text": ev["ja"]}],
                                     align_model, align_meta, audio, device="cpu",
                                     return_char_alignments=True)
                chars = [c for s in res.get("segments", []) for c in (s.get("chars") or [])]
                words = [{"text": c["char"], "start_s": c.get("start"), "end_s": c.get("end"),
                          "score": c.get("score")}
                         for c in chars if c.get("char") and c.get("char") != " "]
            t_model += time.time() - t0
            row["words_crop_local"] = words
            # ALIGN-01.2 unified gate: fallback never yields a suggestion
            status, flags, sug = gate_evaluate(
                words, crop_ms, ev["coarse_start_ms"], ev["coarse_end_ms"],
                ev["crop_start_ms"], ev["crop_end_ms"],
                vad_intervals=vad.get(ev.get("source")),
                source_audio_end_ms=ev.get("source_audio_end_ms"))
            row["acoustic_flags"] = flags
            row["status"] = status
            row["status_reasons"] = flags
            if sug:
                row["suggestion"] = {
                    "start_ms": sug["start_ms"], "end_ms": sug["end_ms"],
                    "delta_start_ms": sug["start_ms"] - ev["coarse_start_ms"],
                    "delta_end_ms": sug["end_ms"] - ev["coarse_end_ms"],
                }
        except Exception as ex:  # noqa: BLE001
            row["status"] = "ERROR"
            row["status_reasons"] = [f"{type(ex).__name__}: {str(ex)[:200]}"]
        rows.append(row)
        print(f"{ev['event_id']}: {row['status']} {row.get('status_reasons', [])} d=({(row.get('suggestion') or {}).get('delta_start_ms')},{(row.get('suggestion') or {}).get('delta_end_ms')})")

    doc = {
        "schema": "align01-shadow-alignment-v1",
        "adapter_version": ADAPTER_VERSION,
        "model": "fake-aligner" if args.fake_aligner else MODEL_ID,
        "contract": "WHISPERX_SHADOW_CONTRACT.md (read-only; suggestions are candidates, never accepted)",
        "model_seconds_total": round(t_model, 2),
        "counts": {
            "n_events": len(rows),
            "accept_candidate": sum(1 for r in rows if r["status"] == "ACCEPT_CANDIDATE"),
            "needs_review": sum(1 for r in rows if r["status"] == "ALIGNMENT_NEEDS_REVIEW"),
            "window_edge_fallback": sum(1 for r in rows if r["status"] == "WINDOW_EDGE_FALLBACK"),
            "unalignable": sum(1 for r in rows if r["status"] == "UNALIGNABLE"),
            "error": sum(1 for r in rows if r["status"] == "ERROR"),
        },
        "events": rows,
    }
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=1))
    print(f"written {out_path} counts={doc['counts']}")


import numpy as np  # noqa: E402  (kept last to keep argparse import-time cheap)

if __name__ == "__main__":
    main()
