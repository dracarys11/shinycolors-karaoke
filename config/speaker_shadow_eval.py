"""Shadow Evaluation — multi-track speaker comparison on identical audio units.

Usage:
    python config/speaker_shadow_eval.py --speaker-shadow-eval \
        --config projects/speaker_shadow_eval_20261108/speaker_shadow_config.json \
        --out    projects/speaker_shadow_eval_20261108/run_01

Sequential inference, shared caches, independent per-track results. Research only:
never writes to HUMAN/Gold/Memory/production S0, and never merges tracks into labels.
"""
import argparse
import csv
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'config'))
# SID_VALID_01: shared scoring semantics (single source of truth, brute-force verified
# in SID_ROBUST_01).  Imported lazily where needed to keep the historical path unchanged.
SID_SCORING_DIR = ROOT / 'projects/sid_robustness_20261108'
torch_threads = 2
import torch  # noqa: E402
torch.set_num_threads(torch_threads)

PEOPLE = ('A', 'B', 'C')


def read(p):
    return json.loads(Path(p).read_text())


def write(p, obj):
    Path(p).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n')


def resolve(rel):
    rel = str(rel)
    repo = str(ROOT)
    if rel.startswith('<REPO>/'):
        return Path(rel.replace('<REPO>/', repo + '/', 1))
    if rel.startswith('<HOME>/'):
        return Path(rel.replace('<HOME>/', str(Path.home()) + '/', 1))
    return Path(rel)


def unit(v):
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    return v / np.linalg.norm(v)


def fbank_embed(pcm, model):
    import torchaudio
    wav = torch.from_numpy(np.asarray(pcm, dtype=np.float32)).float().unsqueeze(0)
    feat = torchaudio.compliance.kaldi.fbank(wav, num_mel_bins=80, sample_frequency=16000, dither=0)
    feat = feat - feat.mean(dim=0, keepdim=True)
    with torch.inference_mode():
        return unit(model(feat.unsqueeze(0)).detach().cpu().numpy().reshape(-1))


