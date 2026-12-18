"""Independent local ASR/VAD collection for the Batch06 v2 pilot."""
import argparse
import hashlib
import importlib.metadata
import json
import time
import wave
from dataclasses import asdict
from pathlib import Path

R = Path(__file__).resolve().parents[1]
a = argparse.ArgumentParser()
a.add_argument('engine', choices=['qwen', 'fw'])
a.add_argument('--audio', type=Path, required=True)
a.add_argument('--out', type=Path, required=True)
a.add_argument('--origin-ms', type=int, required=True)
args = a.parse_args()
engine = args.engine
AUDIO = args.audio
origin = args.origin_ms
with wave.open(str(AUDIO), 'rb') as check:
    duration = check.getnframes()/check.getframerate()
    assert (check.getnchannels(),check.getframerate(),check.getsampwidth()) == (1,16000,2)
out = args.out
out.mkdir(parents=True, exist_ok=True)
if (out / 'raw.json').exists():
    raise SystemExit('Raw output already exists; refusing automatic rerun')
started = time.perf_counter()
meta = dict(engine=engine, audio_sha256=hashlib.sha256(AUDIO.read_bytes()).hexdigest(),
            source_start_ms=origin, source_end_ms=origin+round(duration*1000), duration_s=duration,
            independent_context=True, initial_prompt=None, audio_uploaded=False)
if engine == 'qwen':
    import mlx.core as mx
    from mlx_qwen3_asr import Session
    model = R / 'projects/m2_qwen3_asr_local_2026-10-26/models/Qwen3-ASR-1.7B'
    session = Session(model=str(model), dtype=mx.float16)
    mx.eval(session.model.parameters())
    meta['model_load_seconds'] = time.perf_counter() - started
    run_start = time.perf_counter()
    def progress(e):
        with (out / 'progress.jsonl').open('a') as f:
            f.write(json.dumps(e, ensure_ascii=False, default=str) + '\n')
        if e.get('event') == 'chunk_completed':
            print(f"Qwen {e['chunk_index']}/{e['total_chunks']}", flush=True)
    result = session.transcribe(str(AUDIO), language='Japanese', context='',
                               return_chunks=True, return_timestamps=False,
                               diarize=False, on_progress=progress)
    data = asdict(result)
    meta.update(model=str(model), version=importlib.metadata.version('mlx-qwen3-asr'),
                precision='float16', inference_seconds=time.perf_counter()-run_start,
                mlx_peak_memory_bytes=mx.get_peak_memory(), timestamps='chunk_only')
else:
    import numpy as np
    import onnxruntime as ort
    ort.disable_telemetry_events()
    from faster_whisper import WhisperModel
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    model = Path.home() / '.cache/huggingface/hub/models--mobiuslabsgmbh--faster-whisper-large-v3-turbo/snapshots/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf'
    with wave.open(str(AUDIO), 'rb') as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype='<i2').astype(np.float32)/32768
    vad_start = time.perf_counter()
    vad = get_speech_timestamps(samples, VadOptions(threshold=0.5, min_speech_duration_ms=150,
                                                  min_silence_duration_ms=150, speech_pad_ms=0))
    (out / 'vad.json').write_text(json.dumps({'engine':'bundled Silero ONNX', 'threshold':0.5,
        'min_speech_duration_ms':150,'min_silence_duration_ms':150,'sample_rate':16000,
        'elapsed_seconds':time.perf_counter()-vad_start,
        'intervals':[{'start_ms':round(x['start']/16)+origin,'end_ms':round(x['end']/16)+origin} for x in vad]},indent=2))
    load_start=time.perf_counter()
    recognizer = WhisperModel(str(model), device='cpu', compute_type='float32',
                              cpu_threads=12, num_workers=1, local_files_only=True)
    meta['model_load_seconds'] = time.perf_counter()-load_start
    run_start=time.perf_counter()
    segments, info = recognizer.transcribe(samples, language='ja', task='transcribe', beam_size=5,
        word_timestamps=True, vad_filter=False, condition_on_previous_text=False, temperature=0.0)
    records=[]
    for seg in segments:
        records.append({'id':seg.id,'start':seg.start,'end':seg.end,'text':seg.text,
            'avg_logprob':seg.avg_logprob,'no_speech_prob':seg.no_speech_prob,
            'words':[{'start':w.start,'end':w.end,'text':w.word,'probability':w.probability} for w in seg.words or []]})
        print(f'FW segment {seg.id} at {seg.end:.2f}s',flush=True)
    data={'text':''.join(s['text'] for s in records),'segments':records,'language':info.language}
    meta.update(model=str(model), version=importlib.metadata.version('faster-whisper'),
        precision='float32',device='cpu',cpu_threads=12,beam_size=5,vad_filter=False,
        inference_seconds=time.perf_counter()-run_start,timestamps='word')
meta['total_seconds']=time.perf_counter()-started
(out / 'raw.json').write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
(out / 'text.txt').write_text(data['text']+'\n')
(out / 'metadata.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(meta,ensure_ascii=False,indent=2),flush=True)
