#!/usr/bin/env python3
"""CLI entry point for the AGY local audio transcription and translation pipeline."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'config') not in sys.path:
    sys.path.insert(0, str(ROOT / 'config'))

from agy_audio_pipeline import (
    AgyAudioExecutor,
    AgyAudioPipeline,
    FakeAgyRunner
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AGY transcription or local Japanese ASR (Whisper, Qwen, Parakeet).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--audio", "-a", required=True, type=Path,
                        help="Path to input audio file (WAV, MP3, M4A, FLAC, etc.)")
    parser.add_argument("--out-dir", "-o", required=True, type=Path,
                        help="Output directory for manifests, parts, transcripts and receipts")
    parser.add_argument("--mode", choices=["baseline", "fast-ja", "ja-only"], default="baseline",
                        help="Pipeline task mode: 'baseline' (JA+ZH+timestamps), 'fast-ja'/'ja-only' (minimal pure Japanese, fastest)")
    parser.add_argument("--fast-ja", action="store_true",
                        help="Shortcut for --mode fast-ja and recommended fastest low-thinking tier (defaults model to gemini-3.8-flash-low if not explicitly specified)")
    parser.add_argument("--model", "-m", default=None,
                        help="Model for AGY session (e.g. gemini-3.8-flash-high, gemini-3.8-flash-medium, gemini-3.8-flash-low)")
    parser.add_argument("--chunk-duration", "-c", type=float, default=65.0,
                        help="Chunk duration in seconds")
    parser.add_argument("--overlap", type=float, default=10.0,
                        help="Adjacent chunk overlap duration in seconds")
    parser.add_argument("--timeout", type=int, default=600,
                        help="Per-chunk AGY CLI timeout in seconds")
    parser.add_argument("--source-start", type=float, default=0.0,
                        help="Timestamp offset in seconds relative to origin")
    parser.add_argument("--deny-read-paths", action="append", default=[],
                        help="Additional paths to deny reading via macOS sandbox-exec (project root is denied by default)")
    parser.add_argument("--require-sandbox", action="store_true",
                        help="Enforce macOS sandbox-exec; fail closed if sandbox-exec is unavailable")
    parser.add_argument("--no-deny-project-root", action="store_true",
                        help="Opt-out of default project root denial (caution: allows AGY to read project tree)")
    parser.add_argument("--no-resume", action="store_true",
                        help="Disable safe caching; force re-execution of all chunks")
    parser.add_argument("--dry-run", action="store_true",
                        help="Probe and slice audio, build manifest and tasks without calling AGY")
    parser.add_argument("--runner", choices=["agy", "fake", "whisper", "qwen", "parakeet"], default="agy",
                        help="Use whisper, qwen or parakeet for local --fast-ja, fake for tests")
    return parser.parse_args(argv)


def validate_args(args: argparse.Namespace) -> None:
    if args.fast_ja:
        args.mode = "fast-ja"
    if args.model is None and args.runner in ("agy", "fake"):
        args.model = "gemini-3.8-flash-low" if args.mode == "fast-ja" else "gemini-3.8-flash-high"
    if not args.audio.is_file():
        raise FileNotFoundError(f"Input audio does not exist: {args.audio}")
    if args.audio.stat().st_size == 0:
        raise ValueError(f"Input audio file is empty: {args.audio}")
    if args.chunk_duration <= 0:
        raise ValueError(f"chunk-duration must be positive, got {args.chunk_duration}")
    if args.overlap < 0:
        raise ValueError(f"overlap cannot be negative, got {args.overlap}")
    if args.chunk_duration <= args.overlap:
        raise ValueError(f"chunk-duration ({args.chunk_duration}) must be strictly greater than overlap ({args.overlap})")
    if args.timeout <= 0:
        raise ValueError(f"timeout must be positive, got {args.timeout}")
    if args.source_start < 0:
        raise ValueError(f"source-start cannot be negative, got {args.source_start}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        validate_args(args)
        if args.runner in ("whisper", "qwen", "parakeet"):
            from local_fast_ja import run
            print(json.dumps(run(args), ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        print(f"[ERROR] Transcription setup or local inference failed: {exc}", file=sys.stderr)
        return 1

    include_project_root = not args.no_deny_project_root
    if args.runner == "fake":
        runner = FakeAgyRunner(
            deny_read_paths=args.deny_read_paths,
            include_project_root=include_project_root
        )
    else:
        runner = AgyAudioExecutor(
            model=args.model,
            timeout_s=args.timeout,
            deny_read_paths=args.deny_read_paths,
            include_project_root=include_project_root,
            require_sandbox=args.require_sandbox
        )

    pipeline = AgyAudioPipeline(
        runner=runner,
        model=args.model,
        chunk_duration=args.chunk_duration,
        overlap=args.overlap,
        timeout_s=args.timeout,
        source_start=args.source_start,
        deny_read_paths=args.deny_read_paths,
        include_project_root=include_project_root,
        require_sandbox=args.require_sandbox,
        resume=not args.no_resume,
        mode=args.mode
    )

    try:
        result = pipeline.run(audio_path=args.audio, out_dir=args.out_dir, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"[ERROR] Pipeline execution failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
