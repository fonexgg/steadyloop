#!/usr/bin/env python3
"""Persistent implementation, verification, gap analysis, and ideation using fresh CLI workers."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

import agents
import install as distribution
import lifecycle
import workspace
from protocol import (
    CAPS, parse_report, read_report, schema, validate_clarification,
    clarification_schema, parse_clarification,
)
from state import (
    Blocked, Config, DISCOVERY_LENSES, EFFORT, IMPACT, LENSES, PRIORITY, RISK, STATUSES,
    Store, Stopped, TERMINAL, TIME_COLUMNS, TIME_KEYS, WorkspaceChanged, argv,
    atomic_write, changed, controller_lock, digest, discovery_slices,
    display_times, epoch, item_identity, line, log_text, now, relative_path,
    snapshot, write_log,
)


REPORT_CAPS_HINT = (
    f"Length caps: summary<={CAPS['summary']}, each evidence/coverage.detail<={CAPS['detail']}, "
    f"next_hypothesis<={CAPS['text']}, area<={CAPS['area']}, outcome<={CAPS['outcome']}, "
    f"title<={CAPS['title']}, findings<={CAPS['findings']}."
)

_TOOL_LINE_RE = re.compile(r"hermes tool #(\d+): ([^\r\n]+)")
_SESSION_LINE_RE = re.compile(r"(?:^|[\r\n])\s*(?:Session|session_id):\s*(\S+)")
_ITEM_LABEL_RE = re.compile(r"\b([PI]-\d{1,6})\b")
_SKIP_RE = re.compile(
    r"(#\[ignore\b|\.(?:skip|only)\s*\(|\bx(?:it|test|describe)\s*\(|"
    r"@(?:unittest|pytest\.mark)\.skip\b|\bt\.Skip\s*\()"
)
_SUPPRESS_RE = re.compile(
    r"(eslint-disable|@ts-ignore|@ts-expect-error|#\s*noqa\b|#\s*type:\s*ignore\b|#\[allow\()"
)
_SWALLOW_RE = re.compile(r"(except\s*:\s*pass\b|catch\s*\([^)]*\)\s*\{\s*\})")
_TEST_PATH_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(\.|_)(test|spec)\.[^/]+$", re.IGNORECASE)
_ASSERT_RE = re.compile(r"\b(assert|expect|assertEqual|assertTrue|assertFalse|assertRaises|assert_eq!|assert!)\b")


class ItemFailure(Blocked):
    """An item-scoped or discover-scoped failure that may be quarantined without halting other work."""

    def __init__(self, message, blocker_kind="item_failure"):
        super().__init__(message)
        self.blocker_kind = blocker_kind


def phase_prompt(text, phase):
    """Return the shared worker preamble plus only the active phase section."""
    sections = re.split(r"(?m)^(?=## )", text)
    if len(sections) <= 1:
        return text
    header = f"## {phase}"
    for section in sections[1:]:
        first = section.splitlines()[0].strip() if section else ""
        if first == header:
            return sections[0].rstrip() + "\n\n" + section.lstrip()
    return text


def scan_diff_guards(diff_text, changed_files):
    """Deterministically flag test skips, assertion removals, suppressions, and prod/test ratio."""
    flags = []
    prod_added = prod_removed = test_added = test_removed = deleted_assertions = 0
    current_file = ""
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:]
            continue
        if raw_line.startswith("--- ") or raw_line.startswith("@@"):
            continue
        is_test = bool(_TEST_PATH_RE.search(current_file))
        if raw_line.startswith("+"):
            body = raw_line[1:]
            if is_test:
                test_added += 1
            else:
                prod_added += 1
            if _SKIP_RE.search(body):
                flags.append(f"added test skip/ignore in {current_file}: {line(body, 120)}")
            if _SUPPRESS_RE.search(body):
                flags.append(f"added lint/type suppression in {current_file}: {line(body, 120)}")
            if _SWALLOW_RE.search(body):
                flags.append(f"added empty error handler in {current_file}: {line(body, 120)}")
        elif raw_line.startswith("-"):
            body = raw_line[1:]
            if is_test:
                test_removed += 1
                if _ASSERT_RE.search(body):
                    deleted_assertions += 1
            else:
                prod_removed += 1
    if deleted_assertions > 0 and test_added == 0:
        flags.append(f"removed {deleted_assertions} test assertion line(s) without adding new test lines")
    return {
        "changed_file_count": len(changed_files),
        "prod_lines": {"added": prod_added, "removed": prod_removed},
        "test_lines": {"added": test_added, "removed": test_removed},
        "deleted_test_assertions": deleted_assertions,
        "warnings": flags[:16],
    }


class Controller:
    def __init__(self, config, store, lock_fd=None):
        self.config = config
        self.store = store
        self.lock_fd = lock_fd
        self.interrupted = False
        self._watch_mode = False
        self._run_token = ""
        self._repo_map_cache = None

    def stop_requested(self, immediate=False):
        if self.interrupted:
            return True
        path = self.config.runtime / "STOP"
        if not path.exists():
            return False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return True
        if not isinstance(raw, dict):
            return True
        stop_run_id = raw.get("run_id")
        if (
            isinstance(stop_run_id, str) and stop_run_id and self._run_token
            and stop_run_id != self._run_token
        ):
            return False
        if not immediate:
            return True
        return bool(raw.get("immediate", False))

    def _pause_request(self, run_id):
        request = lifecycle.read_pause(self.config.runtime)
        if request and request["run_id"] != run_id:
            raise Blocked("pause request belongs to a different run")
        return request

    def _write_pause_receipt(self, receipt, paused):
        updated = dict(receipt)
        if paused:
            updated["pause_state"] = "paused"
            updated["paused_ms"] = now()
        else:
            updated.pop("pause_state", None)
            updated.pop("paused_ms", None)
        atomic_write(self.config.runtime / "active.json", json.dumps(updated) + "\n")
        receipt.clear()
        receipt.update(updated)

    def _wait_for_pause(self, receipt):
        """Wait at a stage boundary and return seconds spent paused."""
        run_id = receipt["token"]
        # STOP always wins, including when a checks stage returned early with
        # an inflight checkpoint and a PAUSE request is also present.
        if self.stop_requested():
            return 0.0
        try:
            request = self._pause_request(run_id)
        except (Blocked, ValueError):
            if self.stop_requested():
                return 0.0
            raise
        if not request or self.stop_requested():
            return 0.0
        current = self.store.get("current")
        if self.stop_requested():
            return 0.0
        if current and current.get("inflight"):
            raise Blocked("pause reached a phase boundary with an active worker; inspect the checkpoint")
        with self.store.db:
            self.store.put("current", current)
        if self.stop_requested():
            return 0.0
        self._write_pause_receipt(receipt, True)
        self.notice(f"paused run {run_id}; checkpoint saved and controller remains alive")
        started = time.monotonic()
        while not self.stop_requested() and self._pause_request(run_id):
            time.sleep(0.25)
        paused_for = time.monotonic() - started
        if not self.stop_requested():
            self._write_pause_receipt(receipt, False)
            self.notice(f"resumed run {run_id}")
        return paused_for

    def git(self, *args, required=True):
        if args[0] == "commit":
            outcome = self.execute(["git", *args], "git commit")
            result = subprocess.CompletedProcess(["git", *args], outcome["exit_code"], b"", outcome["tail"].encode())
        else:
            result = subprocess.run(
                ["git", *args], cwd=self.config.root, capture_output=True, timeout=60,
                env=self.config.effective_env(),
            )
        if required and result.returncode:
            raise Blocked(f"git {args[0]} failed: {result.stderr.decode(errors='replace')[-2000:]}")
        return result

    def head(self):
        try:
            result = self.git("rev-parse", "HEAD", required=False)
        except FileNotFoundError:
            if self.config.get("commit_on_pass", True):
                raise Blocked("git is required when commit_on_pass is enabled")
            return ""
        if result.returncode and self.config.get("commit_on_pass", True):
            raise Blocked("commit_on_pass requires a Git repository with an initial commit")
        return result.stdout.decode().strip() if result.returncode == 0 else ""

    def clean_start(self):
        if not self.head():
            return
        exclusions = []
        for name in sorted(self.config.excluded):
            if "/" in name:
                exclusions.extend([f":(exclude,glob){name}", f":(exclude,glob){name}/**"])
            else:
                exclusions.extend([f":(exclude,glob)**/{name}", f":(exclude,glob)**/{name}/**"])
        output = self.git(
            "status", "--porcelain=v1", "--untracked-files=all", "--",
            *(f":(literal){name}" for name in self.config.scope), *exclusions,
        ).stdout
        if output:
            accepted = self.store.get("accepted_workspace")
            if accepted and accepted == {"head": self.head(), "source": snapshot(self.config)}:
                return
            raise Blocked("scoped source has pre-existing changes; commit or move them yourself before starting a new item")

    def protected(self):
        """Raw file hashes for live mid-phase tamper detection."""
        paths = [self.config.home / name for name in (*distribution.CODE, "goal.md")]
        paths.append(self.config.path)
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.exists()}

    def policy_signature(self):
        """Canonical verification policy hash (excludes non-semantic operational knobs)."""
        paths = [self.config.home / name for name in (*distribution.CODE, "goal.md")]
        sig = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.exists()}
        sig["__policy__"] = digest(self.config.policy_data())
        return sig

    def guard(self):
        return {
            "source": snapshot(self.config),
            "protected": self.protected(),
            "head": self.head(),
            "dirty": self.dirty_paths(),
        }

    def dirty_paths(self):
        if not self.head():
            return []
        raw = self.git("diff", "--name-only", "-z", "HEAD", "--").stdout
        raw += self.git("ls-files", "--others", "--exclude-standard", "-z").stdout
        return sorted(set(raw.decode().strip("\0").split("\0")) - {""})

    def _safe_in_scope(self, area):
        try:
            return self.config.in_scope(area)
        except ValueError:
            return False

    def adopt_external(self, state, before):
        after = self.guard()
        if not before.get("head") or not after["head"] or self.git(
            "merge-base", "--is-ancestor", before["head"], after["head"], required=False
        ).returncode:
            raise Blocked("external Git history was rewritten; inspect and reconcile explicitly")
        paths = set(
            self.git("diff", "--name-only", "-z", before["head"], after["head"], "--")
            .stdout.decode().strip("\0").split("\0")
        ) - {""}
        inflight = state.get("inflight") or {}
        writing = inflight.get("phase") == "implement" and not inflight.get("report_only")
        if writing and any(self._safe_in_scope(path) for path in paths):
            raise Blocked(
                "HEAD changed inside configured scope during implementation; worker commits are forbidden; "
                "inspect and reconcile explicitly"
            )
        owned = set(before.get("dirty", [])) | set(after["dirty"]) | set(changed(state["baseline"], before["source"]))
        if paths & owned:
            raise Blocked("external commit overlaps worker or uncommitted paths; preserve work and reconcile explicitly")
        unexplained = set(changed(before["source"], after["source"])) - paths
        if unexplained and not writing:
            raise Blocked("uncommitted changes accompanied an external commit; ownership is ambiguous")
        if before["protected"] != after["protected"]:
            raise Blocked("controller policy changed alongside external commits")
        baseline = dict(state["baseline"])
        for path in paths:
            if path in after["source"]:
                baseline[path] = after["source"][path]
            else:
                baseline.pop(path, None)
        report_file = inflight.get("report")
        if report_file:
            candidate = Path(report_file)
            if candidate.parent == self.config.runtime and candidate.is_file() and not candidate.is_symlink():
                candidate.unlink()
        worked = (
            state["stage"] in {"checks", "verify", "commit"}
            or bool(state.get("implementation"))
            or bool(changed(baseline, after["source"]))
        )
        if writing and worked and not state.get("implementation"):
            state["implementation"] = {
                "summary": "Implementation interrupted by an external commit. Review the surviving change; no success is assumed."
            }
        state.update(
            head=after["head"], baseline=baseline, source=after["source"], dirty=after["dirty"],
            stage="checks" if state.get("item_id") and worked else "assess" if state.get("item_id") else "discover",
        )
        for key in ("inflight", "review", "checks", "checked_source"):
            state.pop(key, None)
        with self.store.db:
            self.store.put("current", state)
            self.store.event(
                "external_change", state.get("item_id"),
                "Adopted disjoint committed changes; discarded previous checks and review: " + ", ".join(sorted(paths)),
            )
        self.notice("external committed changes adopted; fresh verification required")

    def verify_guard(self, before, writable=False, state=None):
        after = self.guard()
        if after["protected"] != before["protected"]:
            raise Blocked("controller/configuration/board files changed during a phase; inspect and restore them before retry")
        if after["head"] != before["head"]:
            if state is not None:
                self.adopt_external(state, before)
                raise WorkspaceChanged()
            raise Blocked("Git HEAD changed outside the controller; inspect the worktree before retry")
        if not writable and after["source"] != before["source"]:
            raise Blocked("a read-only phase changed source; changes were preserved for inspection")
        return after

    def prune_logs(self):
        logs = self.config.runtime / "logs"
        logs.mkdir(mode=0o700, exist_ok=True)
        paths = sorted(logs.glob("*.log"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in paths[self.config.get("retained_logs", 24):]:
            if path.is_file() and not path.is_symlink():
                path.unlink()
        reports = sorted(self.config.runtime.glob("report-*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in reports[2:]:
            if path.is_file() and not path.is_symlink():
                path.unlink()
        directory = self.config.runtime / "rejections"
        if directory.is_symlink():
            raise Blocked("rejection directory cannot be a symlink")
        if directory.exists():
            rejections = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
            for path in rejections[self.config.get("retained_logs", 24):]:
                if path.is_file() and not path.is_symlink():
                    path.unlink()

    @staticmethod
    def kill_group(process, sig):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass

    def execute(
        self, command, label, timeout=0, prompt=None, extra_env=None, *,
        inactivity_timeout=0, progress_state=None, hermes_profile=None,
    ):
        log_dir = self.config.runtime / "logs"
        log_dir.mkdir(mode=0o700, exist_ok=True)
        log = log_dir / f"{time.time_ns()}-{uuid.uuid4().hex[:8]}.log"
        cap = self.config.get("log_tail_bytes", 65536)
        output = bytearray()
        env = self.config.effective_env(extra_env)
        env["LOOP_LOCK_FDS"] = json.dumps(list(self.lock_fd or ()))
        started = time.monotonic()
        last_activity = started
        last_progress_save = started
        live_tools = 0
        live_last_tool = ""
        live_session_id = ""
        aborted = False
        self.notice(label)
        with contextlib.ExitStack() as stack:
            stdin = stack.enter_context(prompt.open("rb")) if prompt else subprocess.DEVNULL
            process = subprocess.Popen(
                command, cwd=self.config.root, stdin=stdin,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                start_new_session=True,
                pass_fds=() if self.lock_fd is None else self.lock_fd,
            )
            selector = stack.enter_context(selectors.DefaultSelector())
            selector.register(process.stdout, selectors.EVENT_READ)
            flushed = started

            def drain(wait):
                nonlocal last_activity, live_tools, live_last_tool, live_session_id
                for key, _ in selector.select(timeout=wait):
                    data = os.read(key.fileobj.fileno(), 65536)
                    if data:
                        last_activity = time.monotonic()
                        output.extend(data)
                        del output[:-cap]
                        if progress_state is not None or hermes_profile is not None:
                            chunk_text = data.decode("utf-8", errors="ignore")
                            sess_matches = _SESSION_LINE_RE.findall(chunk_text)
                            if sess_matches:
                                live_session_id = sess_matches[-1]
                            if progress_state is not None:
                                matches = _TOOL_LINE_RE.findall(chunk_text)
                                if matches:
                                    live_tools = int(matches[-1][0])
                                    live_last_tool = matches[-1][1][:120]
                    else:
                        selector.unregister(key.fileobj)

            try:
                while True:
                    if self.stop_requested(immediate=True):
                        aborted = True
                        raise Stopped("active process interrupted; the checkpoint will be recovered on the next run")
                    now_mono = time.monotonic()
                    if timeout and now_mono - started > timeout:
                        aborted = True
                        raise ItemFailure(f"{label} exceeded its configured timeout ({timeout}s)", blocker_kind="timeout")
                    if inactivity_timeout and now_mono - last_activity > inactivity_timeout:
                        aborted = True
                        raise ItemFailure(
                            f"{label} produced no output for {inactivity_timeout}s (inactivity timeout)",
                            blocker_kind="timeout",
                        )
                    drain(0.2)
                    now_mono = time.monotonic()
                    if now_mono - flushed > 2:
                        write_log(log, log_text(output, cap))
                        flushed = now_mono
                    if progress_state is not None and now_mono - last_progress_save > 5:
                        inflight = progress_state.get("inflight")
                        if inflight is not None:
                            inflight["tool_calls"] = live_tools
                            inflight["last_tool"] = live_last_tool
                            inflight["elapsed_seconds"] = round(now_mono - started, 1)
                            if live_session_id:
                                inflight["session_id"] = live_session_id
                            self.store.save(progress_state)
                        last_progress_save = now_mono
                    if process.poll() is not None:
                        break
            finally:
                if process.poll() is None and aborted and hermes_profile is not None:
                    # Give agents.py SIGTERM first so it can send gateway session.interrupt cleanly.
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(process.pid, signal.SIGTERM)
                    grace = time.monotonic() + 8
                    while time.monotonic() < grace and process.poll() is None:
                        drain(0.05)
                self.kill_group(process, signal.SIGTERM)
                # Hermes needs its signal handler to clean up tools even if its adapter exits first.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    process.poll()
                    try:
                        os.killpg(process.pid, 0)
                    except ProcessLookupError:
                        break
                    drain(0.05)
                self.kill_group(process, signal.SIGKILL)
                process.wait()
                deadline = time.monotonic() + 0.5
                while selector.get_map() and time.monotonic() < deadline:
                    readable = selector.select(timeout=0.05)
                    if not readable:
                        break
                    drain(0)
                if (
                    aborted
                    and hermes_profile is not None
                    and live_session_id
                    and b"agents: interrupted gateway session" not in output
                ):
                    if agents.interrupt_hermes_session(live_session_id, profile=hermes_profile or None, env=env):
                        self.notice(f"interrupted gateway session {live_session_id}")
                process.stdout.close()
                write_log(log, log_text(output, cap))
                self.prune_logs()
        return {
            "name": label,
            "exit_code": process.returncode,
            "tail": output.decode(errors="replace")[-6000:],
            "log": str(log),
            "seconds": round(time.monotonic() - started, 2),
            "tool_calls": live_tools,
            "last_tool": live_last_tool,
            "session_id": live_session_id,
        }

    def _repo_map(self, head):
        if self._repo_map_cache and self._repo_map_cache[0] == head:
            return self._repo_map_cache[1]
        entries = []
        for scope_item in self.config.scope[:12]:
            target = self.config.root / scope_item
            if target.is_dir():
                children = sorted(
                    c.name + ("/" if c.is_dir() else "")
                    for c in target.iterdir()
                    if not c.is_symlink() and not self.config.is_excluded(f"{scope_item}/{c.name}")
                )[:16]
                entries.append(f"{scope_item}/: {', '.join(children)}")
            elif target.is_file():
                entries.append(scope_item)
        recent_commits = []
        if head:
            res = self.git("log", "-n", "20", "--oneline", required=False)
            if res.returncode == 0:
                recent_commits = [line(x, 140) for x in res.stdout.decode(errors="replace").splitlines()[:20]]
        payload = {"scoped_layout": entries, "recent_commits": recent_commits}
        self._repo_map_cache = (head, payload)
        return payload

    def _collect_diff_packet(self, state, after_source):
        changed_files = changed(state.get("baseline", {}), after_source)
        if not changed_files:
            return {"diff_stat": "", "diff_patch": "", "mechanical_guards": scan_diff_guards("", [])}
        diff_parts = []
        diff_stat = ""
        if self.head():
            literal = [f":(literal){p}" for p in changed_files]
            stat_res = self.git("diff", "--stat", "HEAD", "--", *literal, required=False)
            if stat_res.returncode == 0:
                diff_stat = stat_res.stdout.decode(errors="replace").strip()[:4000]
            diff_res = self.git("diff", "HEAD", "--", *literal, required=False)
            if diff_res.returncode == 0 and diff_res.stdout:
                diff_parts.append(diff_res.stdout.decode(errors="replace"))
        # Include bounded content of brand-new files not in baseline so mechanical guards see them.
        baseline = state.get("baseline", {})
        for path in changed_files:
            if path not in baseline and path in after_source and not str(after_source[path]).startswith("link:"):
                full = self.config.root / path
                if full.is_file() and not full.is_symlink():
                    try:
                        text = full.read_text(encoding="utf-8", errors="replace")[:4000]
                    except OSError:
                        continue
                    added_lines = "\n".join("+" + ln for ln in text.splitlines())
                    diff_parts.append(f"--- /dev/null\n+++ b/{path}\n{added_lines}\n")
        full_diff = "\n".join(diff_parts)
        guards = scan_diff_guards(full_diff, changed_files)
        cap = 24000
        bounded_diff = full_diff if len(full_diff) <= cap else full_diff[:cap] + "\n... [diff truncated at 24 KiB]"
        return {"diff_stat": diff_stat, "diff_patch": bounded_diff, "mechanical_guards": guards}

    def _consume_operator_note(self, state):
        pending = self.store.get("operator_note", "")
        if pending:
            state["operator_note"] = pending
            with self.store.db:
                self.store.put("operator_note", "")
                self.store.put("current", state)
        return state.get("operator_note", "")

    def _compact_item(self, item):
        if not item:
            return None
        compact = {k: v for k, v in item.items() if k not in {"assessment", "resolution", "plan_hint"}}
        if item.get("plan_hint"):
            try:
                compact["plan_hint"] = json.loads(item["plan_hint"])
            except ValueError:
                pass
        if item.get("assessment"):
            try:
                parsed = json.loads(item["assessment"])
                compact["assessment_summary"] = {
                    "verdict": parsed.get("verdict"),
                    "summary": line(parsed.get("summary", ""), 600),
                    "category": (parsed.get("assessment") or {}).get("category"),
                    "requirement": line((parsed.get("assessment") or {}).get("requirement", ""), 400),
                }
            except ValueError:
                pass
        return compact

    def _build_context(self, state, phase, token, item, item_id, before, selection, escalated):
        changed_files = changed(state.get("baseline", {}), before["source"]) if item else []
        operator_note = self._consume_operator_note(state)
        context = {
            "run_id": token,
            "phase": phase,
            "item_id": item_id,
            "root": str(self.config.root),
            "scope": self.config.scope,
            "excluded_names": sorted(self.config.excluded),
            "baseline_head": state.get("head", ""),
            "repo_map": self._repo_map(before["head"]),
            "project_memory": [
                {"kind": n["kind"], "key": n["note_key"], "content": n["content"]}
                for n in self.store.notes(limit=15)
            ],
            "operator_note": operator_note,
            "agent_selection": selection,
        }
        if item:
            context["item"] = self._compact_item(item)
            context["changed_files"] = changed_files
            context["reconciliation"] = state.get("reconciliation")
            context["registered_checks"] = [
                {"name": c["name"], "command": c["command"]}
                for c in (*self.config.get("fast_checks", []), *self.config.get("checks", []))
            ]
        if phase == "implement":
            context["attempt_number"] = item["attempts"] if item else 1
            context["max_attempts"] = self.config.get("max_attempts", 5)
            context["escalated"] = escalated
            context["clean_slate_reset"] = bool(state.get("clean_slate_reset"))
            if state.get("prior_failed_diff"):
                context["prior_failed_diff"] = state["prior_failed_diff"]
            if state.get("plan_hint"):
                context["plan_hint"] = state["plan_hint"]
            context["previous_review"] = state.get("review")
            context["checks"] = state.get("checks", [])
            context["attempt_lessons"] = state.get("lessons", [])
            context["change_approach"] = bool(item and (item["stalls"] >= 1 or item["attempts"] >= 2))
        elif phase == "verify":
            diff_packet = self._collect_diff_packet(state, before["source"])
            context["diff_stat"] = diff_packet["diff_stat"]
            context["diff_patch"] = diff_packet["diff_patch"]
            context["mechanical_guards"] = diff_packet["mechanical_guards"]
            context["previous_implementation"] = state.get("implementation")
            context["checks"] = [
                {k: c[k] for k in ("name", "exit_code", "seconds", "tail") if k in c}
                for c in state.get("checks", [])
            ]
        elif phase == "discover":
            context["audit_topic"] = state.get("lens", "")
            context["discovery_mode"] = state.get("discovery_mode", "bug_hunt")
            context["discovery_slice"] = state.get("discovery_slice", ", ".join(self.config.scope))
            round_cfg = self.config.discovery_round_config()
            if round_cfg:
                context["discovery_round"] = round_cfg
            context["tool_budget_hint"] = (
                "Target 25-45 tool calls for this bounded slice. Check completed_ledger first so you never "
                "re-file already completed, dismissed, duplicate, or quarantined work. Record unexplored "
                "paths in remaining_blindspots rather than running until timeout."
            )
            ledger_rows, ledger_total = self.store.ledger_entries(slice_prefix=context["discovery_slice"], limit=250)
            context["completed_ledger"] = ledger_rows
            context["completed_ledger_total"] = ledger_total
            metrics = self.store.metrics_summary()
            context["hotspots"] = metrics["hotspots"][:8]
            context["rejected_directions"] = [
                {"key": n["note_key"], "reason": n["content"]}
                for n in self.store.notes(limit=30) if n["kind"] == "rejected_direction"
            ][:10]
            if context["discovery_mode"] in {"ideate", "round", "gap_analysis"}:
                context["ideation_policy"] = self.config.ideation_config()
                context["open_ideas_count"] = self.store.open_ideas_count()
        elif phase == "assess":
            context["checks"] = state.get("checks", [])
            context["previous_review"] = state.get("review")
            context["attempt_lessons"] = state.get("lessons", [])
            if state.get("resolved_failures", 0) >= 1:
                context["resolved_already_failed_head"] = state.get("resolved_failed_head", "")
            ledger_rows, ledger_total = self.store.ledger_entries(
                slice_prefix=item["area"].split(":", 1)[0] if item else "", limit=120,
            )
            context["completed_ledger"] = ledger_rows
            context["completed_ledger_total"] = ledger_total

        # Relevance-ranked compact related_items shortlist (15 items, compact fields).
        related = [x for x in self.store.items() if not item or x["id"] != item["id"]]
        item_area = item["area"].split(":", 1)[0] if item else ""
        related.sort(
            key=lambda x: (
                bool(item and x["area"].split(":", 1)[0] == item_area),
                bool(item and (x.get("parent_id") == item["id"] or item.get("parent_id") == x["id"])),
                x["status"] not in TERMINAL,
                x["updated"],
                x["id"],
            ),
            reverse=True,
        )
        context["related_items"] = [
            {
                k: line(x[k], 220)
                for k in ("label", "kind", "issue_key", "title", "area", "status", "evidence", "disposition_reason")
            }
            for x in related[:15]
        ]
        context["related_are_summaries"] = True
        context["related_total"] = len(related)
        context["queue_search"] = (
            shlex.join([sys.executable, str(self.config.home / "run.py"), "--config", str(self.config.path), "search"])
            + " SEARCH_TEXT"
        )
        context["queue_show"] = (
            shlex.join([sys.executable, str(self.config.home / "run.py"), "--config", str(self.config.path), "show"])
            + " ITEM_ID"
        )
        context["queue_ledger"] = (
            shlex.join([sys.executable, str(self.config.home / "run.py"), "--config", str(self.config.path), "ledger"])
        )
        return context

    def _sleep_backoff(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.stop_requested(immediate=True):
                raise Stopped("stopped during transient provider backoff; checkpoint preserved")
            time.sleep(0.25)

    def _read_telemetry(self, telemetry_path):
        try:
            if telemetry_path.exists() and not telemetry_path.is_symlink():
                data = json.loads(telemetry_path.read_text(encoding="utf-8"))
                telemetry_path.unlink(missing_ok=True)
                return data
        except (ValueError, OSError):
            pass
        return {}

    def _save_learnings(self, report, phase, item_id=None):
        learnings = report.get("learnings") or []
        for idx, text in enumerate(learnings[:6]):
            if isinstance(text, str) and text.strip():
                key = f"{phase}:{digest(text.strip().casefold())[:12]}"
                self.store.add_note("fact", key, text.strip(), source=f"{phase}:{item_id or 'discover'}")

    def worker(self, state, phase):
        token = uuid.uuid4().hex[:10]
        item = self.store.item(state["item_id"]) if state.get("item_id") else None
        item_id = item["label"] if item else ""
        escalated = bool(
            phase == "implement"
            and self.config.get("escalation_agent")
            and item
            and (item["attempts"] >= 2 or state.get("clean_slate_reset"))
        )
        selection = self.config.agent(phase, escalate=escalated)
        expected = schema(phase, token, item_id, current_key=item["issue_key"] if item else None)
        prompt_path = self.config.runtime / "prompt.md"
        schema_path = self.config.runtime / "schema.json"
        report_path = self.config.runtime / f"report-{token}.json"
        telemetry_path = self.config.runtime / f"telemetry-{token}.json"
        before = self.guard()
        context = self._build_context(state, phase, token, item, item_id, before, selection, escalated)
        prompt_text = phase_prompt(self.config.home.joinpath("prompts.md").read_text(encoding="utf-8"), phase)
        sections = [
            prompt_text,
            "\n# Active phase and evidence\n", json.dumps(context, indent=2),
            "\n# goal.md\n", (self.config.home / "goal.md").read_text(encoding="utf-8"),
        ]
        delivery = (
            "Return only the JSON object as your final response. The native adapter writes the report. "
            "Do not use tools to create a report file."
            if "driver" in selection
            else f"Write your JSON report to: {report_path}"
        )
        sections += [
            "\n# Output contract\n", delivery, REPORT_CAPS_HINT,
            json.dumps(expected, indent=2),
            "Any required policy review or final summary belongs INSIDE the JSON strings. "
            "Do not replace this phase report with a human-facing summary. "
            "Use observed evidence; missing verification must be reported honestly.",
        ]
        atomic_write(prompt_path, "\n".join(sections) + "\n")
        atomic_write(schema_path, json.dumps(expected, indent=2) + "\n")
        state["inflight"] = {
            "phase": phase, "guard": before, "report": str(report_path), "started": now(),
            "agent": selection, "escalated": escalated, "tool_calls": 0, "last_tool": "",
        }
        self.store.save(state)
        replacements = {
            "{prompt}": str(prompt_path), "{schema}": str(schema_path),
            "{report}": str(report_path), "{root}": str(self.config.root),
            "{control}": str(self.config.home),
            "{phase}": phase, "{run_id}": token, "{item_id}": item_id,
        }
        command = self.config.agent_command(phase, escalate=escalated)
        for index, argument in enumerate(command):
            for key, value in replacements.items():
                argument = argument.replace(key, value)
            command[index] = argument
        worker_env = {
            "LOOP_PROMPT": str(prompt_path), "LOOP_SCHEMA": str(schema_path),
            "LOOP_REPORT": str(report_path), "LOOP_PHASE": phase,
            "LOOP_RUN_ID": token, "LOOP_ITEM_ID": item_id, "LOOP_ROOT": str(self.config.root),
            "LOOP_CLARIFICATION": "", "LOOP_TELEMETRY": str(telemetry_path),
        }
        repair = 0
        transient_attempts = 0
        total_seconds = 0.0
        total_tools = 0
        invocation = command
        label = f"{phase} {item_id or state.get('discovery_slice') or state.get('lens', '')}"
        timeout = selection.get("timeout_seconds", 0)
        inactivity_timeout = selection.get("inactivity_timeout_seconds", self.config.get("inactivity_timeout_seconds", 0))
        model_label = selection.get("model") or selection.get("driver") or "custom"
        hermes_profile = (selection.get("profile") or "") if selection.get("driver") == "hermes" else None
        while True:
            result = self.execute(
                invocation, label, timeout, prompt_path, worker_env,
                inactivity_timeout=inactivity_timeout, progress_state=state,
                hermes_profile=hermes_profile,
            )
            total_seconds += result["seconds"]
            telem = self._read_telemetry(telemetry_path)
            total_tools += int(telem.get("tool_calls") or result.get("tool_calls") or 0)
            after = self.verify_guard(before, writable=phase == "implement" and repair == 0, state=state)
            state["inflight"]["completed_guard"] = after
            self.store.save(state)
            if not result["exit_code"] or "driver" not in selection:
                break
            error_path = report_path.with_suffix(".invalid.json")
            if not error_path.exists():
                break
            if error_path.is_symlink() or error_path.stat().st_size > 8192:
                raise Blocked("invalid report-recovery metadata")
            error = json.loads(error_path.read_text(encoding="utf-8"))
            if error.get("run_id") != token or error.get("phase") != phase:
                raise Blocked("report-recovery identity mismatch")
            session = error.get("session_id")
            reason = error.get("error", "report rejected")
            state["last_error"] = error
            if error.get("category") == "review_conflict" and "clarification" not in state["inflight"]:
                artifact = Path(error["artifact"])
                if artifact.parent != self.config.runtime / "rejections" or artifact.is_symlink() or artifact.stat().st_size > 1048576:
                    raise Blocked("invalid rejected-report artifact")
                evidence = json.loads(artifact.read_text(encoding="utf-8"))
                identity = (token, phase, item_id)
                state["inflight"]["clarification"] = parse_report(
                    agents.final_json(evidence["response"], expected_identity=identity).encode(),
                    expected, check_verdict=False,
                )
            self.store.save(state)
            if result["exit_code"] == agents.AGENT_TRANSIENT:
                limit = self.config.get("transient_retry_limit", 3)
                if transient_attempts < limit:
                    transient_attempts += 1
                    base_delay = self.config.get("transient_backoff_seconds", 30)
                    delay = min(300, base_delay * (2 ** (transient_attempts - 1)))
                    self.notice(f"{phase} transient error ({transient_attempts}/{limit}); retrying in {delay}s: {line(reason, 160)}")
                    self._sleep_backoff(delay)
                    error_path.unlink(missing_ok=True)
                    continue
                with self.store.db:
                    self.store.record_metric(self._run_token, state.get("item_id"), phase, "transient_exhausted", total_seconds, repair, total_tools, model_label, reason)
                raise Blocked(
                    f"{phase} transient_failure after {transient_attempts} retry attempt(s): {reason}; "
                    f"evidence: {error.get('artifact', error_path)}; log: {result['log']}"
                )
            if result["exit_code"] == agents.AGENT_BUDGET:
                with self.store.db:
                    self.store.record_metric(self._run_token, state.get("item_id"), phase, "budget_exhausted", total_seconds, repair, total_tools, model_label, reason)
                raise ItemFailure(
                    f"{phase} budget_exhausted: {reason}; evidence: {error.get('artifact', error_path)}; log: {result['log']}",
                    blocker_kind="budget_exhausted",
                )
            if result["exit_code"] != agents.REPORT_REJECTED:
                with self.store.db:
                    self.store.record_metric(self._run_token, state.get("item_id"), phase, error.get("category", "agent_failure"), total_seconds, repair, total_tools, model_label, reason)
                raise Blocked(
                    f"{phase} {error.get('category', 'agent failure')}: {reason}; "
                    f"evidence: {error.get('artifact', error_path)}; log: {result['log']}"
                )
            if not isinstance(session, str) or not session or session == "latest":
                raise Blocked(f"{phase} report rejected with no resumable worker session: {reason}; log: {result['log']}")
            if repair >= self.config.get("report_repair_attempts", 2):
                original = state["inflight"].get("clarification")
                if phase == "assess" and original:
                    deferred = {key: original[key] for key in ("run_id", "phase", "item_id")}
                    deferred.update(
                        verdict="defer",
                        summary=(
                            "Assessment deferred after report clarification failed: " + reason[:400]
                            + ". Original conclusion: " + original["summary"][:1600]
                        ),
                        next_hypothesis=original["next_hypothesis"] or "Review the preserved assessment and rejection artifacts.",
                    )
                    try:
                        report = parse_clarification(json.dumps(deferred).encode(), expected, original)
                    except ValueError:
                        # Fallback even when coverage linkage was unfixable: defer honestly without authorizing edits.
                        report = {
                            **original,
                            "verdict": "defer",
                            "summary": deferred["summary"],
                            "next_hypothesis": deferred["next_hypothesis"],
                            "coverage": [
                                {k: v for k, v in c.items() if k != "finding_key"} if c.get("result") != "fail" else c
                                for c in original.get("coverage", [])
                            ],
                        }
                    atomic_write(report_path, json.dumps(report, ensure_ascii=False, separators=(",", ":")))
                    result["exit_code"] = 0
                    self.notice(f"assess {item_id}: deferred after {repair} clarification attempt(s)")
                    break
                with self.store.db:
                    self.store.record_metric(self._run_token, state.get("item_id"), phase, "report_rejected", total_seconds, repair, total_tools, model_label, reason)
                raise ItemFailure(
                    f"{phase} report rejected after {repair} repair attempt(s): {reason}; log: {result['log']}",
                    blocker_kind="report_rejected",
                )
            if self.stop_requested():
                raise Stopped("stopped before report repair; source and checkpoint preserved")
            repair += 1
            before = after
            state["inflight"].update(guard=before, report_only=True, repair_attempts=repair, session_id=session)
            self.store.save(state)
            original = state["inflight"].get("clarification")
            if original:
                original_path = self.config.runtime / "clarification.json"
                atomic_write(original_path, json.dumps(original, ensure_ascii=False, separators=(",", ":")))
                worker_env["LOOP_CLARIFICATION"] = str(original_path)
                contract = (
                    "Return a SMALL CLARIFICATION PATCH, not the complete report. The controller keeps the original "
                    "observations and applies your metadata edits. Do not return evidence, assessment, or observed "
                    "coverage fields. You may correct verdict, summary, next_hypothesis, coverage scope/finding_key "
                    "by zero-based index (pass finding_key: null to clear an invalid link on a non-failed entry), "
                    "and findings blocks_current by existing key. Omitted fields are preserved. "
                    "You may promote adjacent scope to current or acknowledge a blocker; never demote current scope, "
                    "erase a blocker, or reassign a valid finding link. Current failures may reference the active "
                    "item's issue_key without filing it again.\nActive item key: "
                    + str(expected.get("x-current-item-key", item_id))
                    + "\nOriginal report (read-only):\n"
                    + json.dumps(original, indent=2)
                    + "\nRequired PATCH schema:\n"
                    + json.dumps(clarification_schema(expected, original), indent=2)
                )
            else:
                contract = (
                    "Return the complete JSON phase report using only observations already collected. "
                    "Preserve substantive evidence and uncertainty. " + REPORT_CAPS_HINT
                    + "\nRequired schema:\n" + json.dumps(expected, indent=2)
                )
            atomic_write(
                prompt_path,
                "REPORT REPAIR ONLY. Continue this session using its observed evidence. Do not repeat the task, "
                "call tools, change files, run checks, or invent results. Your source work is preserved. "
                "Keep the exact supplied identity. Unknown current outcomes cannot pass. Never relabel an unknown "
                "outcome as passed, remove a finding, or invent evidence. " + REPORT_CAPS_HINT
                + "\nValidation error: " + reason + "\n" + contract + "\n",
            )
            invocation = command + ["--resume", session]
            label = f"report repair {repair}: {phase} {item_id}"
        if result["exit_code"]:
            with self.store.db:
                self.store.record_metric(self._run_token, state.get("item_id"), phase, "exit_error", total_seconds, repair, total_tools, model_label, f"exit {result['exit_code']}")
            raise Blocked(f"{phase} process exited {result['exit_code']}: {result['tail'][-1000:]}; inspect {result['log']}")
        try:
            original = state["inflight"].get("clarification")
            if phase == "assess" and original and repair >= self.config.get("report_repair_attempts", 2):
                report = json.loads(report_path.read_text(encoding="utf-8"))
            else:
                report = read_report(report_path, expected)
                if original:
                    validate_clarification(original, report, expected.get("x-current-item-key"))
        except (ValueError, OSError) as error:
            raise Blocked(f"{phase} report rejected: {error}; report: {report_path}; log: {result['log']}") from error
        atomic_write(self.config.runtime / "last-report.json", json.dumps(report, indent=2) + "\n")
        report_path.unlink()
        report_path.with_suffix(".invalid.json").unlink(missing_ok=True)
        state.pop("inflight", None)
        state.pop("last_error", None)
        state["source"] = after["source"]
        state["dirty"] = after["dirty"]
        with self.store.db:
            self._save_learnings(report, phase, item_id or None)
            self.store.record_metric(
                self._run_token, state.get("item_id"), phase, report["verdict"],
                total_seconds, repair, total_tools, model_label,
            )
        return report

    def merge_findings(self, report, item_id=None, *, created_head="", ideation_filter=False, round_caps=None):
        added = 0
        ideation = self.config.ideation_config()
        open_ideas = self.store.open_ideas_count() if ideation_filter else 0
        findings = list(report["findings"])
        if round_caps:
            def _rank(f):
                val = IMPACT.get(f.get("impact", "medium"), 1) - EFFORT.get(f.get("effort", "medium"), 1)
                if f["kind"] == "problem":
                    return (0, PRIORITY.get(f.get("priority", "p2"), 2), -val)
                return (1, -val, PRIORITY.get(f.get("priority", "p2"), 2))
            findings.sort(key=_rank)
        added_by_kind = {"problem": 0, "idea": 0}
        cap_for = {
            "problem": round_caps.get("problems") if round_caps else None,
            "idea": round_caps.get("ideas") if round_caps else None,
        }
        for finding in findings:
            if item_id and finding["blocks_current"]:
                item = self.store.item(item_id)
                if RISK[finding["risk"]] > RISK[item["risk"]]:
                    self.store.db.execute("UPDATE items SET risk=? WHERE id=?", (finding["risk"], item_id))
                continue
            if not self._safe_in_scope(finding["area"]):
                detail = f"Skipped out-of-scope finding {finding['key']} ({finding['area']}): {line(finding['title'])}"
                self.store.event("out_of_scope", item_id, detail)
                self.store.add_note(
                    "boundary", f"out_of_scope:{finding['area'].split(':', 1)[0]}",
                    f"Path {finding['area']} is outside configured scope.", source="controller",
                )
                self.notice(detail)
                continue
            kind = finding["kind"]
            if ideation_filter and kind == "idea":
                if not ideation["enabled"]:
                    self.store.event("ideation_filtered", item_id, f"Skipped idea {finding['key']}: ideation disabled")
                    continue
                impact = finding.get("impact", "medium")
                if IMPACT.get(impact, 1) < IMPACT.get(ideation["min_impact"], 1):
                    self.store.event(
                        "ideation_filtered", item_id,
                        f"Skipped low-impact idea {finding['key']} (impact={impact} < {ideation['min_impact']})",
                    )
                    continue
                if open_ideas >= ideation["max_open_ideas"]:
                    self.store.event(
                        "ideation_filtered", item_id,
                        f"Skipped idea {finding['key']}: open_ideas cap ({ideation['max_open_ideas']}) reached",
                    )
                    continue
            cap = cap_for.get(kind)
            if cap is not None and added_by_kind[kind] >= cap:
                self.store.event(
                    "round_cap", item_id,
                    f"Skipped {kind} {finding['key']}: round cap ({cap}) reached",
                )
                continue
            _, new = self.store.add(finding, parent_id=item_id, created_head=created_head)
            if new:
                added_by_kind[kind] += 1
                if kind == "idea":
                    open_ideas += 1
            added += new
        return added

    def retain_rejected_findings(self, state):
        report = (state or {}).get("inflight", {}).get("clarification")
        if not report:
            return
        for finding in report["findings"]:
            if self._safe_in_scope(finding["area"]):
                candidate = dict(finding)
                candidate["evidence"] = f"Unaccepted review {report['run_id']}; queued for triage. " + finding["evidence"]
                self.store.add(candidate)
            else:
                self.notice(f"rejected finding retained in report only; area outside scope: {line(finding['area'])}")

    def _save_patch_and_revert(self, state, folder_name, filename_stem):
        """Save controller-owned scoped diff and revert back to baseline in Git workspaces."""
        current_snap = snapshot(self.config)
        dirty_files = changed(state["baseline"], current_snap)
        if not dirty_files:
            return ""
        head = self.head()
        if not head or head != state.get("head"):
            return None
        diff_packet = self._collect_diff_packet(state, current_snap)
        out_dir = self.config.runtime / folder_name
        if out_dir.is_symlink():
            return None
        out_dir.mkdir(mode=0o700, exist_ok=True)
        patch_path = out_dir / f"{filename_stem}.patch"
        patch_body = diff_packet["diff_patch"] or ("# Changed files: " + ", ".join(dirty_files) + "\n")
        atomic_write(patch_path, patch_body + ("\n" if not patch_body.endswith("\n") else ""))
        baseline = state["baseline"]
        tracked_restore = [p for p in dirty_files if p in baseline]
        new_files = [p for p in dirty_files if p not in baseline]
        if tracked_restore:
            self.git("checkout", "HEAD", "--", *(f":(literal){p}" for p in tracked_restore))
            for rel in tracked_restore:
                mode_text = baseline[rel].split(":", 1)[0]
                if mode_text.isdigit():
                    target = self.config.root / rel
                    if target.is_file() and not target.is_symlink():
                        os.chmod(target, int(mode_text))
        for rel in new_files:
            target = self.config.root / rel
            if target.is_symlink() or target.is_file():
                target.unlink()
        if snapshot(self.config) != state["baseline"]:
            return None
        return str(patch_path)

    def _should_quarantine(self, item_id):
        policy = self.config.get("quarantine_policy", "auto")
        if policy == "never":
            return False
        if policy == "always":
            return True
        return self._watch_mode or self.store.next_item(exclude_ids=(item_id,)) is not None

    def quarantine_item(self, state, reason, blocker_kind):
        """Isolate a single failed item without halting remaining work in the queue."""
        item_id = state.get("item_id")
        if not item_id or not self._should_quarantine(item_id):
            return False
        item = self.store.item(item_id)
        patch_ref = self._save_patch_and_revert(state, "quarantine", f"{item['label']}-{state['cycle_id'][:8]}")
        if patch_ref is None:
            return False
        with self.store.db:
            self.retain_rejected_findings(state)
            self.store.status(item_id, "blocked", reason, blocker_kind=blocker_kind, quarantine_ref=patch_ref)
            self.store.event("quarantined", item_id, f"[{blocker_kind}] {reason}")
            self.store.add_note(
                "pitfall", f"quarantine:{item['label']}",
                f"{item['label']} ({item['area']}): quarantined ({blocker_kind}): {line(reason, 280)}",
                source="controller",
            )
            self.store.put("current", None)
        self.notice(f"quarantined {item['label']} ({blocker_kind}); continuing with remaining queue")
        return True

    def _handle_discover_failure(self, state, error):
        if self.config.get("quarantine_policy", "auto") == "never":
            raise error
        slice_name = state.get("discovery_slice", ", ".join(self.config.scope))
        mode = state.get("discovery_mode", "bug_hunt")
        failures = self.store.get("consecutive_discover_failures", 0) + 1
        with self.store.db:
            self.store.record_discovery(slice_name, mode, self.head(), 0, "failed", str(error))
            self.store.put("lens_index", self.store.get("lens_index", 0) + 1)
            self.store.put("slice_index", self.store.get("slice_index", 0) + 1)
            self.store.put("empty_audits", self.store.get("empty_audits", 0) + 1)
            self.store.put("consecutive_discover_failures", failures)
            self.store.event("discover_failed", None, f"{mode} [{slice_name}]: {error}")
            self.store.put("current", None)
        self.notice(f"discover {mode} [{slice_name}] failed ({error.blocker_kind}, {failures}/3); cleared checkpoint to unblock queue")
        if failures >= 3:
            raise Blocked(
                f"discover failed {failures} consecutive times; inspect rejections and logs; last error: {line(error, 300)}"
            )
        return "discover_failed"

    def fail_item(self, state, note, signature, source_digest=None):
        item = self.store.item(state["item_id"])
        visited = state.setdefault("visited_sources", [])
        oscillating = bool(source_digest and source_digest in visited)
        if source_digest and not oscillating:
            visited.append(source_digest)
            state["visited_sources"] = visited[-12:]
        stalls = item["stalls"] + 1 if (item["signature"] == signature or oscillating) else 1
        limit = self.config.get("repeat_failure_limit", 3)
        max_attempts = self.config.get("max_attempts", 5)
        stalled = bool(limit and stalls >= limit)
        exhausted = bool(max_attempts and item["attempts"] >= max_attempts)
        blocked = stalled or exhausted
        blocker_kind = "stall" if stalled else "max_attempts"
        if oscillating:
            note = "[oscillation: revisited earlier failing source state] " + note
        lessons = state.setdefault("lessons", [])
        if not lessons or lessons[-1]["signature"] != signature:
            lessons.append({"signature": signature, "observed": note[:2400]})
            state["lessons"] = lessons[-12:]
        from_resolved = state.get("assessment", {}).get("verdict") == "resolved"
        if from_resolved:
            state["resolved_failures"] = state.get("resolved_failures", 0) + 1
            state["resolved_failed_head"] = self.head()
        next_stage = "assess" if (from_resolved and state["resolved_failures"] < 2) else "implement"
        if not blocked and next_stage == "implement":
            clean_slate = self.config.get("clean_slate_after_attempt", 2)
            if clean_slate and item["attempts"] >= clean_slate and self.head() and self.head() == state.get("head"):
                current_snap = snapshot(self.config)
                if changed(state["baseline"], current_snap):
                    diff_packet = self._collect_diff_packet(state, current_snap)
                    patch_ref = self._save_patch_and_revert(
                        state, "attempts", f"{item['label']}-attempt-{item['attempts']}"
                    )
                    if patch_ref:
                        state["source"] = state["baseline"]
                        state["dirty"] = self.dirty_paths()
                        state["clean_slate_reset"] = True
                        state["prior_failed_diff"] = {
                            "attempt": item["attempts"],
                            "patch_file": patch_ref,
                            "diff_stat": diff_packet["diff_stat"],
                            "reason": line(note, 500),
                        }
                        self.notice(f"{item['label']}: clean-slate reset after attempt {item['attempts']} (saved {patch_ref})")
        with self.store.db:
            self.store.db.execute(
                "UPDATE items SET stalls=?, signature=?, last_failure=?, status=?, updated=? WHERE id=?",
                (stalls, signature, note, "blocked" if blocked else "working", now(), item["id"]),
            )
            state["stage"] = next_stage
            self.store.put("current", state)
        if blocked:
            msg = (
                f"{item['label']}: the same failure repeated {stalls} times; inspect evidence and use retry --reason"
                if stalled
                else f"{item['label']}: reached max_attempts ({max_attempts}); inspect evidence and use retry --reason"
            )
            raise ItemFailure(msg, blocker_kind=blocker_kind)

    def recover(self):
        state = self.store.get("current")
        if state:
            self.validate_checkpoint(state)
        if not state or not state.get("inflight"):
            return
        inflight = state["inflight"]
        phase = inflight["phase"]
        if phase == "commit":
            return  # commit_step reconciles the durable commit intent with Git.
        completed = inflight.get("completed_guard")
        after = self.verify_guard(
            completed or inflight["guard"],
            writable=not completed and phase == "implement" and not inflight.get("report_only"),
        )
        state.update(source=after["source"], dirty=after["dirty"])
        if phase == "implement" and (not inflight.get("report_only") or changed(state["baseline"], after["source"])):
            state["stage"] = "checks"
            state["implementation"] = {
                "summary": "Implementation interrupted. Review the entire surviving change; no success is assumed."
            }
        with self.store.db:
            self.retain_rejected_findings(state)
            state.pop("inflight", None)
            self.store.put("current", state)

    def _can_fast_path_assess(self, item, current_head):
        if self.config.get("assess_mode", "always") != "smart":
            return False
        return (
            item["origin"] == "worker"
            and item["kind"] == "problem"
            and item["risk"] == "low"
            and bool(current_head)
            and item.get("created_head") == current_head
            and not item.get("resolution_request")
            and not item.get("assessment")
            and item["attempts"] == 0
        )

    def new_state(self, item=None):
        self.clean_start()
        baseline = snapshot(self.config)
        current_head = self.head()
        stage = "discover"
        fast_pathed = False
        if item:
            if self._can_fast_path_assess(item, current_head):
                stage = "implement"
                fast_pathed = True
            else:
                stage = "assess"
        state = {
            "cycle_id": uuid.uuid4().hex,
            "item_id": item["id"] if item else None,
            "stage": stage,
            "head": current_head,
            "baseline": baseline,
            "source": baseline,
            "policy": self.policy_signature(),
            "workspace": str(self.config.root),
            "scope": self.config.scope,
            "excluded": sorted(self.config.excluded),
            "dirty": self.dirty_paths(),
        }
        if fast_pathed:
            state["assessment"] = {
                "verdict": "implement",
                "summary": "Fast-pathed freshly discovered same-HEAD low-risk defect directly to implementation.",
            }
        if not item:
            lens_idx = self.store.get("lens_index", 0)
            mode, topic = DISCOVERY_LENSES[lens_idx % len(DISCOVERY_LENSES)]
            ideation = self.config.ideation_config()
            round_cfg = self.config.discovery_round_config()
            can_ideate = ideation["enabled"] and self.store.open_ideas_count() < ideation["max_open_ideas"]
            if round_cfg:
                if round_cfg["problems"] > 0 and round_cfg["ideas"] > 0 and can_ideate:
                    mode = "round"
                elif round_cfg["ideas"] > 0 and round_cfg["problems"] == 0 and can_ideate:
                    mode = "ideate"
                elif mode == "ideate":
                    mode = "gap_analysis"
                    topic = "spec-vs-code gaps, unfinished user journeys, and missing CLI/API/UI wiring"
            elif mode == "ideate" and not can_ideate:
                mode = "gap_analysis"
                topic = "spec-vs-code gaps, unfinished user journeys, and missing CLI/API/UI wiring"
            slices = discovery_slices(self.config)
            slice_idx = self.store.get("slice_index", 0)
            state["lens"] = topic
            state["discovery_mode"] = mode
            state["discovery_slice"] = slices[slice_idx % len(slices)] if slices else ", ".join(self.config.scope)
        with self.store.db:
            if item:
                self.store.status(item["id"], "working")
            self.store.put("current", state)
        return state

    def assess_step(self, state):
        item = self.store.item(state["item_id"])
        report = self.worker(state, "assess")
        assessment = report["assessment"]
        decision = report["verdict"]
        reason = report["summary"] + " Evidence: " + assessment["reproduction"]
        if report["next_hypothesis"]:
            reason += " Next: " + report["next_hypothesis"]
        risk = max(
            [item["risk"], assessment["risk"], *(x["risk"] for x in report["findings"] if x["blocks_current"])],
            key=lambda name: RISK[name],
        )
        impact = assessment.get("impact_level") or item.get("impact", "medium")
        effort = assessment.get("effort") or item.get("effort", "medium")
        plan_hint = report.get("plan_hint")
        with self.store.db:
            self.store.db.execute(
                "UPDATE items SET assessment=?, risk=?, impact=?, effort=?, plan_hint=? WHERE id=?",
                (
                    json.dumps(report), risk, impact, effort,
                    json.dumps(plan_hint) if plan_hint else item.get("plan_hint", ""),
                    item["id"],
                ),
            )
            self.merge_findings(report, item["id"], created_head=self.head())
            if decision == "blocked":
                self.store.put("current", state)
            elif decision == "resolved":
                if state.get("resolved_failures", 0) >= 1 and state.get("resolved_failed_head") == self.head():
                    self.notice(f"assess {item['label']}: repeated 'resolved' on already-failing HEAD; escalating to implement")
                    state["stage"] = "implement"
                    if plan_hint:
                        state["plan_hint"] = plan_hint
                    state["assessment"] = report
                    self.store.put("current", state)
                    return
                state["stage"] = "checks"
                state["existing"] = True
                state["implementation"] = {"summary": "Assessment found existing behavior; fresh checks and review still required."}
                state["assessment"] = report
                self.store.put("current", state)
                return
            elif decision == "implement":
                state["stage"] = "implement"
                if plan_hint:
                    state["plan_hint"] = plan_hint
                state["assessment"] = report
                self.store.put("current", state)
                return
            elif decision == "decompose":
                subtasks = report.get("subtasks") or []
                created_ids = []
                prev_id = None
                for sub in subtasks:
                    finding = {
                        "kind": sub.get("kind", item["kind"]),
                        "key": sub["key"],
                        "title": sub["title"],
                        "priority": sub.get("priority", item["priority"]),
                        "risk": sub.get("risk", risk),
                        "area": sub["area"],
                        "evidence": sub["evidence"],
                        "acceptance": sub["acceptance"],
                        "impact": sub.get("impact", impact),
                        "effort": sub.get("effort", "small"),
                        "reopen": False,
                    }
                    if not self._safe_in_scope(finding["area"]):
                        finding["area"] = item["area"]
                    child_id, _ = self.store.add(
                        finding, approved=bool(item["approved"]),
                        parent_id=item["id"], created_head=self.head(),
                        depends_on=[prev_id] if prev_id else [],
                    )
                    if not item["approved"]:
                        self.store.db.execute("UPDATE items SET status='ready' WHERE id=?", (child_id,))
                    created_ids.append(child_id)
                    prev_id = child_id
                labels = [self.store.item(cid)["label"] for cid in created_ids]
                self.store.db.execute(
                    "UPDATE items SET status='deferred', depends_on=?, disposition_reason=?, updated=? WHERE id=?",
                    (json.dumps(created_ids), f"Decomposed into {len(created_ids)} ordered subtasks: {', '.join(labels)}", now(), item["id"]),
                )
                self.store.event("decomposed", item["id"], f"Decomposed {item['label']} into {', '.join(labels)}")
                self.store.put("current", None)
                return
            else:
                status = {"dismiss": "dismissed", "duplicate": "duplicate", "defer": "deferred"}.get(decision, "deferred")
                if item["approved"] and status in {"dismissed", "duplicate"}:
                    status = "deferred"
                    reason = "Operator-requested work was not dismissed automatically. " + reason
                target = assessment["duplicate_of"] if status == "duplicate" else None
                if target:
                    existing = self.store.item(target)
                    if not existing or existing["status"] in TERMINAL or existing["id"] == item["id"]:
                        status, target = "deferred", None
                        reason = "Duplicate target is not an open canonical item; confirm regression or existing behavior. " + reason
                self.store.disposition(item["id"], status, reason, target)
                if status == "dismissed":
                    self.store.add_note(
                        "rejected_direction", f"dismissed:{item['issue_key']}",
                        f"{item['title']}: {line(reason, 280)}", source="assess",
                    )
                self.store.put("current", None)
                return
        if decision == "blocked":
            raise ItemFailure(f"{item['label']}: {reason}", blocker_kind="worker_blocked")

    def checks_step(self, state):
        before = self.guard()
        state["inflight"] = {"phase": "checks", "guard": before, "started": now()}
        self.store.save(state)
        results = []
        fail_fast = self.config.get("fail_fast_checks", True)
        all_checks = [*self.config.get("fast_checks", []), *self.config.get("checks", [])]
        for check in all_checks:
            if self.stop_requested():
                return
            check_inactivity = check.get("inactivity_timeout_seconds", self.config.get("inactivity_timeout_seconds", 0))
            outcome = self.execute(
                check["command"], check["name"], check.get("timeout_seconds", 0),
                inactivity_timeout=check_inactivity,
            )
            results.append(outcome)
            self.verify_guard(before, state=state)
            if outcome["exit_code"] != 0 and fail_fast and not check.get("continue_on_fail", False):
                break
        state.pop("inflight", None)
        state["checks"] = results
        state["checked_source"] = before["source"]
        failed = [x for x in results if x["exit_code"] != 0]
        total_check_secs = sum(x["seconds"] for x in results)
        with self.store.db:
            self.store.record_metric(
                self._run_token, state.get("item_id"), "checks",
                "fail" if failed else "pass", total_check_secs, 0, 0, "checks",
                ", ".join(x["name"] for x in failed) if failed else "",
            )
        if failed:
            state.pop("existing", None)
            src_digest = digest(before["source"])
            signature = digest({"source": src_digest, "failures": [(x["name"], x["exit_code"]) for x in failed]})
            self.fail_item(
                state,
                "; ".join(f"{x['name']}: exit {x['exit_code']}; {x['tail'][-1000:]}" for x in failed),
                signature,
                source_digest=src_digest,
            )
        else:
            state["stage"] = "verify"
            with self.store.db:
                self.store.status(state["item_id"], "verifying")
                self.store.put("current", state)

    def _unblock_parent_if_ready(self, completed_item):
        parent_id = completed_item.get("parent_id")
        if not parent_id:
            return
        parent = self.store.item(parent_id)
        if not parent or parent["status"] != "deferred":
            return
        try:
            deps = json.loads(parent.get("depends_on") or "[]")
        except ValueError:
            return
        if not deps:
            return
        if all((self.store.item(dep_id) or {}).get("status") == "done" for dep_id in deps):
            self.store.db.execute(
                "UPDATE items SET status='candidate', resolution_request=?, updated=? WHERE id=?",
                (json.dumps({"decomposed_parent": True, "children": deps}), now(), parent["id"]),
            )
            self.store.event("parent_ready", parent["id"], f"All {len(deps)} subtasks completed; scheduled final verification for {parent['label']}")

    def commit_step(self, state):
        if snapshot(self.config) != state["checked_source"]:
            raise Blocked("source changed after verification; cannot finalize this result")
        paths = changed(state["baseline"], state["checked_source"])
        revision = self.head()
        if revision != state["head"]:
            message = self.git("log", "-1", "--format=%B").stdout.decode()
            parent = self.git("rev-parse", "HEAD^").stdout.decode().strip()
            if (
                not state.get("inflight")
                or state["inflight"]["phase"] != "commit"
                or parent != state["head"]
                or f"Loop-Run: {state['cycle_id']}" not in message.splitlines()
            ):
                raise Blocked("unexpected HEAD change while finalizing; refusing to claim or overwrite it")
        elif paths and self.config.get("commit_on_pass", True):
            state["inflight"] = {"phase": "commit", "started": now()}
            self.store.save(state)
            item = self.store.item(state["item_id"])
            message = f"loop: {item['label']} {line(item['title'], 100)}\n\nLoop-Run: {state['cycle_id']}\n"
            message_path = self.config.runtime / "commit-message.txt"
            atomic_write(message_path, message)
            literal_paths = [f":(literal){name}" for name in paths]
            self.git("add", "--", *literal_paths)
            self.git("commit", "--only", "--file", str(message_path), "--", *literal_paths)
            revision = self.head()
            if snapshot(self.config) != state["checked_source"]:
                raise Blocked("a commit hook changed verified source; inspect the resulting commit before retry")
        elif self.head() != state["head"]:
            raise Blocked("HEAD changed before completion")
        item = self.store.item(state["item_id"])
        summary = state["review"]["summary"]
        existing = state.get("reconciliation", {}).get("commit")
        if existing and not paths:
            summary += f" Existing fix: {existing[:12]}; reverified at {revision[:12]}."
        with self.store.db:
            receipt = {
                "origin": "existing" if not paths or state.get("existing") or state.get("reconciliation") else "controller",
                "revision": revision,
                "source": digest(state["checked_source"]),
                "checks": [{k: x[k] for k in ("name", "exit_code", "log")} for x in state["checks"]],
                "coverage": state["review"]["coverage"],
                "evidence": state["review"]["evidence"],
                "stamp": now(),
                "cycle": state["cycle_id"],
            }
            self.store.db.execute(
                """UPDATE items SET status='done', summary=?, revision=?, resolution=?,
                last_failure='', stalls=0, resolution_request='', blocker_kind='', quarantine_ref='', updated=? WHERE id=?""",
                (summary, revision, json.dumps(receipt), now(), item["id"]),
            )
            self.store.db.execute(
                "INSERT OR IGNORE INTO completions VALUES (?,?,?,?,?,?)",
                (state["cycle_id"], item["id"], now(), summary, revision, ", ".join(x["name"] for x in state["checks"])),
            )
            self.store.db.execute(
                "DELETE FROM completions WHERE rowid NOT IN (SELECT rowid FROM completions ORDER BY rowid DESC LIMIT 200)"
            )
            if paths:
                self.store.put("empty_audits", 0)
                self.store.put("consecutive_discover_failures", 0)
            self.store.put("accepted_workspace", {"head": self.head(), "source": state["checked_source"]})
            self.store.put("last_seen_head", self.head())
            self.store.put("current", None)
            workspace.record_verified(self, state, receipt)
            self._unblock_parent_if_ready(item)
            area_root = item["area"].split(":", 1)[0].split(" ", 1)[0]
            area_hits = sum(
                1 for row in self.store.items()
                if row["status"] == "done" and row["area"].split(":", 1)[0].split(" ", 1)[0] == area_root
            )
            if area_hits >= 3:
                self.store.add_note(
                    "hotspot", f"hotspot:{area_root}",
                    f"{area_root} has accumulated {area_hits} completed fixes; consider structural hardening.",
                    source="controller",
                )
        self.notice(f"verified {item['label']}")
        return "completed"

    def _detect_operator_commits(self):
        """Auto-schedule verification when external commits reference open queue labels."""
        current_head = self.head()
        if not current_head:
            return
        last_head = self.store.get("last_seen_head")
        if last_head == current_head:
            return
        if last_head and self.git("merge-base", "--is-ancestor", last_head, current_head, required=False).returncode == 0:
            res = self.git("log", "-n", "50", "--format=%H\t%s", f"{last_head}..{current_head}", required=False)
            if res.returncode == 0 and res.stdout:
                matched = []
                for row in res.stdout.decode(errors="replace").splitlines():
                    if "\t" not in row:
                        continue
                    sha, subject = row.split("\t", 1)
                    if subject.startswith("loop: "):
                        continue
                    for label in _ITEM_LABEL_RE.findall(subject):
                        item = self.store.item(label)
                        if item and item["status"] in {"ready", "candidate", "proposed", "deferred"}:
                            matched.append((item["id"], label, sha, subject))
                if matched:
                    with self.store.db:
                        for item_id, label, sha, subject in matched:
                            self.store.db.execute(
                                "UPDATE items SET status='candidate', resolution_request=?, updated=? WHERE id=?",
                                (json.dumps({"reason": f"Operator commit {sha[:12]}: {subject[:200]}", "commit": sha}), now(), item_id),
                            )
                            self.store.event("auto_resolve", item_id, f"Matched external commit {sha[:12]} for {label}")
                        self.store.put("last_seen_head", current_head)
                    return
        with self.store.db:
            self.store.put("last_seen_head", current_head)

    def advance(self):
        try:
            return self._advance()
        except WorkspaceChanged:
            return "workspace_updated"

    def audit_fingerprint(self):
        return digest({"head": self.head(), "source": snapshot(self.config), "policy": self.policy_signature()})

    def _advance(self):
        state = self.store.get("current")
        if not state:
            workspace.sync(self)
            pending_id = (self.store.get("workspace") or {}).get("pending_review")
            if pending_id:
                pending = self.store.item(pending_id)
                if pending and pending["status"] not in {"ready", "candidate", "proposed", *TERMINAL}:
                    raise Blocked(
                        f"combined-tree verification {pending['label']} is {pending['status']}; "
                        "resolve or reopen it before continuing isolated work"
                    )
            self._detect_operator_commits()
            item = self.store.next_item()
            if not item and self.store.get("empty_audits", 0) >= len(LENSES):
                if self.store.get("audited_tree") == self.audit_fingerprint():
                    return "idle"
                with self.store.db:
                    self.store.put("empty_audits", 0)
            state = self.new_state(item)
        self.validate_checkpoint(state)
        stage = state["stage"]
        try:
            if stage == "assess":
                self.assess_step(state)
            elif stage == "checks":
                self.checks_step(state)
            elif stage == "commit":
                return self.commit_step(state)
            elif stage == "implement":
                with self.store.db:
                    self.store.db.execute("UPDATE items SET attempts=attempts+1 WHERE id=?", (state["item_id"],))
                report = self.worker(state, "implement")
                state["implementation"] = report
                state.pop("clean_slate_reset", None)
                state["stage"] = "checks"
                with self.store.db:
                    self.merge_findings(report, state["item_id"], created_head=self.head())
                    self.store.put("current", state)
                if report["verdict"] == "blocked":
                    state["stage"] = "implement"
                    self.store.save(state)
                    raise ItemFailure(report["summary"] + ": " + report["next_hypothesis"], blocker_kind="worker_blocked")
            elif stage == "verify":
                if snapshot(self.config) != state["checked_source"]:
                    raise Blocked("source changed after checks; refusing a stale review")
                report = self.worker(state, "verify")
                state["review"] = report
                with self.store.db:
                    self.merge_findings(report, state["item_id"], created_head=self.head())
                    self.store.put("current", state)
                if report["verdict"] == "blocked":
                    raise ItemFailure(report["summary"] + ": " + report["next_hypothesis"], blocker_kind="worker_blocked")
                if report["verdict"] == "fail":
                    state.pop("existing", None)
                    src_digest = digest(state["checked_source"])
                    failed_targets = sorted({
                        (x.get("finding_key") or x["area"], x["area"])
                        for x in report.get("coverage", [])
                        if x["scope"] == "current" and x["result"] == "fail"
                    })
                    blocking_keys = sorted(x["key"] for x in report["findings"] if x["blocks_current"])
                    signature = digest({
                        "phase": "verify",
                        "targets": failed_targets,
                        "keys": blocking_keys,
                        "source": src_digest,
                    })
                    self.fail_item(
                        state,
                        report["summary"] + ": " + report["next_hypothesis"],
                        signature,
                        source_digest=src_digest,
                    )
                else:
                    state["stage"] = "commit"
                    self.store.save(state)
            elif stage == "discover":
                report = self.worker(state, "discover")
                if report["verdict"] == "blocked":
                    self.store.save(state)
                    raise ItemFailure(report["summary"] + ": " + report["next_hypothesis"], blocker_kind="worker_blocked")
                slice_name = state.get("discovery_slice", ", ".join(self.config.scope))
                mode = state.get("discovery_mode", "bug_hunt")
                round_caps = self.config.discovery_round_config()
                with self.store.db:
                    added = self.merge_findings(
                        report, created_head=self.head(), ideation_filter=True, round_caps=round_caps,
                    )
                    self.store.record_discovery(slice_name, mode, self.head(), added, "complete", report["summary"][:400])
                    self.store.put(
                        "last_audit",
                        {"topic": state["lens"], "mode": mode, "slice": slice_name, "time": now(), "report": report},
                    )
                    self.store.put("lens_index", self.store.get("lens_index", 0) + 1)
                    self.store.put("slice_index", self.store.get("slice_index", 0) + 1)
                    self.store.put("empty_audits", self.store.get("empty_audits", 0) + 1)
                    self.store.put("consecutive_discover_failures", 0)
                    self.store.put("audited_tree", self.audit_fingerprint())
                    self.store.put("current", None)
                return "audited"
            else:
                raise Blocked(f"unknown persisted stage: {stage}")
        except ItemFailure as error:
            if stage == "discover":
                return self._handle_discover_failure(state, error)
            if self.quarantine_item(state, str(error), error.blocker_kind):
                return "quarantined"
            raise
        return stage

    def _policy_matches(self, recorded):
        if recorded == self.policy_signature():
            return True
        # Legacy 2.x checkpoints stored raw protected() without __policy__.
        if isinstance(recorded, dict) and "__policy__" not in recorded and recorded == self.protected():
            return True
        return False

    def validate_checkpoint(self, state):
        if (
            state.get("workspace") != str(self.config.root)
            or state.get("scope") != self.config.scope
            or state.get("excluded") != sorted(self.config.excluded)
        ):
            raise Blocked("workspace, scope, or exclusions changed with an unfinished checkpoint; restore the configuration")
        if not self._policy_matches(state.get("policy")):
            raise Blocked("goal, configuration, or controller changed; use retry --reason to recheck under the new policy")
        committing = state.get("inflight", {}).get("phase") == "commit"
        if not committing and state.get("head") != self.head():
            self.adopt_external(
                state,
                {
                    "head": state["head"],
                    "source": state.get("source", state["baseline"]),
                    "protected": self.protected(),
                    "dirty": state.get("dirty", []),
                },
            )
            raise WorkspaceChanged()
        if not state.get("inflight") and "source" in state and state["source"] != snapshot(self.config):
            raise Blocked("source changed outside the controller between phases; preserve changes and reconcile explicitly")

    def retry(self, reason):
        if not reason.strip():
            raise ValueError("supply a concrete intervention or new investigation in --reason")
        state = self.store.get("current")
        if state:
            old_policy = state["policy"]
            new_policy = self.policy_signature()
            policy_changed = not self._policy_matches(old_policy)
            state["policy"] = new_policy
            try:
                self.validate_checkpoint(state)
            except WorkspaceChanged:
                state = self.store.get("current")
            inflight = state.get("inflight")
            if inflight and inflight["phase"] == "commit":
                if policy_changed:
                    raise Blocked("reconcile the interrupted commit with the original policy before changing configuration")
            else:
                if inflight:
                    # Operator approval can change policy, never silently adopt source or HEAD drift.
                    inflight["guard"]["protected"] = self.protected()
                    completed = inflight.get("completed_guard")
                    if completed:
                        completed["protected"] = self.protected()
                    self.verify_guard(
                        completed or inflight["guard"],
                        writable=not completed and inflight["phase"] == "implement" and not inflight.get("report_only"),
                    )
                if state.get("item_id") and policy_changed:
                    untouched = not state.get("implementation") and not changed(state["baseline"], snapshot(self.config))
                    state["stage"] = "assess" if state["stage"] == "assess" or untouched else "checks"
                    state.pop("checked_source", None)
                    state.pop("checks", None)
                    state.pop("review", None)
                    with self.store.db:
                        self.retain_rejected_findings(state)
                    state.pop("inflight", None)
            state["operator_note"] = reason
        with self.store.db:
            self.store.put("halted", None)
            self.store.put("consecutive_discover_failures", 0)
            self.store.put("operator_note", reason if not state else "")
            if state:
                self.store.put("current", state)
                if state.get("item_id"):
                    self.store.db.execute(
                        "UPDATE items SET stalls=0, status='working', blocker_kind='', quarantine_ref='' WHERE id=?",
                        (state["item_id"],),
                    )

    def abandon(self, reason):
        if not reason.strip():
            raise ValueError("provide a concrete reason for abandoning the checkpoint")
        state = self.store.get("current")
        if not state:
            with self.store.db:
                self.store.put("halted", None)
                self.store.put("consecutive_discover_failures", 0)
                self.store.event("abandoned", None, f"Cleared halted state: {reason}")
            return {"abandoned": "halted_only", "reason": reason}
        if state.get("item_id"):
            item = self.store.item(state["item_id"])
            if not item or item["status"] not in {"blocked", "proposed"}:
                raise ValueError("cannot abandon an active item checkpoint unless it is blocked; stop or finish it first")
            dirty = changed(state["baseline"], snapshot(self.config))
            if dirty:
                head = self.head()
                if not head or head == state.get("head"):
                    raise Blocked("revert or move preserved edits before abandoning this checkpoint: " + ", ".join(dirty[:10]))
                self.clean_start()
            with self.store.db:
                self.store.disposition(item["id"], "deferred", reason)
                self.store.put("last_abandoned", {"time": now(), "item_id": item["id"], "action": "abandon", "reason": reason, "state": state})
                self.store.put("current", None)
                self.store.put("halted", None)
            return {"abandoned": item["label"], "reason": reason}
        with self.store.db:
            self.store.put("last_abandoned", {"time": now(), "item_id": None, "action": "abandon_discover", "reason": reason, "state": state})
            self.store.put("current", None)
            self.store.put("halted", None)
            self.store.put("consecutive_discover_failures", 0)
            self.store.event("abandoned", None, f"Abandoned discover checkpoint: {reason}")
        return {"abandoned": "discover", "reason": reason}

    def reconcile(self, reason, commit=None, *, apply=False, expect_head=None, report_path=None):
        if not reason.strip():
            raise ValueError("provide the inspected changes and reason for reconciliation")
        state = self.store.get("current")
        if not state or not state.get("item_id"):
            raise Blocked("reconcile requires an unfinished item checkpoint")
        if state.get("inflight", {}).get("phase") == "commit":
            raise Blocked("resolve the interrupted controller commit before reconciling external work")
        if (
            state.get("workspace") != str(self.config.root)
            or state.get("scope") != self.config.scope
            or state.get("excluded") != sorted(self.config.excluded)
        ):
            raise Blocked("reconciliation cannot change the workspace or source scope")
        self.clean_start()
        before = self.guard()
        revision = None
        if commit:
            if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
                raise ValueError("--commit must be an explicit Git commit hash")
            revision = self.git("rev-parse", "--verify", commit + "^{commit}").stdout.decode().strip()
            if self.git("merge-base", "--is-ancestor", revision, before["head"], required=False).returncode:
                raise Blocked("candidate fix commit is not an ancestor of the current HEAD")
        recovered = None
        if report_path:
            inflight = state.get("inflight", {})
            token = Path(inflight.get("report", "")).stem.removeprefix("report-")
            if not token or inflight.get("phase") != "verify":
                raise Blocked("a recovered review requires the original verify invocation identity")
            active_item = self.store.item(state["item_id"])
            expected = schema("verify", token, active_item["label"], current_key=active_item["issue_key"])
            recovered = read_report(Path(report_path), expected, check_verdict=False)
        plan = {
            "item": self.store.item(state["item_id"])["label"],
            "previous_head": state["head"],
            "head": before["head"],
            "commit": revision,
            "reason": reason,
            "next_stage": "checks",
            "changed_since_baseline": changed(state["baseline"], before["source"]),
            "recovered_findings": len(recovered["findings"]) if recovered else 0,
            "applied": apply,
        }
        if not apply:
            return plan
        if expect_head is None or expect_head != before["head"]:
            raise Blocked("--expect-head must match the reviewed current HEAD; preview reconciliation again")
        self.verify_guard(before)
        fresh = {
            "cycle_id": uuid.uuid4().hex,
            "item_id": state["item_id"],
            "stage": "checks",
            "head": before["head"],
            "baseline": before["source"],
            "source": before["source"],
            "dirty": before["dirty"],
            "policy": self.policy_signature(),
            "workspace": str(self.config.root),
            "scope": self.config.scope,
            "excluded": sorted(self.config.excluded),
            "operator_note": reason,
            "reconciliation": plan,
            "implementation": {
                "summary": "Operator reconciled existing source. No previous pass is accepted; check and review the entire item's behavior."
            },
        }
        with self.store.db:
            self.store.put(
                "last_reconciliation",
                {
                    "time": now(), "before": state,
                    "accepted_workspace": self.store.get("accepted_workspace"),
                    "recovered_report": recovered, "plan": plan,
                },
            )
            self.retain_rejected_findings(state)
            if recovered:
                self.retain_rejected_findings({"inflight": {"clarification": recovered}})
            self.store.put("accepted_workspace", None)
            self.store.put("current", fresh)
            self.store.put("halted", None)
            self.store.put("operator_note", "")
            self.store.status(state["item_id"], "working", "Reconciled; fresh checks and review required")
        return plan

    def run(self, watch=False, max_items=0):
        self.config.validate_run()
        self._watch_mode = bool(watch)
        for action in ("create", "sync", "integrate"):
            if self.store.get("workspace_" + action):
                raise Blocked(f"incomplete workspace {action}; finish that workspace command before starting workers")
        halted = self.store.get("halted")
        if halted:
            raise Blocked(f"paused: {halted}; inspect status, then use retry --reason")
        self.store.render()
        completed = 0
        quarantined = 0
        receipt = {
            "pid": os.getpid(),
            "started": now(),
            "token": os.environ.get("STEADYLOOP_START_TOKEN") or uuid.uuid4().hex,
        }
        self._run_token = receipt["token"]
        self.store.begin_run(receipt)
        outcome, detail = "stopped", "Stop requested; checkpoint preserved."
        try:
            try:
                self.recover()
            except WorkspaceChanged:
                pass
            # Publish a new run and discard stale pause requests under the same
            # lock used by pause/resume, so an old guard action cannot cross a
            # controller handoff and disrupt the replacement run.
            with lifecycle.pause_mutation_lock(self.config.runtime):
                lifecycle.clear_pause(self.config.runtime, _locked=True)
                atomic_write(self.config.runtime / "active.json", json.dumps(receipt) + "\n")
            if not self.store.get("current"):
                with self.store.db:
                    self.store.put("empty_audits", 0)
            while not self.stop_requested():
                self._wait_for_pause(receipt)
                if self.stop_requested():
                    break
                result = self.advance()
                self.store.render()
                if result == "completed":
                    completed += 1
                elif result == "quarantined":
                    quarantined += 1
                if self.stop_requested():
                    break
                self._wait_for_pause(receipt)
                if self.stop_requested():
                    break
                if result == "completed" and max_items and completed >= max_items:
                    extra = f"; {quarantined} item(s) quarantined" if quarantined else ""
                    outcome, detail = "limit", f"Requested completion limit reached: {completed} verified item(s){extra}."
                    return
                if result == "idle":
                    self.notice("idle: no ready items after a full audit-topic rotation")
                    if not watch:
                        extra = f"; {quarantined} item(s) quarantined for inspection" if quarantined else ""
                        outcome, detail = "idle", f"Audit rotation found no eligible work ({completed} completed{extra})."
                        return
                    deadline = time.monotonic() + self.config.get("idle_seconds", 300)
                    while time.monotonic() < deadline and not self.stop_requested():
                        paused_for = self._wait_for_pause(receipt)
                        if paused_for:
                            deadline += paused_for
                        if self.stop_requested():
                            break
                        time.sleep(0.25)
                        if self.store.next_item():
                            break
        except Stopped as error:
            outcome, detail = "interrupted", str(error)
            raise
        except (Blocked, OSError, ValueError, subprocess.SubprocessError) as error:
            outcome, detail = "blocked", str(error)
            with self.store.db:
                self.store.put("halted", str(error))
                current = self.store.get("current")
                self.retain_rejected_findings(current)
                if current and current.get("item_id") and self.store.item(current["item_id"])["status"] != "proposed":
                    bkind = getattr(error, "blocker_kind", "")
                    self.store.status(current["item_id"], "blocked", str(error), blocker_kind=bkind or None)
            self.store.render()
            raise
        except BaseException as error:
            outcome, detail = "error", f"{type(error).__name__}: {error}"
            raise
        finally:
            try:
                self.store.finish_run(receipt["token"], outcome, detail)
            finally:
                with lifecycle.pause_mutation_lock(self.config.runtime):
                    try:
                        lifecycle.clear_pause(self.config.runtime, receipt["token"], _locked=True)
                    except (OSError, ValueError):
                        pass
                    active_path = self.config.runtime / "active.json"
                    try:
                        if active_path.exists() and json.loads(active_path.read_text(encoding="utf-8")).get("token") == receipt["token"]:
                            active_path.unlink()
                    except (FileNotFoundError, ValueError, OSError):
                        pass
                    if outcome in {"stopped", "interrupted"}:
                        try:
                            lifecycle.clear_stop(self.config.runtime, receipt["token"], _locked=True)
                        except (OSError, ValueError):
                            pass

    def notice(self, text):
        message = f"[{agents.local_stamp(now())}] {text}\n"
        if not os.environ.get("STEADYLOOP_START_TOKEN"):
            print(message, end="", flush=True)
        path = self.config.runtime / "controller.log"
        previous = path.read_bytes()[-60000:] if path.exists() else b""
        write_log(path, log_text(previous + message.encode(), 65536))


def _check_binaries_on_path(config):
    env = config.effective_env()
    path_val = env.get("PATH")
    checked = []
    for check in (*config.get("fast_checks", []), *config.get("checks", [])):
        binary = check["command"][0]
        resolved = shutil.which(binary, path=path_val)
        if not resolved and not Path(binary).is_file():
            raise ValueError(
                f"check {check['name']!r} executable {binary!r} is not on PATH; "
                "expose it on PATH or configure path_prepend in config.json"
            )
        checked.append(f"check {check['name']}: {resolved or binary}")
    if config.get("commit_on_pass", True) and not shutil.which("git", path=path_val):
        raise ValueError("git is required when commit_on_pass is enabled, but git is not on PATH")
    return checked


def _same_model_warning(config):
    impl = config.agent("implement")
    ver = config.agent("verify")
    if impl.get("model") and ver.get("model") and impl.get("model") == ver.get("model") and impl.get("provider") == ver.get("provider"):
        return f"Warning: implement and verify share the same model ({impl.get('provider') or 'default'}/{impl['model']}); consider independent models."
    return None


def _parse_config_value(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _apply_config_set(config, key, raw_value):
    value = _parse_config_value(raw_value)
    data = json.loads(json.dumps(config.data))
    parts = key.split(".")
    if len(parts) == 1:
        data[key] = value
    elif parts[0] in {"ideation", "discovery_round", "agent", "escalation_agent"} and len(parts) == 2:
        data.setdefault(parts[0], {})[parts[1]] = value
    elif parts[0] == "phase_agents" and len(parts) == 3:
        data.setdefault("phase_agents", {}).setdefault(parts[1], {})[parts[2]] = value
    else:
        raise ValueError(f"unsupported config key path: {key}")
    temporary = config.home / f".cfg-{uuid.uuid4().hex}.json"
    try:
        atomic_write(temporary, json.dumps(data, indent=2) + "\n")
        candidate = Config(temporary)
        candidate.validate_run()
        atomic_write(config.path, json.dumps(data, indent=2) + "\n")
    finally:
        if temporary.exists():
            temporary.unlink()
    return data


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--version", action="store_true", help="print the local SteadyLoop release and exit")
    result.add_argument("--config", default=str(Path(__file__).with_name("config.json")))
    commands = result.add_subparsers(dest="action")
    version = commands.add_parser("version", help="show the local release and installation integrity without opening project state")
    version.add_argument("--json", action="store_true", help="machine-readable release and installation details")
    for name in ("run", "start"):
        run = commands.add_parser(name, help="run in the foreground" if name == "run" else "start a detached controller")
        run.add_argument("--watch", action="store_true", help="repeat audits after idle intervals")
        run.add_argument("--max-items", type=int, default=0, help="optional completion limit; 0 means unlimited")
        run.add_argument("--agent", choices=agents.DRIVERS, help="override the default driver for this run")
    installer = commands.add_parser("install", help="copy the shared template into a project")
    installer.add_argument("project")
    installer.add_argument("--directory", default="loop")
    installer.add_argument("--upgrade", action="store_true")
    setup = commands.add_parser("setup", help="configure the project copy with actual scope and checks")
    setup.add_argument("--agent", choices=agents.DRIVERS, default="hermes")
    setup.add_argument("--profile", help="Hermes profile for workers; omitted means inherit the invoking profile")
    setup.add_argument("--root")
    setup.add_argument("--scope", action="append", required=True)
    setup.add_argument("--check-json", action="append", required=True, help="a JSON argv array or named check object; repeat for each check")
    setup.add_argument("--fast-check-json", action="append", default=[], help="optional fast pre-check JSON argv array or named check object")
    setup.add_argument("--goal", required=True)
    setup.add_argument("--no-commit", action="store_true", help="leave verified edits uncommitted when the project permits it")
    doctor = commands.add_parser("doctor", help="check configuration, check executables, and CLI capabilities")
    doctor.add_argument("--agent", choices=agents.DRIVERS, default="hermes")
    doctor.add_argument("--profile", help="check a specific Hermes profile")
    doctor.add_argument("--probe", action="store_true", help="run a minimal live PROBE_OK call for each configured phase pin")
    commands.add_parser("validate", help="validate configuration without invoking an agent")
    st = commands.add_parser("status", help="show checkpoint, queue counts, and item statuses")
    st.add_argument("--full", action="store_true", help="include full last_audit payload")
    commands.add_parser("metrics", help="show throughput, repair rates, discovery coverage, and hotspots")
    cfg = commands.add_parser("config", help="inspect or update operational configuration safely")
    cfg_sub = cfg.add_subparsers(dest="config_op", required=True)
    cfg_sub.add_parser("show", help="print current config.json")
    cfg_set = cfg_sub.add_parser("set", help="update one config key (e.g. idle_seconds, agent.timeout_seconds, ideation.enabled)")
    cfg_set.add_argument("key")
    cfg_set.add_argument("value")
    waiter = commands.add_parser("wait", help="wait for one controller run to exit; suitable for Hermes completion notifications")
    waiter.add_argument("--run-id", required=True, help="the exact run identity printed by start")
    waiter.add_argument("--attention", action="store_true", help="also return when a new approval needs attention")
    waiter.add_argument("--after-event", type=int, default=0, help="last delivered event ID")
    stop = commands.add_parser("stop", help="stop after the current phase")
    stop.add_argument("--now", action="store_true", help="interrupt the active process group")
    stop.add_argument("--expect-run-id", help="refuse the request if the active run identity changed")
    pause = commands.add_parser("pause", help="finish the current phase, then wait without exiting")
    pause.add_argument("--owner", default="operator", help="pause owner recorded for resume authorization")
    pause.add_argument("--expect-run-id", help="refuse the request if the active run identity changed")
    resume = commands.add_parser("resume", help="resume a paused controller without starting a new run")
    resume.add_argument("--owner", help="require this pause owner before resuming")
    resume.add_argument("--expect-run-id", help="refuse the request if the active run identity changed")
    retry = commands.add_parser("retry", help="clear a blocker after an operator intervention")
    retry.add_argument("--reason", required=True)
    abandon = commands.add_parser("abandon", help="abandon a stopped discover or blocked-item checkpoint")
    abandon.add_argument("--reason", required=True)
    reconcile = commands.add_parser("reconcile", help="preview adoption of external work; --apply requires a reviewed HEAD")
    reconcile.add_argument("--reason", required=True)
    reconcile.add_argument("--commit", help="existing fix commit hash; must be an ancestor of current HEAD")
    reconcile.add_argument("--report", help="recover findings as candidates from the original rejected verify report")
    reconcile.add_argument("--apply", action="store_true")
    reconcile.add_argument("--expect-head", help="current HEAD from the reviewed preview; required with --apply")
    selection = commands.add_parser("agent", help="pin one phase's Hermes profile, provider, and model without resetting project setup")
    selection.add_argument("--phase", required=True, choices=("assess", "implement", "verify", "discover", "escalation"))
    selection.add_argument("--profile", required=True)
    selection.add_argument("--provider")
    selection.add_argument("--model", required=True)
    selection.add_argument("--reasoning")
    selection.add_argument("--max-turns", type=int)
    selection.add_argument("--timeout", type=float)
    selection.add_argument("--inactivity-timeout", type=float)
    for name in ("approve", "reopen", "show"):
        command = commands.add_parser(name)
        command.add_argument("id")
    for name in ("dismiss", "defer", "duplicate", "resolve"):
        command = commands.add_parser(name, help="record an operator queue decision; resolve schedules verification")
        command.add_argument("id")
        command.add_argument("--reason", required=True)
        if name == "duplicate":
            command.add_argument("--of", dest="target", required=True)
        if name == "resolve":
            command.add_argument("--commit", help="candidate existing fix; does not bypass verification")
    commands.add_parser("events", help="durable recent queue decisions and attention events")
    search = commands.add_parser("search", help="read-only ledger search, including historical dispositions")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=20)
    ledger_cmd = commands.add_parser("ledger", help="read-only complete ledger of completed, dismissed, duplicate, blocked, and deferred items")
    ledger_cmd.add_argument("--status", choices=("done", "dismissed", "duplicate", "blocked", "deferred"))
    ledger_cmd.add_argument("--limit", type=int, default=500)
    worktree = commands.add_parser("workspace", help="manage a reusable isolated Git checkout")
    worktree.add_argument("operation", choices=("create", "status", "sync", "integrate", "remove"))
    worktree.add_argument("--expect-head", help="reviewed operator HEAD required for integration")
    worktree.add_argument("--force", action="store_true", help="remove an isolated worktree even if it has unintegrated commits")
    sync = commands.add_parser("sync", help="reassess open non-active items against current source without blindly closing them")
    sync.add_argument("--reason", required=True)
    add = commands.add_parser("add", help="queue an explicitly requested problem or idea")
    add.add_argument("kind", choices=["problem", "idea"])
    add.add_argument("--title", required=True)
    add.add_argument("--area", required=True)
    add.add_argument("--evidence", required=True)
    add.add_argument("--acceptance", required=True)
    add.add_argument("--key", help="stable deduplication key; defaults to area + title")
    add.add_argument("--priority", choices=["p0", "p1", "p2", "p3"], default="p1")
    add.add_argument("--impact", choices=["low", "medium", "high"], default="medium")
    add.add_argument("--effort", choices=["small", "medium", "large"], default="medium")
    return result


def main():
    arguments = parser()
    args = arguments.parse_args()
    if not args.version and args.action is None:
        arguments.error("the following arguments are required: action")
    os.umask(0o077)
    store = None
    try:
        source = Path(__file__).parent
        if args.version:
            print(f"SteadyLoop {distribution.read_version(source)}")
            return 0
        if args.action == "version":
            release = distribution.release_info(source)
            if args.json:
                print(json.dumps(release, indent=2))
            else:
                print(f"SteadyLoop {release['version']}\nPath: {release['path']}")
                print(f"Installation: {release['installation_state']}")
                if release["installation_state"] in {"ready", "installing"}:
                    print(f"Recorded release: {release['installed_version'] or 'unversioned'}")
                changed_files = release["modified_files"]
                print(
                    "Managed file changes: "
                    + (", ".join(changed_files) if changed_files else "none" if changed_files == [] else "no integrity record")
                )
            return 0
        if args.action == "install":
            destination = distribution.install(source, args.project, args.directory, args.upgrade)
            print(f"Installed SteadyLoop {distribution.read_version(destination)} at {destination} (writable project copy).")
            print(
                "Upgrade preserved project state; inspect status before resuming."
                if args.upgrade
                else "Next: setup, doctor, then start or run."
            )
            return 0
        master = (source / distribution.SEAL).exists()
        if master and args.action != "doctor":
            raise ValueError("this is the read-only master template; use install PROJECT, then operate the project copy")
        if args.action == "doctor":
            print(f"SteadyLoop {distribution.read_version(source)} at {source}")
            print(distribution.verify_template(source))
            if master:
                print(agents.doctor(args.agent, args.profile))
                return 0
        config = Config(args.config)
        if args.action in {"run", "start"} and args.agent:
            settings = config.get("agent", {})
            if settings.get("driver") != args.agent:
                config.data["agent"] = {"driver": args.agent, "timeout_seconds": settings.get("timeout_seconds", 0)}
        if args.action == "stop":
            receipt = lifecycle.request_stop(config, args.now, args.expect_run_id)
            if receipt is None:
                print("No active controller is running.")
                return 0
            print(f"Stop requested for run {receipt['token']}. Partial work is preserved.")
            return 0
        if args.action in {"pause", "resume"}:
            if args.action == "pause":
                receipt, created = lifecycle.request_pause(config, args.owner, args.expect_run_id)
                print(
                    f"Pause requested for run {receipt['token']}. The controller will finish the current phase, "
                    "save its checkpoint, and wait without exiting." if created else
                    f"Pause is already requested for run {receipt['token']}."
                )
            else:
                receipt, removed = lifecycle.resume_pause(config, args.owner, args.expect_run_id)
                print(
                    f"Resume requested for run {receipt['token']}." if removed else
                    f"No pause request is pending for run {receipt['token']}."
                )
            return 0
        if args.action in {"validate", "doctor"}:
            config.validate_run()
            if args.action == "doctor":
                env = config.effective_env()
                for line_out in _check_binaries_on_path(config):
                    print(line_out)
                profiles = (
                    {args.profile}
                    if args.profile
                    else {config.agent(phase).get("profile") for phase in ("assess", "implement", "verify", "discover")}
                )
                for profile in sorted(profiles, key=lambda value: value or ""):
                    print(agents.doctor(args.agent, profile, env=env))
                warning = _same_model_warning(config)
                if warning:
                    print(warning)
                if args.probe:
                    seen_pins = set()
                    for phase in ("assess", "implement", "verify", "discover"):
                        sel = config.agent(phase)
                        if "driver" not in sel:
                            continue
                        pin = (sel["driver"], sel.get("profile"), sel.get("provider"), sel.get("model"), sel.get("reasoning"))
                        if pin in seen_pins:
                            continue
                        seen_pins.add(pin)
                        print(agents.probe(*pin, env=env))
            print("Configuration valid." + (" Provider probes passed." if getattr(args, "probe", False) else " Project checks have not been executed."))
            return 0
        if args.action == "config":
            if args.config_op == "show":
                print(json.dumps(config.data, indent=2))
                return 0
            with controller_lock(config):
                updated = _apply_config_set(config, args.key, args.value)
            print(json.dumps({"updated": args.key, "config": updated}, indent=2))
            return 0
        if args.action == "agent":
            with controller_lock(config):
                base_agent = config.get("agent") or {}
                current_sel = config.get("escalation_agent") or {} if args.phase == "escalation" else config.agent(args.phase)
                timeout_val = (
                    args.timeout if args.timeout is not None
                    else current_sel.get("timeout_seconds", base_agent.get("timeout_seconds", 1800))
                )
                inactivity_val = (
                    args.inactivity_timeout if args.inactivity_timeout is not None
                    else current_sel.get("inactivity_timeout_seconds", base_agent.get("inactivity_timeout_seconds"))
                )
                max_turns_val = (
                    args.max_turns if args.max_turns is not None
                    else current_sel.get("max_turns")
                )
                settings = {
                    "driver": "hermes",
                    "profile": args.profile,
                    "model": args.model,
                    "timeout_seconds": timeout_val,
                }
                if inactivity_val is not None:
                    settings["inactivity_timeout_seconds"] = inactivity_val
                if max_turns_val is not None and max_turns_val > 0:
                    settings["max_turns"] = max_turns_val
                if args.provider:
                    settings["provider"] = args.provider
                if args.reasoning:
                    settings["reasoning"] = args.reasoning
                if any(
                    not isinstance(value, str) or not value.strip()
                    for key, value in settings.items()
                    if key not in {"timeout_seconds", "inactivity_timeout_seconds", "max_turns"}
                ):
                    raise ValueError("profile, model, and reasoning must be nonempty")
                if args.phase == "escalation":
                    config.data["escalation_agent"] = settings
                else:
                    config.data.setdefault("phase_agents", {})[args.phase] = settings
                config.validate_run()
                atomic_write(config.path, json.dumps(config.data, indent=2) + "\n")
            print(json.dumps({"phase": args.phase, "agent": settings}, indent=2))
            print("Selection saved. An unfinished checkpoint must be retried or reconciled before starting; prior verification is invalidated.")
            return 0
        if args.action in {"search", "show", "ledger"}:
            if args.action == "search" and (not args.query.strip() or not 1 <= args.limit <= 100):
                raise ValueError("search needs nonempty text and a limit between 1 and 100")
            if args.action == "ledger" and not 1 <= args.limit <= 2000:
                raise ValueError("ledger limit must be between 1 and 2000")
            db_path = config.runtime / "state.sqlite3"
            if not db_path.exists():
                if args.action == "ledger":
                    print(json.dumps({"total": 0, "items": []}, indent=2))
                    return 0
                raise ValueError("no state database yet; run setup or add work first")
            uri = db_path.as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as handle:
                handle.row_factory = sqlite3.Row
                if args.action == "show":
                    prefix, identifier = item_identity(args.id)
                    row = handle.execute("SELECT * FROM items WHERE id=?", (identifier,)).fetchone()
                    item = Store.public(row)
                    if not item or (prefix and not item["label"].startswith(prefix + "-")):
                        raise ValueError("unknown item")
                    print(json.dumps(display_times(item), indent=2))
                    return 0
                if args.action == "ledger":
                    statuses = (args.status,) if args.status else ("done", "dismissed", "duplicate", "blocked", "deferred")
                    placeholders = ",".join("?" for _ in statuses)
                    total = handle.execute(
                        f"SELECT COUNT(*) FROM items WHERE status IN ({placeholders})", statuses
                    ).fetchone()[0]
                    rows = handle.execute(
                        f"SELECT * FROM items WHERE status IN ({placeholders}) ORDER BY updated DESC, id DESC LIMIT ?",
                        (*statuses, args.limit),
                    ).fetchall()
                    entries = [
                        {
                            "label": item["label"],
                            "kind": item["kind"],
                            "status": item["status"],
                            "key": item["issue_key"],
                            "area": item["area"],
                            "title": item["title"],
                            "revision": item["revision"],
                            "reason": item["disposition_reason"] or item["last_failure"] or item["summary"],
                            "updated": item["updated"],
                        }
                        for row in rows
                        for item in (Store.public(row),)
                    ]
                    print(json.dumps(display_times({"total": total, "items": entries}), indent=2))
                    return 0
                rows = handle.execute(
                    """SELECT * FROM items WHERE instr(lower(
                    title || ' ' || issue_key || ' ' || area || ' ' || evidence || ' ' || acceptance), ?) > 0
                    ORDER BY updated DESC,id DESC LIMIT ?""",
                    (args.query.lower(), args.limit),
                ).fetchall()
                print(json.dumps(display_times([Store.public(x) for x in rows]), indent=2))
            return 0
        store = Store(config)
        if args.action == "setup":
            with controller_lock(config):
                configure(args, config, store)
            print("Configured. Run doctor to check the CLIs and check binaries, then start or run the project loop.")
            return 0
        if args.action == "start":
            if args.max_items < 0 or store.get("halted"):
                raise ValueError("negative completion limit or paused checkpoint; inspect status before starting")
            release = distribution.read_version(source)
            receipt = lifecycle.start(config, args.agent, args.watch, args.max_items)
            halted = store.get("halted")
            if halted:
                raise ValueError(f"controller paused during startup: {halted}")
            current = store.get("current")
            control = [sys.executable, str(Path(__file__).with_name("run.py")), "--config", str(config.path)]
            print(f"Background launch confirmed: PID {receipt['pid']}; controller readiness and lock verified.")
            print(f"SteadyLoop {release}")
            print(f"Run ID: {receipt['token']}")
            print(f"Current phase: {current['stage'] if current else 'starting'}. Project copy: {config.home}")
            print(
                "Startup confirmation does not mean repairs are finished. For exit alerts in a persistent Hermes chat, "
                "register the Exit watcher below through terminal with background=true and notify=true. "
                "Then report this receipt and end your turn. Do not poll status or logs. "
                "No chat alert is registered by start itself; record the notification task ID before promising alerts. "
                "A standalone one-shot caller should return now; it cannot promise a later chat notification."
            )
            print("Status (for a later progress request): " + shlex.join(control + ["status"]))
            print("Stop: " + shlex.join(control + ["stop"]))
            print(
                "Exit watcher (required for exit alerts; background notification task): "
                + shlex.join(control + ["wait", "--run-id", receipt["token"]])
            )
            return 0
        if args.action == "wait":
            result = lifecycle.wait_for_exit(config, store, args.run_id, args.attention, args.after_event)
            print(json.dumps({"project": str(config.root), **display_times(result)}, indent=2))
            return 2 if result["outcome"] in {"blocked", "error", "lost"} else 0
        if args.action == "metrics":
            print(json.dumps(display_times(store.metrics_summary()), indent=2))
            return 0
        if args.action == "status":
            current = store.get("current")
            release = distribution.release_info(source)
            reconciliation = store.get("last_reconciliation")
            all_items = store.items()
            current_item = store.item(current["item_id"]) if current and current.get("item_id") else None
            last_audit = store.get("last_audit")
            if last_audit and not args.full:
                rep = last_audit.get("report") or {}
                last_audit = {
                    "topic": last_audit.get("topic"),
                    "mode": last_audit.get("mode"),
                    "slice": last_audit.get("slice"),
                    "time": last_audit.get("time"),
                    "findings_count": len(rep.get("findings") or []),
                    "summary": line(rep.get("summary", ""), 240),
                }
            counts = {}
            for x in all_items:
                counts[x["status"]] = counts.get(x["status"], 0) + 1
            controller = lifecycle.active(config)
            pause_state, pause_request = lifecycle.pause_status(config.runtime, controller)
            if controller:
                controller["pause_state"] = pause_state
                controller["pause_owner"] = pause_request["owner"] if pause_request else ""
            print(
                json.dumps(
                    display_times({
                        "version": release["version"],
                        "installation": release,
                        "agents": {phase: config.agent(phase) for phase in ("assess", "implement", "verify", "discover")},
                        "controller": controller,
                        "stop_requested": (config.runtime / "STOP").exists(),
                        "halted": store.get("halted"),
                        "stage": current.get("stage") if current else "idle",
                        "item": current_item["label"] if current_item else None,
                        "item_id": current.get("item_id") if current else None,
                        "inflight": {
                            k: v for k, v in (current or {}).get("inflight", {}).items()
                            if k not in {"guard", "completed_guard", "clarification"}
                        },
                        "last_error": (current or {}).get("last_error"),
                        "reconciliation": reconciliation["plan"] if reconciliation else None,
                        "last_audit": last_audit,
                        "last_run": store.run_result(),
                        "queue_counts": counts,
                        "quarantined": [x["label"] for x in all_items if x["status"] == "blocked" and x.get("blocker_kind")],
                        "attention": [x["label"] for x in all_items if x["status"] == "proposed"],
                        "items": [
                            {k: x[k] for k in ("label", "kind", "status", "priority", "impact", "effort", "title", "attempts", "stalls", "blocker_kind", "last_failure")}
                            for x in all_items
                        ],
                    }),
                    indent=2,
                )
            )
            return 0
        if args.action == "events":
            print(json.dumps(display_times([dict(x) for x in store.db.execute("SELECT * FROM events ORDER BY id")]), indent=2))
            return 0
        if args.action in {"add", "approve", "reopen", "dismiss", "defer", "duplicate", "resolve", "sync"}:
            queue_action(args, store)
            store.render()
            return 0
        if args.action == "workspace" and args.operation == "status":
            print(json.dumps(display_times(workspace.state(Controller(config, store))), indent=2))
            return 0
        with controller_lock(config) as lock_fd:
            if args.action == "workspace":
                controller = Controller(config, store, lock_fd)
                if args.operation == "create":
                    result = workspace.create(controller, atomic_write)
                elif args.operation == "sync":
                    result = workspace.sync(controller)
                elif args.operation == "remove":
                    result = workspace.remove(controller, atomic_write, force=args.force)
                else:
                    result = workspace.integrate(controller, args.expect_head)
                print(json.dumps(display_times(result), indent=2))
            elif args.action == "run":
                if args.max_items < 0:
                    raise ValueError("--max-items cannot be negative")
                stop = config.runtime / "STOP"
                with lifecycle.pause_mutation_lock(config.runtime):
                    if stop.exists():
                        stop.unlink()
                controller = Controller(config, store, lock_fd)

                def stop_signal(_number, _frame):
                    controller.interrupted = True

                signal.signal(signal.SIGINT, stop_signal)
                signal.signal(signal.SIGTERM, stop_signal)
                controller.run(args.watch, args.max_items)
            elif args.action == "retry":
                Controller(config, store, lock_fd).retry(args.reason)
                print("Blocker cleared. Run again to recover the saved phase.")
            elif args.action == "abandon":
                result = Controller(config, store, lock_fd).abandon(args.reason)
                print(json.dumps(result, indent=2))
            elif args.action == "reconcile":
                plan = Controller(config, store, lock_fd).reconcile(
                    args.reason, args.commit, apply=args.apply,
                    expect_head=args.expect_head, report_path=args.report,
                )
                print(json.dumps(plan, indent=2))
                print(
                    "Checkpoint prepared for fresh checks and review; controller remains stopped."
                    if args.apply
                    else "Preview only. Inspect the changes, then use --apply --expect-head with this HEAD. No prior verification will be reused."
                )
                if not args.apply:
                    return 0
            store.render()
        return 0
    except Stopped as error:
        print(str(error), file=sys.stderr)
        return 130
    except (Blocked, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Loop stopped: {error}", file=sys.stderr)
        return 2
    finally:
        if store:
            store.close()


def _reject_stopped_checkpoint(args, store):
    if not args.reason.strip():
        raise ValueError("provide evidence or a concrete reason")
    with controller_lock(store.config):
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            state = store.get("current")
            item = store.item(args.id)
            if not item or not state or state.get("item_id") != item["id"] or item["status"] not in {"blocked", "proposed"}:
                raise ValueError("cannot change an unknown or active item; stop and finish/reconcile its checkpoint first")
            dirty = changed(state["baseline"], snapshot(store.config))
            if dirty:
                controller = Controller(store.config, store)
                head = controller.head()
                if not head or head == state.get("head"):
                    raise Blocked("revert or move preserved edits before abandoning this checkpoint: " + ", ".join(dirty[:10]))
                controller.clean_start()
            status = {"dismiss": "dismissed", "defer": "deferred", "duplicate": "duplicate"}[args.action]
            store.disposition(item["id"], status, args.reason, getattr(args, "target", None))
            store.put("last_abandoned", {"time": now(), "item_id": item["id"], "action": args.action, "reason": args.reason, "state": state})
            store.put("current", None)
            store.put("halted", None)
    print("Recorded 1 queue decision(s). Abandoned stopped checkpoint; no item was marked verified by this command.")


def queue_action(args, store):
    if args.action in {"dismiss", "defer", "duplicate"}:
        current_id = (store.get("current") or {}).get("item_id")
        target_item = store.item(args.id)
        if target_item and target_item["id"] == current_id and target_item["status"] in {"blocked", "proposed"}:
            _reject_stopped_checkpoint(args, store)
            return
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        if args.action == "add":
            finding = {
                "kind": args.kind,
                "key": args.key or f"{args.area}: {args.title}",
                "title": args.title,
                "area": args.area,
                "evidence": args.evidence,
                "acceptance": args.acceptance,
                "priority": args.priority,
                "impact": getattr(args, "impact", "medium"),
                "effort": getattr(args, "effort", "medium"),
                "risk": "low",
                "reopen": False,
            }
            identifier, _ = store.add(finding, approved=True)
            print(store.item(identifier)["label"])
        elif args.action in {"dismiss", "defer", "duplicate", "resolve", "sync"}:
            if not args.reason.strip():
                raise ValueError("provide evidence or a concrete reason")
            current_id = (store.get("current") or {}).get("item_id")
            items = (
                [x for x in store.items() if x["status"] in {"ready", "candidate", "proposed", "deferred"} and x["id"] != current_id]
                if args.action == "sync"
                else [store.item(args.id)]
            )
            for item in items:
                if not item or item["id"] == current_id or item["status"] in {"working", "verifying"}:
                    raise ValueError("cannot change an unknown or active item; stop and finish/reconcile its checkpoint first")
                if args.action in {"resolve", "sync"}:
                    if item["status"] in TERMINAL:
                        raise ValueError("reopen terminal items explicitly before reassessment")
                    revision = getattr(args, "commit", None)
                    controller = Controller(store.config, store)
                    if revision and (
                        not re.fullmatch(r"[0-9a-fA-F]{7,40}", revision)
                        or controller.git("merge-base", "--is-ancestor", revision, "HEAD", required=False).returncode
                    ):
                        raise ValueError("candidate commit must be an explicit ancestor of the current HEAD")
                    store.db.execute(
                        "UPDATE items SET status=?,resolution_request=?,updated=? WHERE id=?",
                        ("candidate", json.dumps({"reason": args.reason, "commit": revision}), now(), item["id"]),
                    )
                    store.event("reassess", item["id"], args.reason)
                else:
                    store.disposition(
                        item["id"],
                        {"dismiss": "dismissed", "defer": "deferred", "duplicate": "duplicate"}[args.action],
                        args.reason,
                        getattr(args, "target", None),
                    )
            print(f"Recorded {len(items)} queue decision(s). No item was marked verified by this command.")
        else:
            item = store.item(args.id)
            expected = {"proposed", "deferred"} if args.action == "approve" else TERMINAL | {"deferred", "blocked"}
            if not item or item["status"] not in expected:
                raise ValueError(f"{args.action} requires an item with status in {sorted(expected)}")
            store.status(item["id"], "working" if (store.get("current") or {}).get("item_id") == item["id"] else "ready")
            store.db.execute(
                "UPDATE items SET approved=?,stalls=0,resolution_request=?,disposition_reason=?,duplicate_of=NULL,blocker_kind='',quarantine_ref='' WHERE id=?",
                (1 if args.action == "approve" else item["approved"], "", "", item["id"]),
            )
            store.event(args.action, item["id"], "Explicit operator queue action")
        if args.action not in {"dismiss", "defer", "duplicate"}:
            store.put("empty_audits", 0)


def configure(args, config, store):
    if store.get("current"):
        raise ValueError("an unfinished checkpoint exists; edit its configuration deliberately and use retry, or finish it first")
    data = json.loads(json.dumps(config.data))
    root = str(Path(args.root).expanduser().resolve()) if args.root else data.get("root", "..")
    resolved_root = (config.home / root).resolve()
    if (store.items() or store.get("workspace")) and resolved_root != config.root:
        raise ValueError("use a fresh project copy to change workspace; the existing queue belongs to this project")
    checks = []
    for index, encoded in enumerate(args.check_json, 1):
        value = json.loads(encoded)
        checks.append({"name": f"check-{index}", "command": value, "timeout_seconds": 0} if isinstance(value, list) else value)
    fast_checks = []
    for index, encoded in enumerate(getattr(args, "fast_check_json", []) or [], 1):
        value = json.loads(encoded)
        fast_checks.append({"name": f"fast-{index}", "command": value, "timeout_seconds": 0} if isinstance(value, list) else value)
    prev_agent = data.get("agent") or {}
    agent_cfg = {
        "driver": args.agent,
        "timeout_seconds": prev_agent.get("timeout_seconds", 1800),
        "inactivity_timeout_seconds": prev_agent.get("inactivity_timeout_seconds", 900),
    }
    if args.profile:
        agent_cfg["profile"] = args.profile
    data.update(
        root=root, scope=args.scope, checks=checks, agent=agent_cfg,
        commit_on_pass=not args.no_commit,
    )
    if fast_checks:
        data["fast_checks"] = fast_checks
    data.setdefault("phase_agents", {})
    temporary = config.home / f".setup-{uuid.uuid4().hex}.json"
    try:
        atomic_write(temporary, json.dumps(data, indent=2) + "\n")
        candidate = Config(temporary)
        candidate.validate_run()
        if not args.goal.strip():
            raise ValueError("provide a concrete goal")
        if any(item["status"] not in TERMINAL and not candidate.in_scope(item["area"]) for item in store.items()):
            raise ValueError("new scope excludes unresolved queue items")
        atomic_write(config.path, json.dumps(data, indent=2) + "\n")
        atomic_write(config.home / "goal.md", "# Goal\n\n" + args.goal.strip() + "\n")
    finally:
        if temporary.exists():
            temporary.unlink()


if __name__ == "__main__":
    sys.exit(main())
