"""Actual text inference and bounded local/AGY audio remedies for the M2 MVP."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    # Streamed in 1 MiB blocks: worker() hashes the ~655MB Parakeet model twice
    # per remedy run, and read_bytes() loaded it fully into memory each time.
    # Digests are identical to the previous whole-file read (locked by tests).
    digest = hashlib.sha256()
    with open(path,'rb') as f:
        for block in iter(lambda: f.read(1<<20), b''):
            digest.update(block)
    return digest.hexdigest()



def audit_codex_jsonl_events(raw_text, *, allowed_tool_types=()):
    """Parse Codex JSONL and report known tool events and unauthorized types."""
    events = []
    for line in raw_text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    known = {"command_execution", "mcp_tool_call", "web_search", "file_change"}
    tools = [event["item"] for event in events
             if isinstance(event.get("item"), dict) and event["item"].get("type") in known]
    allowed = set(allowed_tool_types)
    return {
        "events": events,
        "usage": [event["usage"] for event in events if event.get("usage")],
        "tool_events": tools,
        "web_search_events": [item for item in tools if item.get("type") == "web_search"],
        "unauthorized_tool_event_types": sorted({item["type"] for item in tools if item["type"] not in allowed}),
    }


def effective_codex_home():
    """Resolve the state directory the Codex CLI will use for this process."""
    configured = os.environ.get('CODEX_HOME')
    return Path(configured).expanduser().resolve() if configured else (Path.home()/'.codex').resolve()


def probe_codex_home_writable(codex_home=None):
    """Perform a real, transient create/delete check without touching CLI state."""
    directory = Path(codex_home or effective_codex_home()).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f'Codex CODEX_HOME is not an existing directory: {directory}')
    fd, path = tempfile.mkstemp(prefix='.qa-agent-codex-write-probe-', dir=directory)
    os.close(fd)
    try:
        Path(path).unlink()
    except OSError:
        try:
            Path(path).unlink(missing_ok=True)
        finally:
            raise
    return directory


def _codex_failed_during_state_startup(stderr):
    diagnostic = (stderr or '').lower()
    markers = (
        'failed to open goals db',
        'unable to open database file',
        'failed to initialize state runtime',
        'failed to initialize in-process app-server client',
    )
    return any(marker in diagnostic for marker in markers)


def save(path, value):
    # Atomic write: state files (inputs.json / metrics.json / pipeline status)
    # are read back by recovery logic, so a crash mid-write must never expose a
    # torn file. Same bytes as before (locked by tests); fsync matches the
    # agy_audio_pipeline.atomic_write_text pattern. Interrupt-safety (process
    # death) is the threat model here, not power-loss durability.
    path = Path(path)
    tmp = path.with_name(f'.tmp_{path.name}_{os.getpid()}_{time.time_ns()}')
    try:
        tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
        with open(tmp,'r+b') as f:
            os.fsync(f.fileno())
        os.replace(tmp,path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def resolve_codex_executable(explicit=None):
    """Resolve the launcher used for Codex CLI calls (Real04 executor fix).

    With an explicit path (the verified stage wrapper for a controlled run),
    verify it is an existing regular file with execute permission and return
    the absolute path. This branch never falls back to the ambient PATH: Real04
    launched the system CLI precisely because which('codex') resolved before
    any wrapper directory was prepended to PATH. Without an explicit path the
    historical PATH lookup is kept for non-controlled callers.
    """
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f'Explicit Codex executable not found: {path}')
        if not os.access(path, os.X_OK):
            raise PermissionError(f'Explicit Codex executable is not executable: {path}')
        return str(path)
    executable = shutil.which('codex')
    if not executable:
        raise RuntimeError('Installed Codex CLI is required; no fake executor fallback')
    return executable


def authorized(scopes,provider,purpose,start,end,source_id='261003-day1',audio_sha256=None):
    return any(s.get('enabled') is True and s.get('provider')==provider and s.get('purpose')==purpose
               and s.get('source_id')==source_id and s['start_ms']<=start<end<=s['end_ms']
               and (audio_sha256 is None or s.get('input_audio_sha256')==audio_sha256) for s in scopes)


AGY_LIFECYCLE_TOOLS={'finish'}


def _parse_agy_stream(stdout):
    tools,result=[],None
    for line in stdout.splitlines():
        line=line.strip()
        if not line:continue
        try:event=json.loads(line)
        except json.JSONDecodeError:continue
        if event.get('event')=='step_update':
            step=event.get('step_update',{})
            if step.get('step_type')=='tool' and step.get('tool_name'):
                tools.append(step['tool_name'])
        if event.get('event')=='result':
            result=event.get('result')
    return tools,result


def _infer_agy(prompt, schema, directory, timeout_s, model, deny_read_paths):
    """AGY CLI text backend: schema-enforced, sandboxed reads, fail-closed on tools.

    Records the exact --model value, real timings and token usage in the receipt;
    any tool step outside the lifecycle allowlist voids the run.
    """
    if not model:
        raise RuntimeError('AGY backend requires an explicit --semantic-model for the run record')
    directory = Path(directory).resolve()
    directory.mkdir(parents=True,exist_ok=False)
    isolated = directory/'isolated'
    isolated.mkdir()
    # The schema must live in the isolated dir: when run dirs sit inside a
    # deny-read tree, the sandboxed child still needs exactly this one file.
    schema_path = isolated/'schema.json'
    schema_path.write_text(json.dumps(schema,ensure_ascii=False,indent=2))
    (directory/'prompt.txt').write_text(prompt)
    executable = shutil.which('agy')
    if not executable:
        raise RuntimeError('Installed AGY CLI is required; no fake executor fallback')
    argv = [executable,'--print='+prompt,'--disable-slash-commands',
            '--output-format','stream-json','--json-schema',str(schema_path),
            '--print-timeout',f'{timeout_s}s','--model',model]
    sandbox_profile=None
    if deny_read_paths:
        sandbox_profile = directory/'sandbox_profile.sb'
        sandbox_profile.write_text('(version 1)\n(allow default)\n'
            +''.join(f'(deny file-read* (subpath "{Path(x).resolve()}"))\n' for x in deny_read_paths)
            +f'(allow file-read* (subpath "{isolated.resolve()}"))\n')
        argv = ['/usr/bin/sandbox-exec','-f',str(sandbox_profile)]+argv
    receipt = dict(backend='agy_cli',model=model,audio_sent=False,
                   prelaunch_isolation=('macOS seatbelt sandbox-exec' if deny_read_paths else 'isolated_cwd_only'),
                   deny_read_subpaths=[str(Path(x).resolve()) for x in deny_read_paths],
                   argv_summary=[a if not a.startswith('--print=') else '--print=<prompt.txt>' for a in argv],
                   prompt_sha256=sha(directory/'prompt.txt'),status='STARTED')
    started = time.perf_counter()
    attempts = []
    # These AGY routes can retry HTTP requests internally. A second CLI launch
    # replays the whole agent job, including any tools executed before the error.
    retry_limit = 0 if model.startswith(('gemini-4-', 'claude-')) else 1
    receipt.update(stream_retry_limit=retry_limit)
    try:
        for attempt in range(retry_limit+1):
            attempt_started = time.perf_counter()
            suffix = '' if attempt == 0 else f'_attempt{attempt+1}'
            try:
                result = subprocess.run(argv,cwd=str(isolated),text=True,capture_output=True,timeout=timeout_s+60)
            except subprocess.TimeoutExpired as expired:
                # A timed-out request IS a real attempt; keep whatever partial
                # output the exception carries (bytes or str) and record it,
                # then fail closed without an automatic retry.
                def _as_text(x):
                    if isinstance(x,bytes):
                        return x.decode('utf-8','replace')
                    return x if isinstance(x,str) else ''
                partial_out = _as_text(expired.stdout)
                partial_err = _as_text(expired.stderr)
                (directory/f'events{suffix}.jsonl').write_text(partial_out or '')
                (directory/f'stderr{suffix}.log').write_text(partial_err or '')
                attempts.append(dict(attempt=attempt+1,returncode=None,timeout=True,
                                     elapsed_seconds=round(time.perf_counter()-attempt_started,3),
                                     partial_stdout_chars=len(partial_out or ''),
                                     partial_stderr_chars=len(partial_err or '')))
                receipt.update(returncode=None,attempts=attempts,request_attempts=len(attempts),
                               elapsed_seconds=time.perf_counter()-started)
                raise RuntimeError(f'AGY text inference timed out after {timeout_s+60}s; '
                                   'partial stdout/stderr preserved')
            (directory/f'events{suffix}.jsonl').write_text(result.stdout)
            (directory/f'stderr{suffix}.log').write_text(result.stderr)
            attempt_tools,attempt_result = _parse_agy_stream(result.stdout)
            attempts.append(dict(attempt=attempt+1,returncode=result.returncode,
                                 elapsed_seconds=round(time.perf_counter()-attempt_started,3),
                                 tool_steps=len(attempt_tools),
                                 result_status=(attempt_result or {}).get('status'),
                                 usage=(attempt_result or {}).get('usage')))
            receipt.update(returncode=result.returncode,attempts=attempts,
                           request_attempts=len(attempts),
                           elapsed_seconds=time.perf_counter()-started)
            failure = None
            if result.returncode:
                failure = RuntimeError('AGY text inference failed; see receipt/stderr')
            else:
                tools,stream_result = _parse_agy_stream(result.stdout)
                if stream_result is None:
                    failure = RuntimeError('AGY stream contained no result event')
                elif any(t not in AGY_LIFECYCLE_TOOLS for t in tools):
                    failure = ValueError(f'Unexpected tool use in text-only inference: '
                                         f'{sorted(set(tools)-AGY_LIFECYCLE_TOOLS)}')
                elif stream_result.get('status')!='SUCCESS':
                    failure = RuntimeError('AGY result status not SUCCESS: '
                                           +str(stream_result.get('error'))[:300])
            if failure is None:
                break
            # Only a transport-level stream interruption may be retried, once.
            transient = 'stream was interrupted' in str(failure).lower()
            if not transient or attempt == retry_limit:
                raise failure
            continue
        if failure is not None:
            raise failure
        answer = stream_result.get('structured_output')
        if not isinstance(answer,dict):
            raise RuntimeError('AGY returned no schema-structured output')
        (directory/'answer.json').write_text(json.dumps(answer,ensure_ascii=False,indent=2))
        receipt.update(status='COMPLETED',answer_sha256=sha(directory/'answer.json'),
                       usage=stream_result.get('usage'),
                       backend_duration_seconds=stream_result.get('duration_seconds'),
                       num_turns=stream_result.get('num_turns'),
                       request_attempts=len(attempts),logical_successes=1)
        return answer
    except Exception as exc:
        receipt.update(status='FAILED',error=str(exc),elapsed_seconds=time.perf_counter()-started,
                       request_attempts=len(attempts),logical_successes=0)
        raise
    finally:
        save(directory/'receipt.json',receipt)


def _fast_ja_part_usage(pipeline_out):
    rows=[]
    tool_calls=[]
    for part_receipt in sorted(Path(pipeline_out).glob('part_*/receipt.json')):
        try:
            receipt=json.loads(part_receipt.read_text())
        except (OSError,json.JSONDecodeError):
            continue
        tool_calls.extend(receipt.get('tool_calls') or [])
        usage=receipt.get('usage')
        if isinstance(usage,dict):
            rows.append(usage)
    if not rows:
        return None,sorted(set(tool_calls))
    usage={key:sum(row.get(key,0) for row in rows if isinstance(row.get(key,0),(int,float)))
           for key in ('input_tokens','output_tokens','thinking_tokens','total_tokens')}
    return usage,sorted(set(tool_calls))


DISALLOWED_PURE_TEXT_FEATURES = (
    'unified_exec',
    'unified_exec_tty',
    'shell_tool',
    'browser_use',
    'browser_use_external',
    'in_app_browser',
    'plugins',
    'tool_call_mcp_elicitation',
    'skill_mcp_dependency_install',
    'sleep_tool',
)

DISALLOWED_PURE_TEXT_CONFIG_OVERRIDES = (
    'project_doc_max_bytes=0',
    'tools.web_search=false',
    'mcp_servers={}',
    'plugins={}',
    'sandbox_permissions=[]',
    'shell_environment_policy.inherit="none"',
)


def infer(prompt, schema, directory, timeout_s=480, backend='codex', model=None, deny_read_paths=(), allow_tools=False,
          codex_executable=None):
    if backend=='agy':
        return _infer_agy(prompt, schema, directory, timeout_s, model, deny_read_paths)
    directory = Path(directory).resolve()
    directory.mkdir(parents=True,exist_ok=False)
    save(directory/'schema.json',schema)
    (directory/'prompt.txt').write_text(prompt)
    isolated = directory/'isolated'
    isolated.mkdir()
    # Explicit wrapper requests are resolved and verified before anything is
    # launched; a failed preflight never falls back to the ambient PATH.
    try:
        executable = resolve_codex_executable(codex_executable)
    except (OSError, RuntimeError) as exc:
        receipt = dict(backend='codex_cli',
                       codex_executable_requested=str(codex_executable),
                       audio_sent=False,argv=[],model_request_may_have_been_sent=False,
                       status='INFRA_STARTUP_FAILED',failure_class='INFRA_STARTUP_FAILED',
                       failure_stage='CODEX_EXECUTABLE_PREFLIGHT',
                       error=f'Codex executable preflight failed: {exc}')
        save(directory/'receipt.json',receipt)
        raise RuntimeError(receipt['error']) from exc
    codex_home = effective_codex_home()
    argv = [executable,'exec','--ignore-user-config','--ephemeral','--skip-git-repo-check',
            '--sandbox','read-only','--json','--color','never','--cd',str(isolated),
            '--output-schema',str(directory/'schema.json'),
            '--output-last-message',str(directory/'answer.json')]
    if not allow_tools:
        for feat in DISALLOWED_PURE_TEXT_FEATURES:
            argv += ['--disable', feat]
        for cfg in DISALLOWED_PURE_TEXT_CONFIG_OVERRIDES:
            argv += ['-c', cfg]
    else:
        argv += ['-c', 'project_doc_max_bytes=0']
    if model:
        # Pin the model so paired requests stay comparable; the CLI default
        # otherwise floats with the installed codex version.
        argv += ['-m',model]
    argv.append('-')
    tool_preflight = dict(
        status='TOOL_PREFLIGHT_PASS' if not allow_tools else 'TOOLS_ALLOWED_BY_CALLER',
        allow_tools=allow_tools,
        disabled_features=list(DISALLOWED_PURE_TEXT_FEATURES) if not allow_tools else [],
        config_overrides=list(DISALLOWED_PURE_TEXT_CONFIG_OVERRIDES) if not allow_tools else ['project_doc_max_bytes=0'],
        sandbox_mode='read-only',
        web_search_flag=False,
        preflight_verification='CLI arguments explicitly enforce feature disablers (--disable unified_exec/shell_tool/browser_use/plugins/etc.) and strict empty MCP/plugin/sandbox configs; events.jsonl audited post-run with fail-closed rejection on any unexpected tool use.',
        cli_capability_notes='Codex CLI 0.162.1 does not provide an offline tool schema enumeration command for exec mode prior to launch; tool restrictions are enforced via CLI argument flags, read-only sandbox, and fail-closed JSONL event auditing.'
    )
    receipt = dict(backend='codex_cli',
                   model_selection=f'codex_cli_pinned:{model}' if model else 'codex_cli_default_not_pinned',
                   audio_sent=False,argv=argv,codex_home=str(codex_home),
                   codex_home_write_probe='NOT_RUN',model_request_may_have_been_sent=False,
                   executable_source='explicit_wrapper' if codex_executable else 'path_lookup',
                   tool_preflight=tool_preflight['status'],
                   tool_preflight_details=tool_preflight,
                   prompt_sha256=sha(directory/'prompt.txt'),status='STARTED')
    if codex_executable:
        # Wrapper identity is recorded with a content hash so a later audit can
        # prove which launcher file actually ran, independent of argv alone.
        receipt.update(codex_executable=executable,
                       codex_executable_sha256=sha(executable))
    started = time.perf_counter()
    try:
        try:
            probe_codex_home_writable(codex_home)
            receipt['codex_home_write_probe'] = 'PASS'
        except OSError as exc:
            receipt.update(status='INFRA_STARTUP_FAILED',failure_class='INFRA_STARTUP_FAILED',
                           failure_stage='CODEX_HOME_WRITE_PREFLIGHT',
                           write_probe_errno=exc.errno,
                           error=f'Codex CODEX_HOME is not writable in this execution environment: {codex_home}: {exc}')
            raise RuntimeError(receipt['error']) from exc
        process_env = os.environ.copy()
        process_env['CODEX_HOME'] = str(codex_home)
        if codex_executable:
            # The stage wrapper appends its own invocation record here; default
            # it into the call directory so every explicit-wrapper launch leaves
            # wrapper-side evidence even when the operator set no env var.
            process_env.setdefault('M2_CODEX_STAGE_WRAPPER_LOG',
                                   str(directory/'codex_wrapper_invocations.jsonl'))
        result = subprocess.run(argv,input=prompt,text=True,capture_output=True,timeout=timeout_s,
                                env=process_env)
        receipt['cli_process_returned'] = True
        (directory/'events.jsonl').write_text(result.stdout)
        (directory/'stderr.log').write_text(result.stderr)
        receipt['returncode'] = result.returncode
        audit = audit_codex_jsonl_events(result.stdout)
        receipt['usage'] = audit['usage']
        startup_failure = _codex_failed_during_state_startup(result.stderr)
        receipt['model_request_may_have_been_sent'] = not startup_failure
        if result.returncode or not (directory/'answer.json').exists():
            if startup_failure:
                receipt.update(status='INFRA_STARTUP_FAILED',failure_class='INFRA_STARTUP_FAILED',
                               failure_stage='CODEX_LOCAL_STATE_INITIALIZATION')
                raise RuntimeError('Codex CLI failed while initializing its local state; see stderr.log')
            receipt.update(status='MODEL_REQUEST_OR_OUTPUT_FAILED',
                           failure_class='MODEL_REQUEST_OR_OUTPUT_FAILED',
                           failure_stage='CODEX_REQUEST_OR_RESPONSE')
            raise RuntimeError('Codex CLI started but the model request or structured output failed; see receipt/stderr')
        if audit['unauthorized_tool_event_types']:
            receipt.update(status='MODEL_REQUEST_OR_OUTPUT_FAILED',
                           failure_class='MODEL_REQUEST_OR_OUTPUT_FAILED',
                           failure_stage='UNEXPECTED_TOOL_EVENT')
            raise ValueError('Text inference attempted unexpected tool use')
        answer = json.loads((directory/'answer.json').read_text())
        receipt.update(status='COMPLETED',failure_class=None,answer_sha256=sha(directory/'answer.json'))
        return answer
    except Exception as exc:
        if receipt.get('status') == 'STARTED':
            stderr = ''
            try:
                stderr = (directory/'stderr.log').read_text()
            except OSError:
                pass
            if (not receipt.get('cli_process_returned') and
                    not isinstance(exc, subprocess.TimeoutExpired)) or _codex_failed_during_state_startup(stderr):
                failure_class = 'INFRA_STARTUP_FAILED'
                stage = 'CODEX_PROCESS_LAUNCH' if not stderr else 'CODEX_LOCAL_STATE_INITIALIZATION'
                receipt['model_request_may_have_been_sent'] = False
            else:
                failure_class = 'MODEL_REQUEST_OR_OUTPUT_FAILED'
                stage = 'CODEX_REQUEST_OR_RESPONSE'
                receipt['model_request_may_have_been_sent'] = True
            receipt.update(status=failure_class,failure_class=failure_class,failure_stage=stage)
        receipt['error'] = str(exc)
        raise
    finally:
        receipt['elapsed_seconds'] = time.perf_counter()-started
        save(directory/'receipt.json',receipt)


def crop_audio(audio,origin_ms,start_ms,end_ms,out):
    if not origin_ms<=start_ms<end_ms:
        raise ValueError('Invalid crop range')
    with wave.open(str(audio),'rb') as f:
        if (f.getnchannels(),f.getsampwidth(),f.getframerate())!=(1,2,16000):
            raise ValueError('MVP expects the existing 16kHz mono PCM16 WAV')
        first,count = (start_ms-origin_ms)*16,(end_ms-start_ms)*16
        if first+count>f.getnframes():
            raise ValueError('Audio crop exceeds input')
        f.setpos(first)
        pcm = f.readframes(count)
    if len(pcm)!=count*2:
        raise ValueError('Short audio read')
    with wave.open(str(out),'wb') as f:
        f.setparams((1,2,16000,0,'NONE','not compressed'))
        f.writeframes(pcm)
    return dict(start_ms=start_ms,end_ms=end_ms,audio_sha256=sha(out),frames=count)


def local_retry(audio,origin_ms,start_ms,end_ms,directory,phase=5):
    directory = Path(directory)
    directory.mkdir(parents=True,exist_ok=False)
    if end_ms-start_ms>45000:
        raise ValueError('Remedy audio exceeds the 45s per-attempt cap')
    crop = crop_audio(audio,origin_ms,start_ms,end_ms,directory/'input.wav')
    python = ROOT/'projects/m2_parakeet_ja_pilot_2026-10-27/.venv/bin/python'
    if not python.exists():
        raise RuntimeError('Cached Parakeet runtime is unavailable')
    argv = [str(python),str(Path(__file__).resolve()),'--worker',str((directory/'input.wav').resolve()),
            str((directory/'raw.json').resolve()),str(start_ms),str(phase)]
    started = time.perf_counter()
    result = subprocess.run(argv,cwd=ROOT,capture_output=True,text=True,timeout=120)
    (directory/'stdout.log').write_text(result.stdout)
    (directory/'stderr.log').write_text(result.stderr)
    save(directory/'receipt.json',dict(provider='parakeet',actual_execution=True,argv=argv,
        returncode=result.returncode,elapsed_seconds=time.perf_counter()-started,**crop))
    if result.returncode:
        raise RuntimeError('Local Parakeet failed; see saved receipt')
    return json.loads((directory/'raw.json').read_text())


def _run_fast_ja_tier(input_path, parent, tier, chunk_duration, overlap):
    """Run one isolated tier through the existing Fast-JA pipeline contract."""
    pipeline_out = Path(parent) / tier
    model = f'gemini-3.8-flash-{tier}'
    mode_args=(['--mode','fast-ja'] if tier=='high' else ['--fast-ja'])
    argv = [sys.executable,str(ROOT/'config/run_agy_transcription.py'),
            '--audio',str(Path(input_path).resolve()),
            '--out-dir',str(pipeline_out.resolve()), *mode_args, '--model',model,
            '--chunk-duration',str(chunk_duration), '--overlap',str(overlap),
            '--source-start','0', '--timeout','600', '--require-sandbox']
    started = time.perf_counter()
    try:
        result = subprocess.run(argv,cwd=ROOT,text=True,capture_output=True,timeout=720)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode('utf-8','replace') if isinstance(exc.stdout,bytes) else (exc.stdout or '')
        stderr = exc.stderr.decode('utf-8','replace') if isinstance(exc.stderr,bytes) else (exc.stderr or '')
        pipeline_out.mkdir(parents=True,exist_ok=True)
        (pipeline_out/'stdout.log').write_text(stdout)
        (pipeline_out/'stderr.log').write_text(stderr)
        return dict(tier=tier,model=model,status='INTERRUPTED_UNKNOWN_STATE',
                    request_may_have_been_sent=True,returncode=None,argv=argv,
                    elapsed_seconds=round(time.perf_counter()-started,3),
                    error='Fast-JA exceeded its timeout; preserve this attempt and verify before retrying')
    pipeline_out.mkdir(parents=True,exist_ok=True)
    (pipeline_out/'stdout.log').write_text(result.stdout)
    (pipeline_out/'stderr.log').write_text(result.stderr)
    summary_path = pipeline_out/'summary_receipt.json'
    transcript_path = pipeline_out/'transcript.json'
    normalized_path = pipeline_out/'normalized_source.wav'
    manifest_path = pipeline_out/'manifest.json'
    receipt = dict(tier=tier,model=model,argv=argv,returncode=result.returncode,
                  elapsed_seconds=round(time.perf_counter()-started,3),
                  pipeline_out=str(pipeline_out.resolve()))
    token_usage,tool_calls=_fast_ja_part_usage(pipeline_out)
    receipt.update(token_usage=token_usage,tool_calls=tool_calls)
    if result.returncode:
        receipt.update(status='FAILED',request_may_have_been_sent=True)
        if summary_path.is_file():
            try:
                receipt['pipeline_summary']=json.loads(summary_path.read_text())
            except (OSError,json.JSONDecodeError):
                pass
        return receipt
    try:
        if not all(p.is_file() for p in (summary_path,transcript_path,normalized_path,manifest_path)):
            raise RuntimeError('Fast-JA returned success without required transcript/receipt assets')
        summary=json.loads(summary_path.read_text())
        transcript=json.loads(transcript_path.read_text())
        manifest=json.loads(manifest_path.read_text())
        allowed={'COMPLETED','COMPLETED_WITH_PENDING_SEAMS'}
        if summary.get('mode')!='fast-ja' or transcript.get('mode')!='fast-ja' or manifest.get('mode')!='fast-ja':
            raise ValueError('AGY tier did not return the Fast-JA contract')
        if summary.get('model')!=model or manifest.get('model')!=model:
            raise ValueError('Fast-JA tier model does not match the requested tier')
        if summary.get('status') not in allowed or transcript.get('status') not in allowed:
            raise ValueError('Fast-JA transcript is not in a usable completed state')
        normalized_sha=sha(normalized_path)
        if (manifest.get('source_audio_path')!=str(Path(input_path).resolve())
                or summary.get('source_audio_sha256')!=normalized_sha
                or transcript.get('source_audio_sha256')!=normalized_sha
                or manifest.get('source_audio_sha256')!=normalized_sha):
            raise ValueError('Fast-JA tier source/hash does not match the authorized crop')
        utterances=transcript.get('utterances')
        if not isinstance(utterances,list) or any(not isinstance(row,dict) or not isinstance(row.get('ja'),str)
                                                   for row in utterances):
            raise ValueError('Fast-JA transcript has an invalid utterance list')
        text='\n'.join(row['ja'].strip() for row in utterances if row['ja'].strip())
        if not text:
            raise ValueError('Fast-JA returned no usable Japanese utterances')
        seam_audit=transcript.get('seam_audit') or {}
        uncertainties=[item for seam in seam_audit.get('seams',[])
                       for item in seam.get('pending_seam_items',[])]
        receipt.update(status=summary['status'],normalized_audio_sha256=normalized_sha,
            utterance_count=len(utterances),has_pending_seams=summary.get('has_pending_seams',False),
            pending_seam_items=len(uncertainties),
            time_to_first_usable_transcript_seconds=summary.get('time_to_first_usable_transcript_seconds'),
            transcript_json=str(transcript_path.resolve()),summary_receipt_json=str(summary_path.resolve()),
            token_usage=token_usage or summary.get('usage') or summary.get('token_usage'))
        raw=dict(provider='agy',mode='fast-ja',tier=tier,model=model,timing='untimed',
                 utterances=utterances,text=text,uncertainties=uncertainties,
                 pipeline_status=summary['status'],audio_sha256=sha(input_path),
                 normalized_audio_sha256=normalized_sha,audio_verified=False,human_accepted=False)
        save(pipeline_out/'raw.json',raw)
        receipt['raw_file']=str((pipeline_out/'raw.json').resolve())
        return dict(**receipt,text=text,uncertainties=uncertainties,utterances=utterances,
                    audio_verified=False,human_accepted=False)
    except Exception as exc:
        receipt.update(status='FAILED_OUTPUT_VALIDATION',request_may_have_been_sent=True,
                       error=f'{type(exc).__name__}: {exc}')
        return receipt


class FastJaRequestBudget:
    """Hard AGY Audio request caps enforced at the real provider-call boundary.

    The controlled AI-First scheme allows at most 3 selected listening windows,
    at most one Low and one Medium tier request per window (6 tier requests in
    total) and forbids the adaptive High tier. ``agy_retry`` reserves every tier
    here before any crop or tier subprocess starts; a denial raises instead of
    silently skipping, so the caller routes the affected events to mandatory
    human review instead of auto-accepting them.
    """

    def __init__(self,*,max_windows=3,max_total_tier_requests=6,forbidden_tiers=('high',)):
        if max_windows<0 or max_total_tier_requests<0:
            raise ValueError('Fast-JA request caps must be non-negative')
        self.max_windows=int(max_windows)
        self.max_total_tier_requests=int(max_total_tier_requests)
        self.forbidden_tiers=tuple(forbidden_tiers)
        self._windows=[]
        self._tier_requests=[]

    def reserve_window(self,window_id):
        window_id=str(window_id)
        if window_id in self._windows:
            return True,'window already reserved'
        if len(self._windows)>=self.max_windows:
            return False,(f'AGY Audio window cap reached ({len(self._windows)}/{self.max_windows}); '
                          'over-budget events go to mandatory human review, never silent acceptance')
        self._windows.append(window_id)
        return True,'window reserved'

    def can_reserve_tier(self,window_id,tier):
        """Non-mutating feasibility check with exactly the reserve_tier rules."""
        window_id=str(window_id)
        if window_id not in self._windows and len(self._windows)>=self.max_windows:
            return False,(f'AGY Audio window cap reached ({len(self._windows)}/{self.max_windows}); '
                          'over-budget events go to mandatory human review, never silent acceptance')
        if tier in self.forbidden_tiers:
            return False,f'Fast-JA tier {tier!r} is forbidden by this run request budget'
        if (window_id,tier) in self._tier_requests:
            return False,f'Fast-JA tier {tier!r} was already requested for window {window_id}'
        if len(self._tier_requests)>=self.max_total_tier_requests:
            return False,(f'AGY Audio total tier-request cap reached '
                          f'({len(self._tier_requests)}/{self.max_total_tier_requests}); '
                          'over-budget events go to mandatory human review')
        return True,'tier available'

    def reserve_tier(self,window_id,tier):
        ok,why=self.can_reserve_tier(window_id,tier)
        if not ok:
            return False,why
        self.reserve_window(window_id)
        self._tier_requests.append((str(window_id),tier))
        return True,'tier reserved'

    def receipt(self):
        return dict(max_windows=self.max_windows,
                    max_total_tier_requests=self.max_total_tier_requests,
                    forbidden_tiers=list(self.forbidden_tiers),
                    windows_reserved=list(self._windows),
                    tier_requests_reserved=[list(pair) for pair in self._tier_requests],
                    tier_requests_used=len(self._tier_requests))


def agy_retry(audio,origin_ms,start_ms,end_ms,directory,scopes,source_id='261003-day1',
              tiers=('low','medium'),on_low_partial=None,chunk_duration_s=None,overlap_s=0.0,
              request_budget=None,window_id=None):
    if not authorized(scopes,'agy','audio_transcription',start_ms,end_ms,source_id=source_id,audio_sha256=sha(audio)):
        raise PermissionError('AGY complete audio range is outside explicit authorization')
    tiers=tuple(tiers)
    if not tiers or any(tier not in {'low','medium','high'} for tier in tiers) or len(set(tiers))!=len(tiers):
        raise ValueError('Fast-JA tiers must be a non-empty unique subset of low/medium/high')
    if request_budget is not None:
        window_key=str(window_id) if window_id is not None else str(Path(directory).resolve())
        for tier in tiers:
            ok,why=request_budget.reserve_tier(window_key,tier)
            if not ok:
                raise PermissionError(f'AGY Audio request budget denied tier {tier!r} for {window_key}: {why}')
    directory = Path(directory).resolve()
    directory.mkdir(parents=True,exist_ok=True)
    input_path=(directory/'input.wav').resolve()
    crop = None
    if not input_path.is_file():
        crop = crop_audio(audio,origin_ms,start_ms,end_ms,input_path)
    else:
        crop = dict(audio_sha256=sha(input_path))
    pipeline_out = directory/'fast_ja'
    duration_s = (end_ms-start_ms)/1000
    chunk_duration = max(65.0, duration_s+0.1) if chunk_duration_s is None else float(chunk_duration_s)
    overlap = float(overlap_s)
    if chunk_duration <= 0 or overlap < 0 or chunk_duration <= overlap:
        raise ValueError('Fast-JA chunk duration must be positive and greater than non-negative overlap')
    started = time.perf_counter()
    pipeline_out.mkdir(parents=True,exist_ok=True)
    tier_results={}
    # Each tier runs the existing Fast-JA pipeline from the same authorized crop,
    # in a distinct output directory. Low's atomic partial transcript is visible
    # in fast_ja/low while Medium is still running; no tier reads another's text.
    with ThreadPoolExecutor(max_workers=len(tiers)) as pool:
        futures={pool.submit(_run_fast_ja_tier,input_path,pipeline_out,tier,chunk_duration,overlap):tier for tier in tiers}
        pending=set(futures)
        low_partial_delivered=False
        low_partial_path=pipeline_out/'low'/'transcript_partial.json'
        while pending:
            # Fast-JA owns partial generation and atomic writes. This monitor
            # only exposes the first completed Low batch to the existing Agent;
            # Medium continues in its own pipeline/output directory meanwhile.
            if 'low' in tiers and not low_partial_delivered and low_partial_path.is_file():
                try:
                    partial=json.loads(low_partial_path.read_text())
                    partial_rows=[u for part in partial.get('parts',[]) for u in part.get('utterances',[])
                                  if isinstance(u,dict) and isinstance(u.get('ja'),str) and u['ja'].strip()]
                    partial_text='\n'.join(row['ja'].strip() for row in partial_rows)
                    if partial_text:
                        payload=dict(tier='low',status=partial.get('status'),revision=partial.get('revision'),
                            completed_parts=partial.get('completed_parts'),total_parts=partial.get('total_parts'),
                            text=partial_text,transcript_partial_path=str(low_partial_path.resolve()),
                            available_before_medium_completion=bool('medium' in tiers and
                                not next(future for future,tier_name in futures.items() if tier_name=='medium').done()))
                        save(directory/'low_partial_available.json',payload)
                        low_partial_delivered=True
                        if on_low_partial:
                            callback_started=time.perf_counter()
                            try:
                                on_low_partial(payload)
                                payload['downstream_notified']=True
                            except Exception as exc:
                                payload['downstream_notified']=False
                                payload['callback_error']=f'{type(exc).__name__}: {exc}'
                            payload['callback_elapsed_seconds']=round(time.perf_counter()-callback_started,3)
                            if 'medium' in tiers:
                                medium_future=next(future for future,tier_name in futures.items() if tier_name=='medium')
                                payload['medium_completed_before_callback_return']=medium_future.done()
                            save(directory/'low_partial_available.json',payload)
                except (OSError,json.JSONDecodeError,TypeError):
                    # The pipeline's atomic replace may be in progress; retry
                    # on the next short wait without touching its output.
                    pass
            done,pending=wait(pending,timeout=0.1,return_when=FIRST_COMPLETED)
            for future in done:
                tier=futures[future]
                try:
                    tier_results[tier]=future.result()
                except Exception as exc:
                    tier_results[tier]=dict(tier=tier,model=f'gemini-3.8-flash-{tier}',status='FAILED',
                                            request_may_have_been_sent=True,error=f'{type(exc).__name__}: {exc}')
    usable={tier:result for tier,result in tier_results.items() if result.get('text')}
    statuses={tier:result.get('status','FAILED') for tier,result in tier_results.items()}
    status='COMPLETED' if len(usable)==len(tiers) else ('PARTIAL' if usable else 'FAILED')

    # Save individual tier receipt file
    for tier, res in tier_results.items():
        save(directory/f'receipt_{tier}.json', res)

    master_receipt_path = directory/'receipt.json'
    master_receipt = dict(provider='agy',mode='fast-ja-adaptive',window_id=window_id,
                          status=status,tiers=dict(tier_results),
                          tier_statuses=dict(statuses),start_ms=start_ms,end_ms=end_ms,crop=crop,
                          elapsed_seconds=round(time.perf_counter()-started,3),
                          chunk_duration_seconds=chunk_duration,overlap_seconds=overlap,
                          audio_verified=False,human_accepted=False)
    if master_receipt_path.is_file():
        try:
            prev = json.loads(master_receipt_path.read_text())
            prev_tiers = prev.get('tiers') or {}
            prev_statuses = prev.get('tier_statuses') or {}
            master_receipt['tiers'] = dict(prev_tiers, **tier_results)
            master_receipt['tier_statuses'] = dict(prev_statuses, **statuses)
        except Exception:
            pass
    if 'low' in master_receipt['tiers']:
        master_receipt['low_partial_path'] = str((pipeline_out/'low'/'transcript_partial.json').resolve()) if (pipeline_out/'low'/'transcript_partial.json').is_file() else None
    if (directory/'low_partial_available.json').is_file():
        master_receipt['low_partial_available_event'] = str((directory/'low_partial_available.json').resolve())
    save(master_receipt_path, master_receipt)
    all_usable = {tier: res for tier, res in master_receipt['tiers'].items() if res.get('text')}
    if not all_usable:
        detail={tier:result.get('error') for tier,result in tier_results.items()}
        raise RuntimeError(f'No Fast-JA tier returned usable output ({detail}); inspect tier logs; do not auto-retry')
    raw=dict(provider='agy',mode='fast-ja-adaptive',timing='untimed',tiers=master_receipt['tiers'],
             audio_sha256=crop['audio_sha256'],start_ms=start_ms,end_ms=end_ms,
             audio_verified=False,human_accepted=False)
    save(directory/'raw.json',raw)
    return dict(provider='agy',mode='fast-ja-adaptive',timing='untimed',tiers=master_receipt['tiers'],
                tier_texts={tier:result['text'] for tier,result in all_usable.items()},
                text='\n'.join(f'[{tier.upper()}]\n{result["text"]}' for tier,result in sorted(all_usable.items())),
                status=master_receipt['status'],start_ms=start_ms,end_ms=end_ms,audio_verified=False,human_accepted=False,
                low_partial_path=master_receipt.get('low_partial_path'),raw_file=str((directory/'raw.json').resolve()),
                receipt_file=str((directory/'receipt.json').resolve()))


def worker(audio,out,origin,phase):
    import numpy as np
    import sherpa_onnx
    model = ROOT/'projects/m2_parakeet_ja_pilot_2026-10-27/models/sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8'
    if sha(model/'model.int8.onnx')!='3addd00ef5bd1742078389e540b77394e4a508bdf2f4c9ad1b4a76d93e76598e':
        raise ValueError('Cached model hash mismatch')
    recognizer = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(model=str(model/'model.int8.onnx'),tokens=str(model/'tokens.txt'),
        num_threads=8,sample_rate=16000,feature_dim=80,decoding_method='greedy_search',provider='cpu')
    with wave.open(audio,'rb') as f:
        pcm = f.readframes(f.getnframes())
    samples = np.frombuffer(pcm,dtype='<i2').astype(np.float32)/32768
    # A short head keeps complete coverage while moving later boundaries by 5s.
    cuts = [0]+list(range(phase*16000,len(samples),15*16000)) if phase else list(range(0,len(samples),15*16000))
    cuts = sorted(set(cuts+[len(samples)]))
    chunks = []
    for i,(a,b) in enumerate(zip(cuts,cuts[1:])):
        stream = recognizer.create_stream()
        stream.accept_waveform(16000,samples[a:b])
        recognizer.decode_stream(stream)
        chunks.append(dict(index=i,start_ms=origin+a//16,end_ms=origin+b//16,text=stream.result.text,
                           pcm_sha256=hashlib.sha256(pcm[a*2:b*2]).hexdigest()))
    save(out,dict(provider='parakeet',text=''.join(c['text'] for c in chunks),chunks=chunks,
        phase_seconds=phase,chunk_seconds=15,audio_sha256=sha(audio),model_sha256=sha(model/'model.int8.onnx'),
        audio_verified=False,actual_execution=True))


if __name__=='__main__' and len(sys.argv)>1 and sys.argv[1]=='--worker':
    worker(sys.argv[2],sys.argv[3],int(sys.argv[4]),int(sys.argv[5]))
