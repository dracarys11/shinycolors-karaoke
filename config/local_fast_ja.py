"""Optional offline Japanese ASR backends for run_agy_transcription --fast-ja."""
import hashlib
import json
import math
from pathlib import Path
import subprocess
import tempfile
import wave

MODELS = {
    "whisper": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "qwen": "Qwen/Qwen3-ASR-1.7B",
    "parakeet": "csukuangfj/sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8",
}


def model_dir(engine, name):
    if Path(name).is_dir():
        return Path(name).resolve()
    from huggingface_hub import snapshot_download
    patterns = {"parakeet": ["model.int8.onnx", "tokens.txt"],
                "qwen": ["*.json", "*.safetensors", "merges.txt"],
                "whisper": ["*.json", "*.txt", "model.bin"]}[engine]
    return Path(snapshot_download(name, allow_patterns=patterns))


def windows(audio, seconds):
    with wave.open(str(audio), "rb") as src:
        while src.tell() < src.getnframes():
            start = src.tell()
            pcm = src.readframes(seconds * 16000)
            yield start / 16000, src.tell() / 16000, pcm


def recognize(engine, model, audio):
    if engine == "whisper":
        from faster_whisper import WhisperModel
        session = WhisperModel(str(model), device="cpu", compute_type="int8", local_files_only=True)
        import numpy as np
        with wave.open(str(audio), "rb") as f:
            samples = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(np.float32) / 32768
        segments, _ = session.transcribe(samples, language="ja", word_timestamps=True,
                                         condition_on_previous_text=False, vad_filter=True)
        for s in segments:
            yield s.start, s.end, s.text, [dict(start=w.start, end=w.end, text=w.word)
                                         for w in s.words or []]
    elif engine == "qwen":
        import mlx.core as mx
        from mlx_qwen3_asr import Session
        session = Session(model=str(model), dtype=mx.float16)
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "chunk.wav"
            for start, end, pcm in windows(audio, 25):
                with wave.open(str(clip), "wb") as dst:
                    dst.setparams((1, 2, 16000, 0, "NONE", ""))
                    dst.writeframes(pcm)
                result = session.transcribe(str(clip), language="Japanese", context="",
                                            return_timestamps=False, diarize=False)
                yield start, end, result.text, []
    elif engine == "parakeet":
        import numpy as np
        import sherpa_onnx
        session = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
            model=str(model / "model.int8.onnx"), tokens=str(model / "tokens.txt"),
            sample_rate=16000, feature_dim=80, num_threads=4, provider="cpu")
        for start, end, pcm in windows(audio, 15):
            stream = session.create_stream()
            stream.accept_waveform(16000, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
            session.decode_stream(stream)
            yield start, end, stream.result.text, []


def run(args):
    from production_fast_draft import build
    engine, out = args.runner, args.out_dir
    name = args.model or MODELS[engine]
    if args.mode not in ("fast-ja", "ja-only"):
        raise ValueError("本地引擎只输出日文，请加 --fast-ja")
    if not math.isfinite(args.source_start):
        raise ValueError("无效的原片起点")
    if out.exists() and any(out.iterdir()):
        raise ValueError("请选择新的空输出目录，现有工作稿不会被覆盖")
    out.mkdir(parents=True, exist_ok=True)
    audio = out / "audio.wav"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-n", "-i", str(args.audio),
                    "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(audio)], check=True)
    with wave.open(str(audio), "rb") as f:
        duration = f.getnframes() / 16000
    origin = round(args.source_start * 1000)
    end_ms = origin + round(duration * 1000)
    with audio.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    info = dict(runner=engine, model=name, source_duration_seconds=duration,
                source_audio_sha256=digest, source_start_offset_seconds=args.source_start,
                precision="segment" if engine == "whisper" else "window", audio_uploaded=False)
    if args.dry_run:
        return dict(info, status="DRY_RUN_PREPARED")
    jobs, events, utterances = [], [], []
    for part, (a, b, text, words) in enumerate(recognize(engine, model_dir(engine, name), audio), 1):
        start = max(origin, origin + round(a * 1000))
        stop = min(end_ms, origin + round(b * 1000))
        if not text.strip() or stop <= start:
            continue
        jobs.append(dict(part=part, start=a, end=b))
        events.append(dict(id=f"{engine}-{part}", ja=text.strip(), zh="", start_ms=start,
                           end_ms=stop, words=words, evidence={}, must_review=True,
                           agent_decision=dict(risk="estimated", reason="本地识别，待听校")))
        utterances.append(dict(ja=text.strip(), source_part=part, source_index=0,
                               seam_status="REVIEW" if engine != "whisper" else "NONE"))
    if not events:
        raise ValueError("未识别到日语对白，请检查音轨与模型")

    def write(name, data):
        (out / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    write("manifest.json", dict(info, jobs=jobs))
    write("transcript.json", dict(utterances=utterances))
    write("review_base.json", dict(events=events, local_runner=engine, source_start_ms=origin,
                                   source_end_ms=end_ms, audio_sha256=digest, source_id=digest))
    receipt = dict(info, status="COMPLETED", processing_complete=True,
                   total_utterances=len(events), seam_audit=dict(
                       total_pending_seams=0 if engine == "whisper" else len(events)-1))
    write("summary_receipt.json", receipt)
    build(out / "review_base.json", out, None, audio, origin, end_ms, out / "run", "Local", engine)
    return dict(receipt, studio_run=str(out / "run"))