def unit_pcm(u):
    src = resolve(u['source_rel'])
    with sf.SoundFile(src) as f:
        a, b = u['crop_ms']
        f0, f1 = round((a - u['origin_ms']) / 1000 * f.samplerate), round((b - u['origin_ms']) / 1000 * f.samplerate)
        f.seek(max(0, f0))
        pcm = f.read(f1 - max(0, f0), dtype='float32', always_2d=True)
    pcm = pcm.mean(axis=1)
    if f.samplerate != 16000:
        from math import gcd
        from scipy.signal import resample_poly
        g = gcd(f.samplerate, 16000)
        pcm = resample_poly(pcm, 16000 // g, f.samplerate // g).astype(np.float32)
    return np.asarray(pcm, dtype=np.float32)


def calibrate(rows):
    rules = {}
    for p in PEOPLE:
        pos = [r for r in rows if r['top1'] == p and r['truth'] == p]
        preds = [r for r in rows if r['top1'] == p]
        options = []
        for s in {r['score'] for r in pos}:
            for m in {r['margin'] for r in pos}:
                sel = [r for r in preds if r['score'] >= s and r['margin'] >= m]
                if len(sel) >= 2 and all(r['truth'] == p for r in sel):
                    options.append((len(sel), s, m))
        rules[p] = (dict(enabled=True, score_min=max(options)[1], margin_min=max(options)[2],
                         calibration_true_accepts=max(options)[0]) if options
                    else dict(enabled=False, reason='insufficient calibration'))
    return rules


def macro_recall(per_person):
    rs = [v['recall'] for v in per_person.values() if v['recall'] is not None]
    return round(float(np.mean(rs)), 4) if rs else None


def validate_frozen_decision_contract(cfg, config_path):
    """Fail closed for versioned baselines while preserving historical configs."""
    if cfg.get('schema_version') != 'speaker-shadow-eval/v2':
        if cfg.get('purpose') == 'day1_three_hour_speaker_baseline':
            raise ValueError('Day1 baseline requires schema_version speaker-shadow-eval/v2')
        return None

    contract = cfg.get('decision_contract')
    required = {'thresholds_file', 'thresholds_sha256', 'threshold_version', 'precision_digits'}
    if not isinstance(contract, dict) or not required.issubset(contract):
        raise ValueError('v2 decision_contract is incomplete')
    if contract['precision_digits'] != 6:
        raise ValueError('v2 decisions require six-decimal exported score precision')

    threshold_path = (Path(config_path).resolve().parent / contract['thresholds_file']).resolve()
    try:
        threshold_path.relative_to(ROOT.resolve())
    except ValueError as exc:
        raise ValueError('thresholds_file must resolve inside the project') from exc
    if not threshold_path.is_file():
        raise ValueError(f'frozen threshold file is missing: {threshold_path}')
    actual_hash = hashlib.sha256(threshold_path.read_bytes()).hexdigest()
    if actual_hash != contract['thresholds_sha256']:
        raise ValueError('frozen threshold file SHA-256 mismatch')
    threshold_document = read(threshold_path)
    if threshold_path.stem != contract['threshold_version']:
        raise ValueError('frozen threshold file version mismatch')
    thresholds = threshold_document.get('thresholds')
    if cfg.get('frozen_thresholds') != thresholds:
        raise ValueError('inline thresholds differ from the pinned threshold file')
    for track in cfg.get('tracks', []):
        if track['track'] not in thresholds:
            raise ValueError(f"frozen thresholds missing track {track['track']}")
        for person in PEOPLE:
            rule = thresholds[track['track']].get(person)
            if not isinstance(rule, dict) or 'enabled' not in rule:
                raise ValueError(f"frozen threshold rule missing for {track['track']}:{person}")
            if rule['enabled'] and not {'score_min', 'margin_min'}.issubset(rule):
                raise ValueError(f"frozen threshold boundary missing for {track['track']}:{person}")
    return thresholds


def frozen_acceptance(rule, score, margin, precision_digits=6):
    """Threshold decisions use the same rounded score and margin exported to CSV."""
    if not rule.get('enabled'):
        return False, round(score, precision_digits), round(margin, precision_digits)
    decision_score = round(score, precision_digits)
    decision_margin = round(margin, precision_digits)
    accepted = decision_score >= rule['score_min'] and decision_margin >= rule['margin_min']
    return accepted, decision_score, decision_margin


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--speaker-shadow-eval', action='store_true')
    ap.add_argument('--config', required=True)
    ap.add_argument('--out', required=True)
    args = ap.parse_args()
    assert args.speaker_shadow_eval, 'this entry only runs --speaker-shadow-eval'
    cfg = read(args.config)
    frozen_thresholds = validate_frozen_decision_contract(cfg, args.config)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    run_receipt = dict(config=args.config, started=time.strftime('%Y-%m-%d %H:%M:%S'), timings={})

    cache_p = out / 'shadow_embedding_cache.npz'
    cache = dict(np.load(cache_p)) if cache_p.exists() else {}

    # ---------------- models (sequential) ----------------
    timings = run_receipt['timings']
    models = {}
    t0 = time.time()
    import patch11_eres2net_runtime as v1mod
    import eres2netv2_runtime_v2 as v2mod
    ckpt = resolve('<HOME>/.cache/modelscope/hub/models/iic/speech_eres2netv2_sv_zh-cn_16k-common/pretrained_eres2netv2.ckpt')
    m1 = v1mod.ERes2NetV2(feat_dim=80, embedding_size=192, baseWidth=26, scale=2, expansion=2)
    m1.load_state_dict(torch.load(ckpt, map_location='cpu', weights_only=True), strict=True)
    m1.eval()
    m2 = v2mod.ERes2NetV2(feat_dim=80, embedding_size=192, baseWidth=26, scale=2, expansion=2)
    m2.load_state_dict(torch.load(ckpt, map_location='cpu', weights_only=True), strict=True)
    m2.eval()
    models['eres-v1'] = m1
    models['eres-v2'] = m2
    timings['load_eres'] = round(time.time() - t0, 2)
    t0 = time.time()
    from modelscope.pipelines import pipeline
    camp = pipeline(task='speaker-verification', model=str(resolve(cfg['models']['campplus']['snapshot'])))
    timings['load_campplus'] = round(time.time() - t0, 2)

    def camp_embed(pcm):
        return unit(np.asarray(camp([np.asarray(pcm, dtype=np.float32).reshape(-1)],
                                    output_emb=True)['embs'][0], dtype=np.float32).reshape(-1))

    embed_fn = {'eres-v1': lambda pcm: fbank_embed(pcm, m1),
                'eres-v2': lambda pcm: fbank_embed(pcm, m2),
                'campplus': camp_embed}

    # SID_VALID_01: optional ECAPA (gated on cfg key; historical configs unaffected)
    if 'ecapa' in cfg.get('models', {}):
        t0 = time.time()
        ecapa = pipeline(task='speaker-verification',
                         model=str(resolve(cfg['models']['ecapa']['snapshot'])))
        timings['load_ecapa'] = round(time.time() - t0, 2)

        def ecapa_embed(pcm):
            return unit(np.asarray(ecapa([np.asarray(pcm, dtype=np.float32).reshape(-1)],
                                         output_emb=True)['embs'][0], dtype=np.float32).reshape(-1))
        embed_fn['ecapa'] = ecapa_embed

    # ---------------- references ----------------
    legacy_refs = 'references' in cfg  # historical T0-T5 configs only
    refs = {}
    refdir = resolve(cfg['references']['s0_prototypes_v1']).parent if legacy_refs else None
    ref_banks, ref_lists = {}, {}
    frozen_s0 = None
    if legacy_refs:
        refs['s0_prototypes_v1'] = {p: np.load(refdir / f'{p}_prototype.npy') for p in PEOPLE}
        s0 = cfg['references']['s0_59_audio']
        t0 = time.time()
        v2_refs = {}
        for w in s0:
            key = 'eres-v2|s0ref|' + w['sample_id']
            if key not in cache:
                pcm, sr = sf.read(resolve(w['file_rel']), dtype='float32')
                assert sr == 16000
                cache[key] = fbank_embed(pcm, m2)
            v2_refs[w['sample_id']] = cache[key]
        np.savez(cache_p, **cache)
        timings['s0ref_eres_v2'] = round(time.time() - t0, 2)
        camp_s0 = np.load(resolve(cfg['references']['campplus_s0_embeddings']))
        camp_refs = {k.split('_', 1)[1]: unit(camp_s0[k]) for k in camp_s0.keys()}
        assert len(camp_refs) == 59
        ref_banks = {
            'T0': {p: refs['s0_prototypes_v1'][p] for p in PEOPLE},
            'T1': {p: unit(np.mean([v2_refs[w['sample_id']] for w in s0 if w['person'] == p], axis=0))
                   for p in PEOPLE},
            'T3': None,  # filled below (same bank object as T1 by construction)
        }
        ref_lists = {
            'T2': {p: [v2_refs[w['sample_id']] for w in s0 if w['person'] == p] for p in PEOPLE},
            'T4': {p: [camp_refs[w['sample_id']] for w in s0 if w['person'] == p] for p in PEOPLE},
            'T5': {p: [camp_refs[w['sample_id']] for w in s0 if w['person'] == p] for p in PEOPLE},
        }
        ref_banks['T2'] = ref_banks['T1']  # same vectors, same centroid
        ref_banks['T4'] = {p: unit(np.mean(ref_lists['T4'][p], axis=0)) for p in PEOPLE}
        ref_banks['T3'] = ref_banks['T1']
        frozen_s0 = cfg['references']['frozen_s0_thresholds']

    # ---------------- SID_VALID_01: generic frozen reference group ----------------
    # cfg['reference_group'] = {set_id, entries: [{sample_id, person, file_rel,
    #   origin_ms, crop_ms|null}]}.  Each track whose dict has 'ref_set' builds its own
    # per-model embeddings over the SAME frozen audio entries (no cross-model reuse,
    # no cross-domain cache reuse: cache keys carry model + crop signature).
    generic_refset = {}
    if 'reference_group' in cfg:
        t0 = time.time()
        rg = cfg['reference_group']
        rg_entries = rg['entries']
        for e in rg_entries:
            sig = hashlib.sha256(json.dumps([e.get('crop_ms'), e['origin_ms'],
                                             e['file_rel']]).encode()).hexdigest()[:16]
            for mname in {t['model'] for t in cfg['tracks'] if t.get('ref_set')}:
                key = f'refset|{mname}|{e["sample_id"]}|{sig}'
                if key not in cache:
                    src = resolve(e['file_rel'])
                    with sf.SoundFile(src) as f:
                        sr = f.samplerate
                        if e.get('crop_ms'):
                            a, b = e['crop_ms']
                            f0, f1 = round((a - e['origin_ms']) / 1000 * sr), round((b - e['origin_ms']) / 1000 * sr)
                            f.seek(max(0, f0))
                            pcm = f.read(f1 - max(0, f0), dtype='float32', always_2d=True)
                        else:
                            pcm = f.read(dtype='float32', always_2d=True)
                    pcm = pcm.mean(axis=1)
                    if sr != 16000:
                        from math import gcd
                        from scipy.signal import resample_poly
                        g = gcd(sr, 16000)
                        pcm = resample_poly(pcm, 16000 // g, sr // g).astype(np.float32)
                    cache[key] = embed_fn[mname](np.asarray(pcm, dtype=np.float32))
                generic_refset[(mname, e['sample_id'])] = cache[key]
        np.savez(cache_p, **cache)
        timings['reference_group_embeddings'] = round(time.time() - t0, 2)
        ref_counts = {}
        for e in rg_entries:
            ref_counts[e['person']] = ref_counts.get(e['person'], 0) + 1
        run_receipt['reference_group'] = dict(set_id=rg.get('set_id'), n=len(rg_entries),
                                              per_person=ref_counts,
                                              crops_recorded=bool(rg_entries[0].get('crop_ms')))

    track_model = {t['track']: t['model'] for t in cfg['tracks']}
    track_scores = {t['track']: t['scoring'] for t in cfg['tracks']}

    # ---------------- unit embeddings ----------------
    t0 = time.time()
    per_track_unit_vec = {t: {} for t in track_model}
    embedding_failures = []
    for unit_index, u in enumerate(cfg['units'], start=1):
        domain, channel, uid = u['domain'], u['channel'], u['unit_id']
        crop_sig = hashlib.sha256(json.dumps([u['crop_ms'], u['origin_ms'], u['source_rel']]).encode()).hexdigest()[:16]
        for track, model_name in track_model.items():
            key = f'{model_name}|{domain}|{channel}|{uid}|{crop_sig}'
            try:
                if key not in cache:
                    cache[key] = embed_fn[model_name](unit_pcm(u))
                per_track_unit_vec[track][(domain, channel, uid)] = cache[key]
            except Exception as exc:
                embedding_failures.append(dict(unit_id=uid, track=track, model=model_name,
                                               error_type=type(exc).__name__, error=str(exc)))
        if unit_index % 100 == 0 or unit_index == len(cfg['units']):
            print(f'unit embeddings {unit_index}/{len(cfg["units"])} across {len(track_model)} tracks',
                  flush=True)
    np.savez(cache_p, **cache)
    timings['unit_embeddings_all_tracks'] = round(time.time() - t0, 2)

    # ---------------- scoring ----------------
    predictions = []
    metrics = {}
    sys.path.insert(0, str(SID_SCORING_DIR))
    import scoring as sid_scoring  # shared semantics (projects/sid_robustness_20261108/scoring.py)
    for track in sorted(track_model):
        model_name = track_model[track]
        mode = track_scores[track]
        use_generic = 'ref_set' in next(t for t in cfg['tracks'] if t['track'] == track)
        if use_generic:
            # shared scoring semantics; per-person pools built INSIDE per-person scoring
            grefs = [(e['person'], generic_refset[(model_name, e['sample_id'])])
                     for e in rg_entries]
            gref_model = {mode2: sid_scoring.build_reference(mode2, grefs) for mode2 in ('centroid', 'nn')}
        bank_or_lists = (ref_lists[track] if mode == 'nn' else ref_banks[track]) \
            if not use_generic and track in ref_banks else None
        by_group = {}
        for u in cfg['units']:
            unit_key = (u['domain'], u['channel'], u['unit_id'])
            if unit_key not in per_track_unit_vec[track]:
                continue
            q = per_track_unit_vec[track][unit_key]
            if use_generic:
                sim = sid_scoring.score_vector('centroid' if mode == 'centroid' else 'nn',
                                               gref_model['centroid' if mode == 'centroid' else 'nn'], q)
            elif mode == 'prototype':
                sim = {p: float(q @ bank_or_lists[p]) for p in PEOPLE}
            else:
                sim = {p: float(np.max(np.asarray(bank_or_lists[p], dtype=np.float32) @ q)) for p in PEOPLE}
            top, second = sorted(sim, key=sim.get, reverse=True)[:2]
            by_group.setdefault((u['domain'], u['channel']), []).append(
                dict(id=u['unit_id'], event=u['source_event_id'], truth=u.get('truth'),
                     role=u['role'], label_evidence=u.get('label_evidence'),
                     source_recording_id=u.get('source_recording_id'),
                     crop_ms=u.get('crop_ms'), origin_ms=u.get('origin_ms'),
                     source_rel=u.get('source_rel'),
                     top1=top, score=sim[top], margin=sim[top] - sim[second], scores=sim))
        frozen_cfg_thr = (frozen_thresholds or {}).get(track)
        for (domain, channel), rows in sorted(by_group.items()):
            if frozen_thresholds is not None:
                rules = frozen_cfg_thr
                thr_source = 'pinned threshold file; rounded score and margin at six decimals'
            elif frozen_cfg_thr is not None:
                rules = frozen_cfg_thr
                thr_source = 'cfg frozen_thresholds (SID_VALID_01)'
            elif track == 'T0':
                rules = {p: frozen_s0[p] for p in PEOPLE}
                thr_source = 'frozen S0 (stem domain)'
            else:
                rules = calibrate([r for r in rows if r['role'] in ('calibration', 'validation')])
                thr_source = 'calibration rule on this domain+channel'
            for r in rows:
                rule = rules[r['top1']]
                accepted, decision_score, decision_margin = frozen_acceptance(
                    rule, r['score'], r['margin'])
                r['accepted'] = r['top1'] if accepted else 'UNKNOWN'
                r['decision_score_6dp'] = decision_score
                r['decision_margin_6dp'] = decision_margin
                r.update(track=track, domain=domain, channel=channel)
            predictions.extend(rows)
            test_rows = [r for r in rows if r['role'] in ('test', 'holdout') and r['truth'] in PEOPLE]
            forced = {p: dict.fromkeys(PEOPLE, 0) for p in PEOPLE}
            thr = {p: dict.fromkeys([*PEOPLE, 'UNKNOWN'], 0) for p in PEOPLE}
            pp = {}
            for p in PEOPLE:
                tp = sum(1 for r in test_rows if r['truth'] == p and r['top1'] == p)
                fp = sum(1 for r in test_rows if r['truth'] != p and r['top1'] == p)
                fn = sum(1 for r in test_rows if r['truth'] == p and r['top1'] != p)
                pp[p] = dict(recall=round(tp / (tp + fn), 4) if tp + fn else None,
                             precision=round(tp / (tp + fp), 4) if tp + fp else None, support=tp + fn)
            for r in test_rows:
                forced[r['truth']][r['top1']] += 1
                thr[r['truth']][r['accepted']] += 1
            n_unlabeled = sum(1 for r in rows if r['truth'] not in PEOPLE)
            n = len(test_rows)
            correct = sum(r['top1'] == r['truth'] for r in test_rows)
            metrics[f'{track}|{domain}|{channel}'] = dict(
                n=n, n_unlabeled=n_unlabeled,
                top1_accuracy=round(correct / n, 4) if n else None, macro_recall=macro_recall(pp),
                per_person_precision_recall=pp,
                a_to_c=forced['A']['C'], c_to_a=forced['C']['A'],
                confusion_forced=forced, thresholded_confusion=thr,
                thresholded=dict(correct=sum(thr[p][p] for p in PEOPLE),
                                 false=sum(v for p in PEOPLE for k, v in thr[p].items() if k not in (p, 'UNKNOWN')),
                                 unknown=sum(t['UNKNOWN'] for t in thr.values())),
                auto_accept_coverage=round(1 - sum(t['UNKNOWN'] for t in thr.values()) / n, 4) if n else None,
                rules=rules, thresholds_source=thr_source)

    # ---------------- disagreements & complementarity ----------------
    from collections import defaultdict
    by_unit = defaultdict(dict)
    meta = {}
    for r in predictions:
        by_unit[r['id']].setdefault((r['domain'], r['channel']), {})[r['track']] = r
        meta[(r['domain'], r['channel'], r['id'])] = r
    disagreements = []
    for uid, chans in sorted(by_unit.items()):
        for (domain, channel), tracks in chans.items():
            tops = {t: tracks[t]['top1'] for t in tracks}
            accepts = {t: tracks[t]['accepted'] for t in tracks}
            distinct = set(tops.values())
            if all(accepts[t] == 'UNKNOWN' for t in tracks):
                label = 'ALL_UNKNOWN'
            elif len(distinct) == 1:
                label = 'CONSENSUS'
            else:
                counts = defaultdict(int)
                for v in tops.values():
                    counts[v] += 1
                label = 'DISAGREEMENT' if sorted(counts.values())[-2] == 1 and max(counts.values()) >= len(tracks) - 1 \
                    else 'HIGH_DISAGREEMENT'
            disagreements.append(dict(
                unit_id=uid, event_id=tracks[list(tracks)[0]]['event'], domain=domain, channel=channel,
                truth=tracks[list(tracks)[0]]['truth'], role=tracks[list(tracks)[0]]['role'], label=label,
                track_top1=tops, track_accepted=accepts,
                margins={t: round(tracks[t]['margin'], 4) for t in tracks}))
    truth_by_unit = {u['unit_id']: u['truth'] for u in cfg['units']}
    voiced_by_unit = {u['unit_id']: u.get('voiced_s') for u in cfg['units']}
    for d in disagreements:
        d['voiced_s'] = voiced_by_unit.get(d['unit_id'])
        d['truth_known'] = d['unit_id'] in truth_by_unit and d['truth'] in PEOPLE
        if d['truth_known'] and 'T2' in track_model and 'T5' in track_model:
            t1v, t2v = d['track_top1'].get('T2'), d['track_top1'].get('T5')
            d['eres_v2_vs_campp'] = dict(
                both_right=(t1v == d['truth'] and t2v == d['truth']),
                only_T2=(t1v == d['truth'] and t2v != d['truth']),
                only_T5=(t1v != d['truth'] and t2v == d['truth']),
                both_wrong=(t1v != d['truth'] and t2v != d['truth']),
                both_same_wrong=(t1v == t2v and t1v != d['truth']))

    # ---------------- deliverables ----------------
    write(out / 'speaker_shadow_embedding_failures.json', dict(
        failed_rows=len(embedding_failures), failures=embedding_failures))
    with (out / 'speaker_shadow_predictions.csv').open('w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['track', 'domain', 'channel', 'unit_id', 'source_event_id', 'truth', 'role', 'top1',
                    'score', 'margin', 'accepted', 'scores_A', 'scores_B', 'scores_C',
                    'source_recording_id', 'crop_start_ms', 'crop_end_ms', 'origin_ms', 'source_rel',
                    'label_evidence', 'score_raw', 'margin_raw', 'decision_score_6dp',
                    'decision_margin_6dp'])
        for r in predictions:
            cm = r.get('crop_ms') or [None, None]
            w.writerow([r['track'], r['domain'], r['channel'], r['id'], r['event'], r['truth'], r['role'], r['top1'],
                        round(r['score'], 6), round(r['margin'], 6), r['accepted'],
                        round(r['scores']['A'], 6), round(r['scores']['B'], 6), round(r['scores']['C'], 6),
                        r.get('source_recording_id') or '', cm[0], cm[1], r.get('origin_ms') or '',
                        r.get('source_rel') or '', r.get('label_evidence') or '',
                        format(r['score'], '.17g'), format(r['margin'], '.17g'),
                        r['decision_score_6dp'], r['decision_margin_6dp']])
    comparison = dict(config_frozen_at=cfg['frozen_at'], metrics=metrics, timings=timings,
                      decision_contract=dict(
                          threshold_version=cfg.get('decision_contract', {}).get('threshold_version'),
                          precision_digits=cfg.get('decision_contract', {}).get('precision_digits'),
                          ranking='full precision embeddings with deterministic A/B/C tie order',
                          acceptance='score and margin rounded independently to six decimals before threshold comparison',
                          raw_score_columns='score_raw and margin_raw in predictions CSV'),
                      complementarity=dict(
                          note='T2 (ERes-v2 NN) vs T5 (CAM++ NN); TEST/HOLDOUT units only (roles test and '
                               'holdout). Calibration/validation units are excluded; four cells + total are '
                               'asserted to equal the scope sample count.',
                          counts={},
                          all_units_including_calibration_validation=dict(
                              note='NOT a test result; kept only for transparency',
                              counts={})))
    test_roles = ('test', 'holdout')
    legacy_pair = 'T2' in track_model and 'T5' in track_model
    for (domain, channel) in (sorted({(r['domain'], r['channel']) for r in predictions})
                              if legacy_pair else []):
        cnt = dict(both_right=0, only_T2=0, only_T5=0, both_wrong=0, both_same_wrong=0)
        n_scope = 0
        per_unit = {}
        for d in disagreements:
            if (d['domain'], d['channel']) != (domain, channel):
                continue
            role = next(r['role'] for r in predictions
                        if r['track'] == 'T2' and r['domain'] == domain and r['channel'] == channel
                        and r['id'] == d['unit_id'])
            if d.get('eres_v2_vs_campp') and role in test_roles:
                n_scope += 1
                for k in cnt:
                    cnt[k] += int(d['eres_v2_vs_campp'][k])
                per_unit[d['unit_id']] = d['eres_v2_vs_campp']
        total = cnt['both_right'] + cnt['only_T2'] + cnt['only_T5'] + cnt['both_wrong']
        assert total == n_scope, f'complementarity sum {total} != scope sample count {n_scope} ({domain}|{channel})'
        comparison['complementarity']['counts'][f'{domain}|{channel}|test_holdout'] = dict(cnt, total=total)
    # all-units (including calibration/validation) transparency copy
    for (domain, channel) in sorted({(r['domain'], r['channel']) for r in predictions}) if legacy_pair else []:
        cnt = dict(both_right=0, only_T2=0, only_T5=0, both_wrong=0)
        for d in disagreements:
            if (d['domain'], d['channel']) == (domain, channel) and d.get('eres_v2_vs_campp'):
                for k in cnt:
                    cnt[k] += int(d['eres_v2_vs_campp'][k])
        cnt['total'] = sum(cnt.values())
        comparison['complementarity']['all_units_including_calibration_validation']['counts'][
            f'{domain}|{channel}'] = cnt
    # T1-accepts vs T2 cross-check: does a T2 conflict flag intercept T1's false accepts?
    comparison['t1_accepts_vs_t2_check'] = dict(
        note='On test/holdout units where T1 auto-accepts: does T2 disagree on the false accepts '
             '(intercept) or only on the correct accepts (extra human work)?',
        counts={})
    t1_rows = {(r['domain'], r['channel'], r['id']): r for r in predictions if r['track'] == 'T1'}
    t2_rows = {(r['domain'], r['channel'], r['id']): r for r in predictions if r['track'] == 'T2'}
    for (domain, channel) in sorted({(r['domain'], r['channel']) for r in predictions}):
        acc = [(k, r) for k, r in t1_rows.items()
               if k[0] == domain and k[1] == channel and r['role'] in test_roles and r['accepted'] != 'UNKNOWN']
        wrong = [k for k, r in acc if r['accepted'] != r['truth']]
        agree = sum(1 for k, _ in acc if t2_rows[k]['top1'] == t1_rows[k]['top1'])
        intercepts = sum(1 for k in wrong if t2_rows[k]['top1'] != t1_rows[k]['top1'])
        extra = sum(1 for k, _ in acc if k not in wrong and t2_rows[k]['top1'] != t1_rows[k]['top1'])
        comparison['t1_accepts_vs_t2_check']['counts'][f'{domain}|{channel}'] = dict(
            t1_accepted=len(acc), t1_false_accepts=len(wrong), t2_agrees_with_t1=agree,
            t2_intercepts_false_accepts=intercepts, t2_disagrees_on_correct_accepts=extra)

    write(out / 'speaker_shadow_comparison.json', comparison)
    write(out / 'speaker_shadow_disagreements.json', dict(
        labels=dict(CONSENSUS='all tracks same forced top1',
                    DISAGREEMENT='exactly one track differs',
                    HIGH_DISAGREEMENT='multiple conflicting tracks',
                    ALL_UNKNOWN='every track abstains',
                    warning='research labels, not identity ground truth'),
        rows=disagreements))
    cfg_out = dict(cfg, run_receipt=run_receipt)
    write(out / 'speaker_shadow_config.json', cfg_out)

    print(json.dumps({'units': len(cfg['units']), 'tracks': len(track_model),
                      'timings': timings,
                      'headline': {k: dict(top1=v['top1_accuracy'], macro=v['macro_recall'],
                                           thr=v['thresholded'])
                                   for k, v in metrics.items()}}, ensure_ascii=False, indent=1))
    run_receipt['finished'] = time.strftime('%Y-%m-%d %H:%M:%S')
    write(out / 'speaker_shadow_config.json', dict(cfg, run_receipt=run_receipt))


if __name__ == '__main__':
    main()
