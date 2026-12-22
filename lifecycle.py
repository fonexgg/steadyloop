"""Detached startup with an explicit controller-ready receipt."""

import json
import fcntl
import os
from pathlib import Path
import subprocess
import signal
import sys
import time
import uuid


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
