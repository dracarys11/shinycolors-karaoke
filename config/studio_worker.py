"""Media processing in Studio's isolated runtime. Only file paths cross process boundaries."""
import json
from pathlib import Path
import subprocess
import sys
import wave

from local_fast_ja import recognize
from review_ui_contract import render_working_base


def translate(texts, model):
    import ctranslate2
    import sentencepiece
    from opencc import OpenCC

    # SentencePiece's native Windows file loader cannot open some Unicode profiles.
    encoder = sentencepiece.SentencePieceProcessor(model_proto=(model / 'source.spm').read_bytes())
    decoder = sentencepiece.SentencePieceProcessor(model_proto=(model / 'target.spm').read_bytes())
    translator = ctranslate2.Translator(str(model), device='cpu', compute_type='int8')
    converter = OpenCC('t2s')
    for start in range(0, len(texts), 16):
        batch = texts[start:start+16]
        tokens = [encoder.encode(t, out_type=str) + ['</s>'] for t in batch]
        if any(len(seq) > 512 for seq in tokens):
            raise ValueError('单句过长，请先拆分后翻译')
        results = translator.translate_batch(tokens, beam_size=4, no_repeat_ngram_size=4, max_decoding_length=512)
        for result in results:
            yield converter.convert(decoder.decode(result.hypotheses[0])).strip()
        print(f'日译中 · {start+len(batch)} / {len(texts)} 句', flush=True)


def process(job, engine, model, translation):
    import imageio_ffmpeg
    audio = job / 'audio.wav'
    print('提取音轨 · 16 kHz 单声道', flush=True)
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-loglevel', 'error',
                    '-protocol_whitelist', 'file', '-format_whitelist',
                    'mov,matroska,webm,avi,mpeg,mpegts,mp3,wav,flac,aac,ogg,aiff,asf,flv,ac3,amr,ape,wv,caf,flac,opus',
                    '-i', str(job/'input'), '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000',
                    '-c:a', 'pcm_s16le', str(audio)], check=True)
    (job/'input').unlink()
    with wave.open(str(audio), 'rb') as wav:
        duration = round(wav.getnframes() / 16)
    print('加载日语转写模型', flush=True)
    events = []
    for a, b, text, words in recognize('whisper' if engine == 'tiny' else engine, model, audio):
        start, end = max(0, round(a*1000)), min(duration, round(b*1000))
        if not text.strip() or end <= start:
            continue
        events.append(dict(id=f'local-{len(events)+1:04d}', start_ms=start, end_ms=end,
                           ja=text.strip(), zh='', source=engine, words=words,
                           evidence={'fw': text.strip()} if engine in ('tiny', 'whisper') else {},
                           acceptance='Candidate', notes='本地转写 · 待听校'))
        print(f'转写中 · {end/1000:.1f} / {duration/1000:.1f} 秒', flush=True)
    if not events:
        raise ValueError('未识别到对白，请检查首条音轨或更换模型')
    base = dict(events=events, source_start_ms=0, source_end_ms=duration, local_runner=engine)
    (job/'transcript.json').write_text(json.dumps(base, ensure_ascii=False), encoding='utf8')
    if translation:
        print('载入本地日译中模型', flush=True)
        for row, zh in zip(events, translate([e['ja'] for e in events], translation), strict=True):
            row['zh'] = zh
    print('生成波形和听校工作台', flush=True)
    render_working_base(base, job/'workbench', audio)
    audio.unlink()


if __name__ == '__main__' and sys.argv[1] == '--translate':
    print(next(translate([sys.stdin.read()], Path(sys.argv[2]))))
elif __name__ == '__main__':
    _, folder, engine, model, translation = sys.argv
    process(Path(folder), engine, Path(model), Path(translation) if translation else None)
