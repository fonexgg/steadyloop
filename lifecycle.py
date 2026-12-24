"""Detached startup with an explicit controller-ready receipt."""

import contextlib
import json
import fcntl
import os
from pathlib import Path
import re
import subprocess
import signal
import sys
import time
import uuid

from state import atomic_write


def active(config):
    path = config.runtime / "active.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or type(value.get("pid")) is not int or value["pid"] <= 0:
            return None
        os.kill(value["pid"], 0)
        fd = os.open(config.runtime / "controller.lock", os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return value
            return None
    except (FileNotFoundError, ProcessLookupError, PermissionError, KeyError, ValueError, OSError):
        return None


_PAUSE_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def _pause_path(runtime):
    return Path(runtime) / "PAUSE"


@contextlib.contextmanager
def pause_mutation_lock(runtime):
    """Serialize PAUSE changes with controller startup and exit publication."""
    path = Path(runtime) / "pause.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _active_for_run(config, expected_run_id=None):
    receipt = active(config)
    if not receipt:
        raise ValueError("no active controller is running")
    if expected_run_id is not None:
        if not isinstance(expected_run_id, str) or not expected_run_id:
            raise ValueError("invalid expected run identity")
        if receipt.get("token") != expected_run_id:
            raise ValueError("active controller run changed; retry the action against the current run")
    return receipt


def read_pause(runtime):
    """Read a validated run-scoped pause request without changing it."""
    path = _pause_path(runtime)
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("pause request must be a regular file")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"invalid pause request: {error}") from error
    if not isinstance(raw, dict):
        raise ValueError("invalid pause request: expected an object")
    run_id = raw.get("run_id")
    requested_ms = raw.get("requested_ms")
    owner = raw.get("owner", "operator")
    if not isinstance(run_id, str) or not 1 <= len(run_id) <= 128:
        raise ValueError("invalid pause request: run_id must be a nonempty string")
    if type(requested_ms) is not int or requested_ms < 0:
        raise ValueError("invalid pause request: requested_ms must be epoch milliseconds")
    if not isinstance(owner, str) or not _PAUSE_OWNER_RE.fullmatch(owner):
        raise ValueError("invalid pause request: invalid owner")
    return {"run_id": run_id, "requested_ms": requested_ms, "owner": owner}


def _request_pause_locked(config, owner="operator", expected_run_id=None):
    """Request a phase-boundary pause while pause_mutation_lock is held."""
    if not isinstance(owner, str) or not _PAUSE_OWNER_RE.fullmatch(owner):
        raise ValueError("invalid pause owner")
    receipt = _active_for_run(config, expected_run_id)
    run_id = receipt.get("token")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("active controller has no valid run identity")
    if (config.runtime / "STOP").exists():
        raise ValueError("stop was already requested; pause cannot replace it")
    existing = read_pause(config.runtime)
    if existing:
        if existing["run_id"] != run_id:
            raise ValueError("pause request belongs to a different run")
        return receipt, False
    if expected_run_id is not None:
        # Revalidate under pause_mutation_lock; controller startup and exit
        # publish their identity changes under that same lock.
        receipt = _active_for_run(config, expected_run_id)
        run_id = receipt.get("token")
    atomic_write(_pause_path(config.runtime), json.dumps({
        "run_id": run_id,
        "requested_ms": int(time.time() * 1000),
        "owner": owner,
    }) + "\n")
    return receipt, True


def request_pause(config, owner="operator", expected_run_id=None):
    """Request a phase-boundary pause; success does not mean already paused."""
    with pause_mutation_lock(config.runtime):
        return _request_pause_locked(config, owner, expected_run_id)


def _resume_pause_locked(config, owner=None, expected_run_id=None):
    """Remove a matching pause request while pause_mutation_lock is held."""
    if owner is not None and (not isinstance(owner, str) or not _PAUSE_OWNER_RE.fullmatch(owner)):
        raise ValueError("invalid pause owner")
    receipt = _active_for_run(config, expected_run_id)
    if (config.runtime / "STOP").exists():
        raise ValueError("stop was already requested; resume cannot clear it")
    existing = read_pause(config.runtime)
    if not existing:
        return receipt, False
    if existing["run_id"] != receipt.get("token"):
        raise ValueError("pause request belongs to a different run")
    if owner is not None and existing["owner"] != owner:
        raise ValueError(f"pause is owned by {existing['owner']}, not {owner}")
    if expected_run_id is not None:
        receipt = _active_for_run(config, expected_run_id)
    _pause_path(config.runtime).unlink()
    return receipt, True


def resume_pause(config, owner=None, expected_run_id=None):
    """Remove a matching pause request without starting or stopping a process."""
    with pause_mutation_lock(config.runtime):
        return _resume_pause_locked(config, owner, expected_run_id)


