#!/usr/bin/env python3
"""Build local provisional voiceprint samples from explicitly user-identified cues.

This script never assigns names from model output. It reads the human cue-label
manifest, embeds only clean single-speaker candidates >= --min-duration, and
keeps acoustic quality / automatic assignment gated in the output metadata.
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torchaudio


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def unit(vector):
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 0:
        raise ValueError('Embedding has invalid norm')
    return (vector / norm).astype(np.float32)


def cosine(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--source-audio', type=Path, required=True)
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--model-repo', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--min-duration', type=float, default=3.0)
    args = parser.parse_args()

    sys.path.insert(0, str(args.model_repo))
    from speakerlab.models.eres2net.ERes2NetV2 import ERes2NetV2
    from speakerlab.process.processor import FBank

    manifest = json.loads(args.manifest.read_text())
    source, source_sr = torchaudio.load(str(args.source_audio))
    model = ERes2NetV2(feat_dim=80, embedding_size=192, baseWidth=26, scale=2, expansion=2)
    state = torch.load(args.checkpoint, map_location='cpu', weights_only=True)
    load = model.load_state_dict(state, strict=True)
    model.eval()
    feature = FBank(80, sample_rate=16000, mean_nor=True)
    torch.set_num_threads(2)

    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    samples = []
    vectors = {}
    t0 = time.perf_counter()
    for item in manifest['cues']:
        if item.get('use_for_prototype') is not True:
            continue
        start = float(item['start_seconds'])
        end = float(item['end_seconds'])
        duration = end - start
        if duration < args.min_duration:
            raise ValueError(f"{item['cue_id']} shorter than minimum duration")
        i0, i1 = round(start * source_sr), round(end * source_sr)
        crop = source[:, i0:i1]
        mono = crop.mean(dim=0, keepdim=True)
        if source_sr != 16000:
            mono = torchaudio.functional.resample(mono, source_sr, 16000)
        if mono.shape[1] < 16000 * args.min_duration:
            raise ValueError(f"Resampled crop too short: {item['cue_id']}")
        profile_id = item['person_id']
        sample_dir = out / 'samples' / profile_id
        sample_dir.mkdir(parents=True, exist_ok=True)
        sample_wav = sample_dir / f"cue_{item['cue_id']}.wav"
        torchaudio.save(str(sample_wav), mono, 16000, encoding='PCM_S', bits_per_sample=16)
        feat = feature(mono).unsqueeze(0)
        with torch.inference_mode():
            raw = model(feat).detach().cpu().numpy().squeeze(0)
        if raw.shape != (192,) or not np.isfinite(raw).all():
            raise ValueError(f"Invalid model output for {item['cue_id']}: {raw.shape}")
        vec = unit(raw)
        vec_path = sample_dir / f"cue_{item['cue_id']}.npy"
        np.save(vec_path, vec)
        vectors[item['cue_id']] = vec
        samples.append({
            'cue_id': item['cue_id'], 'person_id': profile_id, 'name': item['name'],
            'start_seconds': start, 'end_seconds': end, 'duration_seconds': duration,
            'identity_source': item['identity_source'], 'identity_status': 'user_identified',
            'acoustic_quality_status': 'provisional_not_formally_approved',
            'source_crop_file': str(sample_wav.relative_to(out)),
            'source_crop_sha256': sha256(sample_wav),
            'embedding_file': str(vec_path.relative_to(out)),
            'embedding_sha256': sha256(vec_path),
            'embedding_dimensions': int(vec.shape[0]),
            'embedding_norm': float(np.linalg.norm(vec)),
        })

    profiles = {}
    profile_centroids = {}
    for person_id in sorted({x['person_id'] for x in samples}):
        group = [x for x in samples if x['person_id'] == person_id]
        vecs = [vectors[x['cue_id']] for x in group]
        centroid = unit(np.mean(np.stack(vecs), axis=0))
        person_dir = out / 'profiles'
        person_dir.mkdir(exist_ok=True)
        profile_file = person_dir / f'{person_id}_prototype.npy'
        np.save(profile_file, centroid)
        profile_centroids[person_id] = centroid
        profiles[person_id] = {
            'name': group[0]['name'], 'sample_count': len(group),
            'samples': [x['cue_id'] for x in group],
            'prototype_file': str(profile_file.relative_to(out)),
            'prototype_sha256': sha256(profile_file),
            'status': 'provisional_human_labeled_voiceprint_for_comparison_only',
            'automatic_name_assignment': False,
        }

    # Leave-one-cue-out identity check against the other user-labeled profiles.
    loo = []
    for sample in samples:
        pid = sample['person_id']
        own = [vectors[x['cue_id']] for x in samples if x['person_id'] == pid and x['cue_id'] != sample['cue_id']]
        own_centroid = unit(np.mean(np.stack(own), axis=0))
        own_score = cosine(vectors[sample['cue_id']], own_centroid)
        other_scores = {other_id: cosine(vectors[sample['cue_id']], c)
                        for other_id, c in profile_centroids.items() if other_id != pid}
        # Profile centroids used for comparators exclude their own queried sample; only own profile needs loo.
        best_other_id = max(other_scores, key=other_scores.get)
        predicted = pid if own_score > other_scores[best_other_id] else best_other_id
        loo.append({'cue_id': sample['cue_id'], 'person_id': pid, 'own_profile_cosine': own_score,
                    'best_other_person_id': best_other_id,
                    'best_other_cosine': other_scores[best_other_id],
                    'margin': own_score - other_scores[best_other_id],
                    'top1_correct': predicted == pid})

    same_scores, diff_scores = [], []
    for i, a in enumerate(samples):
        for b in samples[i+1:]:
            score = cosine(vectors[a['cue_id']], vectors[b['cue_id']])
            (same_scores if a['person_id'] == b['person_id'] else diff_scores).append(score)
    auc = sum(1 if a > b else 0.5 if a == b else 0 for a in same_scores for b in diff_scores) / (len(same_scores)*len(diff_scores))
    result = {
        'run_id': 'human_labeled_voiceprints_2026-10-23',
        'scope': 'User-identified cue samples; local-only provisional known-voice comparison pool.',
        'source_audio': str(args.source_audio),
        'source_sample_rate_hz': source_sr,
        'model': {
            'model_id': 'iic/speech_eres2netv2_sv_zh-cn_16k-common',
            'revision': 'v1.0.1', 'checkpoint_sha256': sha256(args.checkpoint),
            'strict_load': True, 'missing_keys': len(load.missing_keys), 'unexpected_keys': len(load.unexpected_keys),
            'embedding_dimensions': 192, 'feature_extraction': 'FBank(80, 16000, mean_nor=True); unit L2-normalized saved samples',
            'device': 'cpu',
        },
        'selection_rule': f"Only user-identified single-speaker cues at least {args.min_duration:.1f} seconds; mixed/overlapped and shorter cues remain in the identity-label manifest but are excluded from prototypes.",
        'sample_count': len(samples), 'samples': samples, 'profiles': profiles,
        'leave_one_cue_out': {'correct': sum(x['top1_correct'] for x in loo), 'total': len(loo), 'results': loo},
        'pairwise_cosine': {
            'same_person_pairs': len(same_scores), 'different_person_pairs': len(diff_scores),
            'same_mean': float(np.mean(same_scores)), 'same_range': [float(min(same_scores)),float(max(same_scores))],
            'different_mean': float(np.mean(diff_scores)), 'different_range': [float(min(diff_scores)),float(max(diff_scores))],
            'descriptive_pairwise_auc': float(auc),
            'threshold_calibrated': False,
        },
        'runtime_seconds': time.perf_counter()-t0,
        'limitations': [
            'User identity labels do not by themselves prove each crop is acoustically pure; every profile remains provisional.',
            'Some cues are short, contain overlap, or have intervening speakers and are deliberately excluded from prototypes.',
            'This small Japanese event sample does not calibrate a production threshold.',
            'Model scores are comparison evidence only; automatic name assignment remains disabled.',
        ],
    }
    (out/'voiceprint_benchmark.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    (out/'manifest_source.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'sample_count':len(samples),'profiles':{k:v['sample_count'] for k,v in profiles.items()},
                      'loo':result['leave_one_cue_out']['correct'],'loo_total':len(loo),
                      'same_pairs':len(same_scores),'different_pairs':len(diff_scores),'auc':auc,
                      'top1_details':loo},ensure_ascii=False,indent=2))

if __name__ == '__main__':
    main()
