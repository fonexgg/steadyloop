"""Native CLI transports. Model output is data, never executable controller input."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from install import write_file
from protocol import ReportConflict, ReviewConflict, parse_report, read_report, parse_clarification


DRIVERS = ("hermes",)
MAX_REPORT = 131072
MAX_EVENT = 8 * 1024 * 1024
REPORT_REJECTED = 65
REPORT_CONFLICT = 66
AGENT_BUDGET = 68
AGENT_FAILED = 69
AGENT_TRANSIENT = 75

_TRANSIENT_PATTERNS = (
    "429", "rate limit", "rate_limit", "too many requests", "overloaded",
    "502", "503", "504", "529", "bad gateway", "service unavailable",
    "gateway timeout", "connection reset", "econnreset", "broken pipe",
    "temporarily unavailable", "timed out", "read timeout", "connection aborted",
)
_BUDGET_PATTERNS = (
    "iteration budget exhausted", "ran out of steps", "max_iterations", "max_turns",
)
_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.DOTALL | re.IGNORECASE)
_SESSION_LINE_RE = re.compile(r"^\s*(?:Session|session_id):\s*(\S+)")
_HERMES_RUNTIME_CACHE = {}


class _Terminated(BaseException):
    pass


class AgentFailure(ValueError):
    def __init__(self, message, terminal, *, transient=False, budget=False):
        super().__init__(message)
        self.terminal = terminal
        self.transient = transient
        self.budget = budget


def is_transient_error(message):
    text = str(message or "").casefold()
    return any(marker in text for marker in _TRANSIENT_PATTERNS)


def is_budget_exhausted(terminal):
    if not isinstance(terminal, dict):
        return False
    if terminal.get("finish_reason") in {"max_iterations", "max_turns"}:
        return True
    err = str(terminal.get("error") or "").casefold()
    if any(marker in err for marker in _BUDGET_PATTERNS):
        return True
    text = str(terminal.get("text") or "").casefold()
    return any(marker in text for marker in _BUDGET_PATTERNS) and "{" not in text


def reject(report, category, error, response=None, session=None, selection=None):
    directory = report.parent / "rejections"
    if directory.is_symlink():
        raise ValueError("rejection directory cannot be a symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    text = response.encode("utf-8")[-MAX_REPORT:].decode("utf-8", errors="replace") if isinstance(response, str) else None
    record = {
        "run_id": os.environ["LOOP_RUN_ID"], "phase": os.environ["LOOP_PHASE"],
        "item_id": os.environ.get("LOOP_ITEM_ID", ""), "session_id": session,
        "category": category, "error": str(error)[:2000], "agent": selection,
        "time": int(dt.datetime.now().timestamp() * 1000), "response": text,
    }
    artifact = directory / f"{report.stem}-{uuid.uuid4().hex[:12]}.json"
    write_file(artifact, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode())
    metadata = {k: v for k, v in record.items() if k != "response"}
    metadata["artifact"] = str(artifact)
    encoded = (json.dumps(metadata, indent=2) + "\n").encode()
    write_file(report.with_suffix(".invalid.json"), encoded)
    write_file(report.parent / "last-rejection.json", encoded)
    write_file(report.parent / "last-invalid-response.txt", (text if text is not None else "No final response was received.\n").encode())
    print(f"{category}: {error}; evidence: {artifact}", file=sys.stderr)


def doctor(driver, profile=None, env=None):
    path_value = (env or os.environ).get("PATH")
    executable = shutil.which(driver, path=path_value)
    if not executable:
        raise ValueError(f"{driver} is not on PATH")
    args = [executable, *(["-p", profile] if profile else []), "chat", "--help"]
    result = subprocess.run(args, capture_output=True, text=True, timeout=30, env=env)
    flags = ("--query-file", "--format", "stream-json", "--oneshot", "--resume", "--in")
    if result.returncode or any(flag not in result.stdout for flag in flags):
        raise ValueError(f"{driver} does not expose the required noninteractive interface; inspect {' '.join(args)}")
    return f"{driver}: required CLI options available at {executable} (provider access not tested)"


def _hermes_runtime(env=None):
    path_val = (env or os.environ).get("PATH", "")
    exe = shutil.which("hermes", path=path_val)
    if not exe:
        return None
    if exe in _HERMES_RUNTIME_CACHE:
        return _HERMES_RUNTIME_CACHE[exe]
    try:
        res = subprocess.run(
            [exe, "--print-runtime-command"],
            capture_output=True, text=True, timeout=5, env=env,
        )
        if res.returncode == 0 and res.stdout.strip().startswith("["):
            cmd = json.loads(res.stdout)
            if isinstance(cmd, list) and len(cmd) >= 4 and isinstance(cmd[0], str):
                match = re.search(r"sys\.path\.insert\(0,\s*'([^']+)'\)", cmd[3])
                if match:
                    info = (cmd[0], match.group(1))
                    _HERMES_RUNTIME_CACHE[exe] = info
                    return info
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    _HERMES_RUNTIME_CACHE[exe] = None
    return None


def _profile_hermes_home(profile, env=None):
    if profile and profile != "default":
        return str(Path.home() / ".hermes" / "profiles" / profile)
    existing = (env or os.environ).get("HERMES_HOME")
    if existing and not profile:
        return existing
    return str(Path.home() / ".hermes")


def interrupt_hermes_session(session_id, profile=None, env=None, timeout=8):
    """Best-effort gateway session.interrupt so timed-out or stopped workers cannot keep editing files."""
    if not session_id or not isinstance(session_id, str):
        return False
    runtime = _hermes_runtime(env=env)
    if not runtime:
        return False
    py_exe, repo_root = runtime
    script = (
        "import asyncio, sys\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "import hermes_bootstrap\n"
        "from hermes_cli.gateway_client import connect_gateway\n"
        "async def _run():\n"
        "    async with connect_gateway(sessions_only=True) as client:\n"
        f"        snap = await client.rpc('session.resume', session_id={session_id!r})\n"
        "        gen = snap.get('execution_generation')\n"
        f"        await client.rpc('session.interrupt', session_id={session_id!r}, execution_generation=gen)\n"
        "asyncio.run(_run())\n"
    )
    proc_env = dict(env or os.environ)
    proc_env["HERMES_HOME"] = _profile_hermes_home(profile, env=proc_env)
    proc_env.pop("PYTHONHOME", None)
    proc_env.pop("PYTHONPATH", None)
    try:
        res = subprocess.run(
            [py_exe, "-I", "-c", script],
            env=proc_env, capture_output=True, text=True,
            timeout=timeout, start_new_session=True,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _pump_stderr(stream, live_session):
    try:
        for raw in iter(stream.readline, b""):
            text = raw.decode("utf-8", errors="replace")
            match = _SESSION_LINE_RE.match(text)
            if match:
                live_session["id"] = match.group(1)
            sys.stderr.write(text)
            sys.stderr.flush()
    except (OSError, ValueError):
        pass


def probe(driver, profile=None, provider=None, model=None, reasoning=None, env=None, max_turns=None):
    """Run a minimal read-only CLI probe to verify provider/model routing."""
    if driver != "hermes":
        raise ValueError(f"unsupported probe driver: {driver}")
    command = cli_command(model=model, reasoning=reasoning, profile=profile, provider=provider, max_turns=max_turns)
    proc_env = {
        key: value for key, value in (env or os.environ).items()
        if not key.startswith("HERMES_KANBAN_")
        and key not in {"HERMES_TURN_AUTHOR", "HERMES_QUIET_TURN_REPORT_FILE"}
    }
    child = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=proc_env,
    )
    try:
        if child.stdin is None or child.stdout is None or child.stderr is None:
            raise ValueError("probe subprocess pipes unavailable")
        child.stdin.write(b"Reply with exactly: PROBE_OK\n")
        child.stdin.close()
        terminal = hermes_result(child.stdout, forbid_tools=True)
        code = child.wait(timeout=60)
        if code != 0:
            raise ValueError(f"probe exited {code}")
        text = (terminal.get("text") or "").strip()
        if "PROBE_OK" not in text:
            raise ValueError(f"probe returned unexpected text: {text[:120]!r}")
        return f"probe OK: profile={profile or 'default'} provider={provider or 'default'} model={model or 'default'}"
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if child.stdout is not None:
            child.stdout.close()
        if child.stderr is not None:
            child.stderr.close()


def cli_command(model=None, reasoning=None, profile=None, resume=None, provider=None, max_turns=None):
    result = ["hermes", *(["-p", profile] if profile else []),
              "chat", "--query-file", "-", "--format", "stream-json", "--oneshot"]
    if provider:
        result += ["--provider", provider]
    if model:
        result += ["--model", model]
    if reasoning:
        result += ["--reasoning", reasoning]
    if max_turns and int(max_turns) > 0:
        result += ["--max-turns", str(int(max_turns))]
    if resume:
        result += ["--resume", resume, "--in", str(Path.cwd())]
    return result


def _scan_json_objects(text):
    """Return list of (raw_substring, parsed_dict) for top-level JSON objects in text."""
    decoder = json.JSONDecoder()
    found = []
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find("{", pos)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(obj, dict):
            found.append((text[start:end], obj))
            pos = end
        else:
            pos = start + 1
    return found


def final_json(text, expected_identity=None):
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_REPORT:
        raise ValueError("final response is missing or exceeds 128 KiB")
    stripped = text.strip()
    lines = stripped.splitlines()
    if len(lines) >= 3 and lines[0].strip().lower() in {"```", "```json"} and lines[-1].strip() == "```":
        stripped = "\n".join(lines[1:-1]).strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        return stripped
    if value is not None:
        raise ValueError("final response must be a JSON object")

    # Fallback: extract one unambiguous JSON object from fenced block or surrounding prose.
    candidates = []
    for match in _FENCE_RE.finditer(text):
        block = match.group(1).strip()
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            candidates.append((block, parsed))
    if not candidates:
        candidates = _scan_json_objects(text)

    if expected_identity and len(candidates) > 1:
        run_id, phase, _item_id = expected_identity
        matched = [
            item for item in candidates
            if item[1].get("run_id") == run_id and item[1].get("phase") == phase
        ]
        if len(matched) == 1:
            print("agents: extracted JSON report from surrounding text", file=sys.stderr, flush=True)
            return matched[0][0]
    if len(candidates) == 1:
        print("agents: extracted JSON report from surrounding text", file=sys.stderr, flush=True)
        return candidates[0][0]
    if len(candidates) > 1:
        raise ValueError("final response contains multiple JSON objects; return exactly one report object")
    raise ValueError("final response is not JSON; put policy reviews and summaries inside the report's JSON fields")


def _tool_target(event):
    args = event.get("input") or event.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return args.strip()[:72]
    if not isinstance(args, dict):
        return ""
    for key in ("path", "file_path", "command", "pattern", "query", "url", "name"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            compact = " ".join(val.split())
            return compact[:72] + ("..." if len(compact) > 72 else "")
    return ""


def hermes_result(stream, forbid_tools=False, telemetry=None, live_session=None):
    result = None
    session = None
    tool_calls = 0
    last_tool = ""
    last_emit = time.monotonic()
    while True:
        raw = stream.readline(MAX_EVENT + 1)
        if not raw:
            break
        if len(raw) > MAX_EVENT:
            raise AgentFailure(f"Hermes event exceeds {MAX_EVENT // (1024 * 1024)} MiB", {"session_id": session})
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            snippet = raw.decode("utf-8", errors="replace").strip()[:200]
            print(f"hermes stdout (non-JSON): {snippet}", file=sys.stderr, flush=True)
            last_emit = time.monotonic()
            continue
        if not isinstance(event, dict):
            raise AgentFailure("Hermes event must be an object", {"session_id": session})
        if isinstance(event.get("session_id"), str) and event["session_id"]:
            session = event["session_id"]
            if live_session is not None:
                live_session["id"] = session
        etype = event.get("type")
        if etype == "result":
            if result is not None:
                raise AgentFailure("Hermes emitted more than one terminal result", {"session_id": session})
            result = event
        elif etype == "tool_use":
            if forbid_tools:
                raise ReportConflict(
                    "report repair attempted a tool call; recovery is report-only",
                    terminal={"session_id": session},
                )
            tool_calls += 1
            name = event.get("name", "unknown")
            target = _tool_target(event)
            last_tool = f"{name}({target})" if target else name
            print(f"hermes tool #{tool_calls}: {last_tool}", file=sys.stderr, flush=True)
            last_emit = time.monotonic()
        elif etype == "tool_result":
            name = event.get("name", "unknown")
            ms = event.get("duration_ms")
            dur = f" ({ms}ms)" if isinstance(ms, (int, float)) else ""
            err_flag = " ERROR" if event.get("is_error") else ""
            print(f"hermes tool_done #{tool_calls}: {name}{dur}{err_flag}", file=sys.stderr, flush=True)
            last_emit = time.monotonic()
        elif etype == "text":
            now_mono = time.monotonic()
            if now_mono - last_emit >= 15:
                print("hermes streaming...", file=sys.stderr, flush=True)
                last_emit = now_mono
    if telemetry is not None:
        telemetry["tool_calls"] = tool_calls
        telemetry["last_tool"] = last_tool
        if isinstance(result, dict):
            for key in ("usage", "cost", "turns", "finish_reason", "model"):
                if key in result and result[key] is not None:
                    telemetry[key] = result[key]
    if result is None:
        raise AgentFailure("Hermes exited without a terminal result", {"session_id": session})
    if not result.get("session_id") and session:
        result = {**result, "session_id": session}
    if is_budget_exhausted(result):
        raise AgentFailure("Hermes exhausted its iteration/turn budget before emitting a report", result, budget=True)
    if type(result.get("exit_code")) is not int or result["exit_code"] != 0 or result.get("error"):
        msg = f"Hermes failed: {result.get('error') or result.get('exit_code')}"
        raise AgentFailure(msg, result, transient=is_transient_error(msg))
    return result


def local_stamp(value, seconds=True):
    """Render an epoch-millisecond stamp as local Finnish time: d.m.yyyy HH:MM[:SS].

    Stamps are stored as epoch integers, so no date format is ever persisted. This
    is the only way a time reaches a person, a log line, or a JSON payload.
    """
    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        numeric = float(value)
        if numeric <= 0:
            return ""
        moment = dt.datetime.fromtimestamp(numeric / 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    if seconds:
        return f"{moment.day}.{moment.month}.{moment.year} {moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
    return f"{moment.day}.{moment.month}.{moment.year} {moment.hour:02d}:{moment.minute:02d}"


def _write_telemetry(telemetry):
    target = os.environ.get("LOOP_TELEMETRY")
    if not target:
        return
    try:
        write_file(Path(target), (json.dumps(telemetry, ensure_ascii=False) + "\n").encode("utf-8"))
    except (ValueError, OSError):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", choices=DRIVERS)
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--reasoning")
    parser.add_argument("--profile")
    parser.add_argument("--max-turns", type=int, default=0)
    parser.add_argument("--resume")
    parser.add_argument("--doctor", action="store_true")
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    report, terminal = None, None
    telemetry = {"tool_calls": 0, "last_tool": ""}
    live_session = {"id": args.resume or None}
    selection = {key: getattr(args, key) for key in ("profile", "provider", "model", "reasoning")}
    if args.max_turns:
        selection["max_turns"] = args.max_turns
    try:
        if args.doctor:
            print(doctor(args.driver, args.profile))
            return 0
        if args.probe:
            print(probe(args.driver, args.profile, args.provider, args.model, args.reasoning))
            return 0
        report = Path(os.environ["LOOP_REPORT"])
        lock_fds = tuple(json.loads(os.environ.get("LOOP_LOCK_FDS", "[]")))
        if any(type(fd) is not int or fd < 3 for fd in lock_fds):
            raise ValueError("invalid inherited controller lock descriptors")
        command = cli_command(args.model, args.reasoning, args.profile, args.resume, args.provider, args.max_turns)
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("HERMES_KANBAN_")
            and key not in {"HERMES_TURN_AUTHOR", "HERMES_QUIET_TURN_REPORT_FILE"}
        }

        def _on_term(_signum, _frame):
            raise _Terminated("terminated by controller")

        signal.signal(signal.SIGTERM, _on_term)
        signal.signal(signal.SIGINT, _on_term)
        child = subprocess.Popen(
            command, stdin=sys.stdin.buffer, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=lock_fds, env=env,
        )
        stderr_thread = threading.Thread(target=_pump_stderr, args=(child.stderr, live_session), daemon=True)
        stderr_thread.start()
        try:
            terminal = hermes_result(
                child.stdout, forbid_tools=bool(args.resume), telemetry=telemetry, live_session=live_session,
            )
            code = child.wait()
            stderr_thread.join(timeout=2)
            if code:
                raise AgentFailure(f"Hermes process exited {code}", terminal)
            response = terminal.get("text")
            identity = (os.environ["LOOP_RUN_ID"], os.environ["LOOP_PHASE"], os.environ.get("LOOP_ITEM_ID", ""))
            try:
                result = final_json(response, expected_identity=identity)
                expected = json.loads(Path(os.environ["LOOP_SCHEMA"]).read_text(encoding="utf-8"))
                original_path = os.environ.get("LOOP_CLARIFICATION")
                if original_path:
                    original = read_report(Path(original_path), expected, check_verdict=False)
                    accepted = parse_clarification(result.encode("utf-8"), expected, original)
                    result = json.dumps(accepted, ensure_ascii=False, separators=(",", ":"))
                else:
                    accepted = parse_report(result.encode("utf-8"), expected)
                    result = json.dumps(accepted, ensure_ascii=False, separators=(",", ":"))
            except ValueError as error:
                category = (
                    "report_conflict" if isinstance(error, ReportConflict)
                    else "review_conflict" if isinstance(error, ReviewConflict)
                    else "report_format"
                )
                reject(report, category, error, response, terminal.get("session_id"), selection)
                _write_telemetry(telemetry)
                return REPORT_CONFLICT if isinstance(error, ReportConflict) else REPORT_REJECTED
            with report.open("x", encoding="utf-8") as handle:
                handle.write(result)
            _write_telemetry(telemetry)
            return 0
        finally:
            if child.poll() is None:
                sid = live_session.get("id") or (terminal.get("session_id") if isinstance(terminal, dict) else None)
                if sid and interrupt_hermes_session(sid, args.profile, env=env):
                    print(f"agents: interrupted gateway session {sid}", file=sys.stderr, flush=True)
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            if child.stdout is not None:
                child.stdout.close()
            stderr_thread.join(timeout=1)
            if child.stderr is not None:
                child.stderr.close()
    except _Terminated:
        _write_telemetry(telemetry)
        return 143
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        _write_telemetry(telemetry)
        if report is not None:
            terminal = getattr(error, "terminal", terminal) or {}
            is_conflict = isinstance(error, ReportConflict)
            is_budget = getattr(error, "budget", False)
            is_transient = getattr(error, "transient", False)
            category = (
                "report_conflict" if is_conflict
                else "budget_exhausted" if is_budget
                else "transient_failure" if is_transient
                else "agent_failure"
            )
            try:
                reject(report, category, error, terminal.get("text"), terminal.get("session_id") or args.resume, selection)
            except (ValueError, KeyError, OSError) as diagnostic_error:
                print(f"Could not retain rejection: {diagnostic_error}", file=sys.stderr)
            if is_conflict:
                return REPORT_CONFLICT
            if is_budget:
                return AGENT_BUDGET
            if is_transient:
                return AGENT_TRANSIENT
            return AGENT_FAILED
        print(f"SteadyLoop agent: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
