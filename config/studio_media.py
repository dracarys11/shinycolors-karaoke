"""Local-only voice comparison and hard-sub rendering in the Studio runtime."""
import json
from pathlib import Path
import subprocess
import sys
import wave

import av
import imageio_ffmpeg

FORMATS = 'mov,matroska,webm,avi,mpeg,mpegts,mp3,wav,flac,aac,ogg,aiff,asf,flv,ac3,amr,ape,wv,caf,opus'


def source(path):
    return [imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-loglevel', 'error',
            '-protocol_whitelist', 'file', '-format_whitelist', FORMATS, '-i', str(path)]


def has_video(path):
    with av.open(str(path), options={'protocol_whitelist':'file','format_whitelist':FORMATS}) as container:
        return any(not (int(stream.disposition) & 0x400) for stream in container.streams.video)


def burn(folder):
    from studio_fonts import install
    import shutil
    fonts = Path(__file__).resolve().parents[1]/'fonts'
    if not fonts.is_dir():
        fonts = install(folder.parents[4]/'fonts')
    temp = folder/'rendering.mp4'
    try:
        shutil.copytree(fonts, folder/'fonts')
        # libass sees a fixed relative path, never a user-supplied filter expression.
        command = source(folder.parents[2]/'video.source') + [
            '-map','0:V:0','-map','0:a:0','-vf','pad=ceil(iw/2)*2:ceil(ih/2)*2,ass=draft.ass:fontsdir=fonts',
            '-c:v','libx264','-preset','veryfast','-crf','18','-pix_fmt','yuv420p',
            '-c:a','aac','-b:a','192k','-map_metadata','-1','-movflags','+faststart',
            '-progress','progress.txt','rendering.mp4']
        subprocess.run(command, cwd=folder, check=True)
        with av.open(str(temp)) as result:
            if not result.streams.video or not result.streams.audio or not next(result.decode(video=0), None):
                raise ValueError('未生成有效视频或音轨')
        temp.replace(folder/'bilingual.mp4')
    finally:
        temp.unlink(missing_ok=True)
        shutil.rmtree(folder/'fonts', ignore_errors=True)


def voice(job, model):
    import numpy as np
    import sherpa_onnx

    # The native ONNX reader may not understand a Unicode Windows profile path.
    import os
    os.chdir(model)
    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=next(Path('.').glob('*.onnx')).name, num_threads=2, provider='cpu')
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)

    def embed(raw, minimum):
        pcm = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768
        if len(pcm) < minimum * 16000 or np.sqrt(np.mean(pcm**2)) < 0.001:
            return None
        stream = extractor.create_stream()
        stream.accept_waveform(16000, pcm)
        stream.input_finished()
        if not extractor.is_ready(stream):
            return None
        vec = np.array(extractor.compute(stream))
        norm = np.linalg.norm(vec)
        if np.isfinite(norm) and norm > 0:
            return vec / norm

    refs = {}
    for key in 'ABC':
        path = job/('ref-'+key)
        if path.exists():
            raw = subprocess.check_output(source(path) + [
                '-map','0:a:0','-vn','-t','30','-ar','16000','-ac','1','-f','s16le','pipe:1'])
            ref = embed(raw, 3)
            if ref is None:
                raise ValueError(key+' 的参考音频过短或无声，请提供至少 3 秒单人语音')
            refs[key] = ref
    if not refs:
        raise ValueError('未提供声纹样本')
    scores = {}
    with wave.open(str(job/'workbench/review_audio.wav'), 'rb') as audio:
        for row in json.loads((job/'transcript.json').read_bytes())['events']:
            start, end = row['start_ms'], row['end_ms']
            audio.setpos(start * 16)
            vec = embed(audio.readframes(min(end-start,30000)*16), 1.5)
            if vec is None:
                continue
            values = {key:round(float(vec @ ref), 3) for key,ref in refs.items()}
            scores[row['id']] = dict(start=start, end=end, values=values)
    (job/'voice.json').write_text(json.dumps(scores), encoding='utf8')


if __name__ == '__main__':
    if sys.argv[1] == 'burn':
        burn(Path(sys.argv[2]).resolve())
    elif sys.argv[1] == 'voice':
        voice(Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve())