def request_stop(config, immediate=False, expected_run_id=None):
    """Request a run-scoped stop while controller handoff is serialized."""
    with pause_mutation_lock(config.runtime):
        receipt = active(config)
        if not receipt:
            if expected_run_id is not None:
                raise ValueError("no active controller is running; the expected run may have exited")
            return None
        if expected_run_id is not None:
            receipt = _active_for_run(config, expected_run_id)
        run_id = receipt.get("token")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("active controller has no valid run identity")
        atomic_write(config.runtime / "STOP", json.dumps({
            "immediate": bool(immediate),
            "run_id": run_id,
        }) + "\n")
        return receipt


def clear_stop(runtime, run_id=None, *, _locked=False):
    """Clear a legacy or matching run's STOP without erasing a replacement's."""
    if not _locked:
        with pause_mutation_lock(runtime):
            return clear_stop(runtime, run_id, _locked=True)
    path = Path(runtime) / "STOP"
    if not path.exists() or path.is_symlink() or not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict) and run_id is not None:
        stop_run_id = raw.get("run_id")
        if isinstance(stop_run_id, str) and stop_run_id and stop_run_id != run_id:
            return False
    path.unlink(missing_ok=True)
    return True


def clear_pause(runtime, run_id=None, *, _locked=False):
    """Clear a valid request at startup, or only the exiting run's request."""
    if not _locked:
        with pause_mutation_lock(runtime):
            return clear_pause(runtime, run_id, _locked=True)
    existing = read_pause(runtime)
    if not existing or (run_id is not None and existing["run_id"] != run_id):
        return False
    _pause_path(runtime).unlink()
    return True


def pause_status(runtime, receipt):
    """Return (pausing|paused|resuming|running, matching request)."""
    if not receipt:
        return "idle", None
    request = read_pause(runtime)
    matching = request if request and request["run_id"] == receipt.get("token") else None
    if receipt.get("pause_state") == "paused":
        return ("paused" if matching else "resuming"), matching
    return ("pausing" if matching else "running"), matching


def start(config, agent=None, watch=False, max_items=0):
    if active(config):
        raise ValueError("the controller is already running; inspect status instead of starting another")
    config.validate_run()
    token = uuid.uuid4().hex
    command = [sys.executable, str(Path(__file__).with_name("run.py")), "--config", str(config.path), "run"]
    if watch:
        command += ["--watch"]
    if max_items:
        command += ["--max-items", str(max_items)]
    if agent:
        command += ["--agent", agent]
    env = os.environ.copy()
    env["STEADYLOOP_START_TOKEN"] = token
    log = config.runtime / "startup.log"
    if log.is_symlink():
        raise ValueError("startup log cannot be a symlink")
    with log.open("wb") as output:
        child = subprocess.Popen(
            command, cwd=config.root, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT, start_new_session=True, env=env,
        )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        receipt = active(config)
        if receipt and receipt.get("token") == token:
            return receipt
        if child.poll() is not None:
            detail = log.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise ValueError(f"controller exited before startup was confirmed (exit {child.returncode}): {detail}")
        time.sleep(0.05)
    os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=3)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
    raise ValueError(f"controller did not confirm startup; inspect {log}")


def wait_for_exit(config, store, token, attention=False, after_event=0):
    while True:
        result = store.run_result(token)
        if result is None:
            raise ValueError("unknown or expired run identity; inspect status for this project copy")
        receipt = active(config)
        if not receipt or receipt.get("token") != token:
            result = store.run_result(token)
            if result is None:
                raise ValueError("run identity expired while waiting; inspect status")
            if result["outcome"] == "running":
                result.update(
                    outcome="lost",
                    detail="Controller disappeared without an exit record; inspect status and worker locks.",
                )
            result["pending_approvals"] = [
                dict(row) for row in store.db.execute(
                    "SELECT id,title FROM items WHERE status='proposed' ORDER BY priority,id"
                )
            ]
            result["quarantined"] = [
                {
                    "label": ("P" if row["kind"] == "problem" else "I") + f"-{row['id']:05d}",
                    "title": row["title"],
                    "blocker_kind": row["blocker_kind"],
                    "quarantine_ref": row["quarantine_ref"],
                }
                for row in store.db.execute(
                    "SELECT id,kind,title,blocker_kind,quarantine_ref FROM items "
                    "WHERE status='blocked' AND blocker_kind != '' ORDER BY priority,id"
                )
            ]
            return result
        if attention:
            events = [
                dict(row) for row in store.db.execute(
                    """SELECT events.* FROM events
                    JOIN items ON items.id=events.item_id
                    WHERE events.id>? AND events.kind='approval' AND items.status='proposed'
                    ORDER BY events.id""",
                    (after_event,),
                )
            ]
            if events:
                return {
                    "token": token, "outcome": "attention",
                    "detail": "Operator approval needed; controller continues eligible work.",
                    "events": events, "after_event": events[-1]["id"],
                    "next_action": "After handling this notice, re-arm the same wait command with this after_event cursor.",
                }
        time.sleep(1)
