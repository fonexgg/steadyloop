"""Configuration, filesystem snapshots, locks, SQLite ledger, project memory, and board rendering."""

import contextlib
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import agents
import install as distribution


DISCOVERY_LENSES = (
    ("bug_hunt", "requirements, missing behavior, and end-to-end contracts"),
    ("bug_hunt", "state transitions, invariants, and persistence/recovery"),
    ("bug_hunt", "partial failures, timeouts, retries, and cleanup"),
    ("bug_hunt", "concurrency, duplicate work, ordering, and security boundaries"),
    ("gap_analysis", "spec-vs-code gaps, unfinished user journeys, and missing CLI/API/UI wiring"),
    ("ideate", "high-leverage architecture, performance, test-infrastructure, and product improvements"),
)
LENSES = tuple(topic for _, topic in DISCOVERY_LENSES)
TERMINAL = {"done", "dismissed", "duplicate"}
STATUSES = {"candidate", "ready", "working", "verifying", "blocked", "proposed", "deferred", *TERMINAL}
PRIORITY = {"p0": 0, "p1": 1, "p2": 2, "p3": 3}
RISK = {"low": 0, "medium": 1, "high": 2}
IMPACT = {"low": 0, "medium": 1, "high": 2}
EFFORT = {"small": 0, "medium": 1, "large": 2}
TIME_KEYS = {"started", "finished", "stamp", "time", "created", "updated", "last_run"}
TIME_COLUMNS = {
    "items": ("created", "updated"),
    "completions": ("stamp",),
    "runs": ("started", "finished"),
}
ITEM_EXTRA_COLUMNS = {
    "origin": "TEXT NOT NULL DEFAULT 'legacy'",
    "approved": "INTEGER NOT NULL DEFAULT 0",
    "assessment": "TEXT NOT NULL DEFAULT ''",
    "resolution": "TEXT NOT NULL DEFAULT ''",
    "parent_id": "INTEGER",
    "duplicate_of": "INTEGER",
    "disposition_reason": "TEXT NOT NULL DEFAULT ''",
    "resolution_request": "TEXT NOT NULL DEFAULT ''",
    "impact": "TEXT NOT NULL DEFAULT 'medium'",
    "effort": "TEXT NOT NULL DEFAULT 'medium'",
    "depends_on": "TEXT NOT NULL DEFAULT '[]'",
    "blocker_kind": "TEXT NOT NULL DEFAULT ''",
    "quarantine_ref": "TEXT NOT NULL DEFAULT ''",
    "created_head": "TEXT NOT NULL DEFAULT ''",
    "plan_hint": "TEXT NOT NULL DEFAULT ''",
}
BASE_TABLES = {"meta", "items", "completions", "runs", "events"}
V4_TABLES = {"project_notes", "discovery_coverage", "phase_metrics"}
REQUIRED_TABLES = BASE_TABLES | V4_TABLES
_HASH_CACHE = {}
_HASH_CACHE_MAX = 200000
_RACY_WINDOW_NS = 1_000_000_000
_AREA_SPLIT_RE = re.compile(r"[\s#,;(]")


class Blocked(RuntimeError):
    pass


class Stopped(RuntimeError):
    pass


class WorkspaceChanged(RuntimeError):
    pass


def now():
    return int(time.time() * 1000)


def display_times(value):
    """Replace stored epoch stamps with local Finnish text in any outgoing payload."""
    if isinstance(value, dict):
        return {
            key: (
                agents.local_stamp(item)
                if key in TIME_KEYS and not isinstance(item, (dict, list))
                else display_times(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [display_times(item) for item in value]
    return value


def epoch(value):
    """Parse a stored stamp into an epoch-millisecond integer (legacy text included)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return value
        try:
            parsed = dt.datetime.fromisoformat(text)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return int(parsed.timestamp() * 1000)
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def line(value, limit=240):
    text = " ".join(str(value).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def log_text(value, cap):
    return value.decode(errors="replace").encode("utf-8")[-cap:].decode("utf-8", errors="ignore")


def atomic_write(path, text):
    path = Path(path)
    if path.is_symlink():
        raise Blocked(f"refusing to replace symlink: {path}")
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    try:
        distribution.write_file(path, text.encode("utf-8"))
    except ValueError as error:
        raise Blocked(str(error)) from error


def write_log(path, text):
    """Tear-free bounded log write without directory fsync overhead on every flush."""
    path = Path(path)
    if path.is_symlink():
        raise Blocked(f"refusing to replace symlink: {path}")
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(text.encode("utf-8"))
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def relative_path(text):
    path = PurePosixPath(text)
    if not text or path.is_absolute() or ".." in path.parts or str(path) == ".":
        raise ValueError(f"expected a named path inside the workspace: {text!r}")
    return str(path)


def argv(value, label):
    if not isinstance(value, list) or not value or any(not isinstance(x, str) or not x for x in value):
        raise ValueError(f"{label} must be a nonempty JSON array of argument strings")
    return value


def item_identity(identifier):
    if not isinstance(identifier, str):
        return None, identifier
    match = re.fullmatch(r"(?:(P|I)-)?(\d+)", identifier)
    if not match:
        raise ValueError("expected a queue label or numeric item ID")
    return match.group(1), int(match.group(2))


def _validate_agent_dict(agent):
    allowed = {
        "command", "timeout_seconds", "inactivity_timeout_seconds",
        "driver", "model", "provider", "reasoning", "profile", "max_turns",
    }
    if not isinstance(agent, dict) or set(agent) - allowed:
        raise ValueError(
            "agent configuration supports driver/model/provider/reasoning/profile/max_turns or command, "
            "and timeout_seconds/inactivity_timeout_seconds"
        )
    if "driver" in agent and (agent["driver"] not in agents.DRIVERS or "command" in agent):
        raise ValueError("choose the hermes driver or a custom command, not both")
    for option in ("model", "provider", "reasoning", "profile"):
        if option in agent and (not isinstance(agent[option], str) or not agent[option].strip()):
            raise ValueError(f"agent {option} must be a nonempty string")
    if "max_turns" in agent:
        val = agent["max_turns"]
        if type(val) is not int or val < 0:
            raise ValueError("agent max_turns must be a nonnegative integer")
    for tkey in ("timeout_seconds", "inactivity_timeout_seconds"):
        if tkey in agent:
            val = agent[tkey]
            if type(val) not in (int, float) or val < 0:
                raise ValueError(f"agent {tkey} must be a nonnegative number")


def _validate_checks(checks, label="checks", required=True):
    if not isinstance(checks, list) or (required and not checks):
        if required:
            raise ValueError("configure at least one real verification check; completion cannot bypass checks")
        raise ValueError(f"{label} must be a JSON array")
    seen = set()
    allowed = {"name", "command", "timeout_seconds", "inactivity_timeout_seconds", "continue_on_fail"}
    for check in checks:
        if not isinstance(check, dict) or set(check) - allowed:
            raise ValueError(f"each {label} entry supports name, command, timeout_seconds, inactivity_timeout_seconds, and continue_on_fail")
        name = check.get("name")
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError("check names must be nonempty and unique")
        seen.add(name)
        argv(check.get("command"), f"check {name}")
        for tkey in ("timeout_seconds", "inactivity_timeout_seconds"):
            timeout = check.get(tkey, 0)
            if type(timeout) not in (int, float) or timeout < 0:
                raise ValueError(f"invalid {tkey} for check {name}")
        if "continue_on_fail" in check and type(check["continue_on_fail"]) is not bool:
            raise ValueError(f"continue_on_fail for check {name} must be a boolean")


class Config:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.home = self.path.parent
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        allowed = {
            "root", "scope", "agent", "phase_agents", "escalation_agent", "checks", "fast_checks",
            "auto_qol", "commit_on_pass", "repeat_failure_limit", "max_attempts", "idle_seconds",
            "recent_completed", "retained_logs", "log_tail_bytes", "excluded_names",
            "report_repair_attempts", "inactivity_timeout_seconds", "fail_fast_checks",
            "quarantine_policy", "assess_mode", "discovery_round", "ideation", "transient_retry_limit",
            "transient_backoff_seconds", "clean_slate_after_attempt", "env", "path_prepend",
        }
        if not isinstance(self.data, dict) or set(self.data) - allowed:
            raise ValueError("configuration must be an object using the documented keys")
        for name in ("auto_qol", "commit_on_pass", "fail_fast_checks"):
            if name in self.data and type(self.data[name]) is not bool:
                raise ValueError(f"{name} must be a JSON boolean")
        for name in ("scope", "excluded_names", "path_prepend"):
            value = self.data.get(name, [])
            if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
                raise ValueError(f"{name} must be an array of strings")
        if "env" in self.data:
            env_val = self.data["env"]
            if not isinstance(env_val, dict) or any(
                not isinstance(k, str) or not k or not isinstance(v, str) for k, v in env_val.items()
            ):
                raise ValueError("env must be an object mapping nonempty strings to strings")
        if not isinstance(self.data.get("root", ".."), str):
            raise ValueError("root must be a path string")
        overrides = self.data.get("phase_agents", {})
        if not isinstance(overrides, dict) or set(overrides) - {"assess", "implement", "verify", "discover"}:
            raise ValueError("phase_agents supports only assess, implement, verify, and discover")
        agent_configs = [self.data.get("agent", {}), *overrides.values()]
        if "escalation_agent" in self.data and self.data["escalation_agent"] is not None:
            agent_configs.append(self.data["escalation_agent"])
        for agent in agent_configs:
            _validate_agent_dict(agent)
        if "quarantine_policy" in self.data and self.data["quarantine_policy"] not in {"auto", "always", "never"}:
            raise ValueError("quarantine_policy must be auto, always, or never")
        if "assess_mode" in self.data and self.data["assess_mode"] not in {"smart", "always"}:
            raise ValueError("assess_mode must be smart or always")
        if "discovery_round" in self.data and self.data["discovery_round"] is not None:
            dround = self.data["discovery_round"]
            if not isinstance(dround, dict) or set(dround) - {"problems", "ideas"}:
                raise ValueError("discovery_round supports problems and ideas")
            for k in ("problems", "ideas"):
                if k in dround and (type(dround[k]) is not int or dround[k] < 0):
                    raise ValueError(f"discovery_round.{k} must be a nonnegative integer")
        if "ideation" in self.data:
            ideation = self.data["ideation"]
            if not isinstance(ideation, dict) or set(ideation) - {"enabled", "max_open_ideas", "min_impact"}:
                raise ValueError("ideation supports enabled, max_open_ideas, and min_impact")
            if "enabled" in ideation and type(ideation["enabled"]) is not bool:
                raise ValueError("ideation.enabled must be a boolean")
            if "max_open_ideas" in ideation and (type(ideation["max_open_ideas"]) is not int or ideation["max_open_ideas"] < 0):
                raise ValueError("ideation.max_open_ideas must be a nonnegative integer")
            if "min_impact" in ideation and ideation["min_impact"] not in IMPACT:
                raise ValueError("ideation.min_impact must be low, medium, or high")

        self.root = (self.home / self.data.get("root", "..")).resolve()
        self.runtime = self.home / ".runtime"
        if self.runtime.is_symlink():
            raise ValueError(".runtime cannot be a symlink")
        self.runtime.mkdir(mode=0o700, exist_ok=True)
        self.scope = [relative_path(x) for x in self.data.get("scope", [])]
        self.excluded = set(self.data.get("excluded_names", []))
        self._excluded_plain = set()
        self._excluded_globs = []
        self._excluded_paths = []
        for entry in self.excluded:
            if not isinstance(entry, str) or entry in {"", ".", ".."} or entry.startswith("/"):
                raise ValueError("excluded_names must contain relative names, globs, or relative paths")
            posix = PurePosixPath(entry)
            if ".." in posix.parts:
                raise ValueError("excluded_names cannot traverse parent directories")
            norm = str(posix)
            if any(ch in norm for ch in "*?["):
                self._excluded_globs.append(norm)
            elif "/" in norm:
                self._excluded_paths.append(norm)
            else:
                self._excluded_plain.add(norm)
        for name in self.scope:
            candidate = self.root / name
            if self.home == candidate or candidate in self.home.parents or self.home in candidate.parents:
                raise ValueError("source scope cannot contain the controller directory")
            if self.is_excluded(name):
                raise ValueError(f"scope is excluded: {name}")
            cursor = self.root
            for part in PurePosixPath(name).parts:
                cursor /= part
                if cursor.is_symlink():
                    raise ValueError(f"scope cannot traverse symlinks: {name}")
        for name, default in (
            ("repeat_failure_limit", 3), ("max_attempts", 5), ("recent_completed", 20),
            ("retained_logs", 24), ("log_tail_bytes", 65536), ("idle_seconds", 300),
            ("report_repair_attempts", 2), ("transient_retry_limit", 3),
            ("transient_backoff_seconds", 30), ("clean_slate_after_attempt", 2),
        ):
            value = self.data.get(name, default)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        inactivity = self.data.get("inactivity_timeout_seconds", 0)
        if type(inactivity) not in (int, float) or inactivity < 0:
            raise ValueError("inactivity_timeout_seconds must be a nonnegative number")
        if self.get("retained_logs", 24) < 1 or self.get("log_tail_bytes", 65536) < 1024:
            raise ValueError("keep at least one log and a 1024-byte log tail")
        if not 1 <= self.get("recent_completed", 20) <= 200:
            raise ValueError("recent_completed must be between 1 and 200")
        if self.get("idle_seconds", 300) < 1:
            raise ValueError("idle_seconds must be positive")

    def get(self, key, default=None):
        return self.data.get(key, default)

    def discovery_round_config(self):
        cfg = self.get("discovery_round")
        if not isinstance(cfg, dict) or not cfg:
            return None
        return {
            "problems": cfg.get("problems", 1),
            "ideas": cfg.get("ideas", 1),
        }

    def ideation_config(self):
        cfg = self.get("ideation") or {}
        return {
            "enabled": cfg.get("enabled", True),
            "max_open_ideas": cfg.get("max_open_ideas", 8),
            "min_impact": cfg.get("min_impact", "medium"),
        }

    def effective_env(self, extra=None):
        env = os.environ.copy()
        for key, value in (self.get("env") or {}).items():
            env[key] = value
        prepends = [os.path.expanduser(p) for p in (self.get("path_prepend") or []) if p.strip()]
        if prepends:
            existing = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
            merged = []
            for entry in [*prepends, *existing]:
                if entry and entry not in merged:
                    merged.append(entry)
            env["PATH"] = os.pathsep.join(merged)
        if extra:
            env.update(extra)
        return env

    def policy_data(self):
        """Canonical verification-relevant config projection (excludes operational timeouts/logging)."""
        def strip_timeouts(agent_cfg):
            if not isinstance(agent_cfg, dict):
                return agent_cfg
            return {
                k: v for k, v in agent_cfg.items()
                if k not in {"timeout_seconds", "inactivity_timeout_seconds", "max_turns"}
            }

        def strip_check_timeouts(checks):
            return [
                {k: v for k, v in c.items() if k not in {"timeout_seconds", "inactivity_timeout_seconds"}}
                for c in (checks or [])
            ]

        return {
            "root": self.data.get("root", ".."),
            "scope": self.scope,
            "excluded_names": sorted(self.excluded),
            "commit_on_pass": self.data.get("commit_on_pass", True),
            "checks": strip_check_timeouts(self.data.get("checks", [])),
            "fast_checks": strip_check_timeouts(self.data.get("fast_checks", [])),
            "agent": strip_timeouts(self.data.get("agent", {})),
            "phase_agents": {k: strip_timeouts(v) for k, v in sorted((self.data.get("phase_agents") or {}).items())},
            "escalation_agent": strip_timeouts(self.data.get("escalation_agent")),
            "env": self.data.get("env", {}),
            "path_prepend": self.data.get("path_prepend", []),
        }

    def is_excluded(self, relative_posix):
        parts = PurePosixPath(relative_posix).parts
        if any(p in self._excluded_plain for p in parts):
            return True
        for prefix in self._excluded_paths:
            if relative_posix == prefix or relative_posix.startswith(prefix + "/"):
                return True
        for pattern in self._excluded_globs:
            if "/" in pattern:
                if fnmatch.fnmatchcase(relative_posix, pattern):
                    return True
            elif any(fnmatch.fnmatchcase(p, pattern) for p in parts):
                return True
        return False

    def agent(self, phase, *, escalate=False):
        if escalate and phase == "implement" and self.get("escalation_agent"):
            return self.get("escalation_agent")
        overrides = self.get("phase_agents", {})
        return overrides.get(
            phase,
            overrides.get("verify", self.get("agent", {})) if phase == "assess" else self.get("agent", {}),
        )

    def agent_command(self, phase, *, escalate=False):
        settings = self.agent(phase, escalate=escalate)
        if "driver" not in settings:
            return argv(settings.get("command"), f"{phase} agent.command")
        command = [sys.executable, str(Path(__file__).with_name("agents.py")), settings["driver"]]
        for option in ("profile", "provider", "model", "reasoning"):
            if settings.get(option):
                command += ["--" + option, settings[option]]
        if settings.get("max_turns"):
            command += ["--max-turns", str(settings["max_turns"])]
        return command

    def in_scope(self, area):
        candidates = []
        raw_head = area.split(":", 1)[0].strip()
        if raw_head:
            candidates.append(raw_head)
        token_head = _AREA_SPLIT_RE.split(raw_head, 1)[0].strip()
        if token_head and token_head != raw_head:
            candidates.append(token_head)
        last_error = None
        for candidate in candidates:
            try:
                path = relative_path(candidate)
            except ValueError as error:
                last_error = error
                continue
            if not self.is_excluded(path) and any(
                path == base or path.startswith(base + "/") for base in self.scope
            ):
                return True
        if last_error and not candidates:
            raise last_error
        if not candidates:
            raise ValueError(f"expected a named path inside the workspace: {area!r}")
        relative_path(candidates[-1])
        return False

    def validate_run(self):
        if not self.root.is_dir() or not self.scope:
            raise ValueError("configure root and at least one named source scope first")
        for phase in ("assess", "implement", "verify", "discover"):
            command = self.agent(phase)
            self.agent_command(phase)
            for tkey in ("timeout_seconds", "inactivity_timeout_seconds"):
                timeout = command.get(tkey, 0)
                if type(timeout) not in (int, float) or timeout < 0:
                    raise ValueError(f"invalid {phase} {tkey}")
        if self.get("escalation_agent"):
            self.agent_command("implement", escalate=True)
        _validate_checks(self.get("checks", []), "checks", required=True)
        if "fast_checks" in self.data:
            _validate_checks(self.get("fast_checks", []), "fast_checks", required=False)
        if not (self.home / "goal.md").is_file() or not (self.home / "prompts.md").is_file():
            raise ValueError("goal.md and prompts.md are required")


def discovery_slices(config):
    """Partition configured scope into bounded slices for multi-module repos."""
    if not config.scope:
        return []
    slices = []
    root_files = []
    for entry in config.scope:
        target = config.root / entry
        if not target.exists() or target.is_symlink():
            continue
        if target.is_file():
            root_files.append(entry)
        elif target.is_dir():
            subdirs = sorted(
                child.name for child in target.iterdir()
                if child.is_dir() and not child.is_symlink()
                and not config.is_excluded(f"{entry}/{child.name}")
            )
            # Expand a large container directory (e.g. crates/, apps/, packages/) one level deep.
            if len(subdirs) >= 2:
                file_count = sum(1 for _ in target.rglob("*") if _.is_file())
                if file_count > 12:
                    for sub in subdirs[:10]:
                        slices.append(f"{entry}/{sub}")
                    continue
            slices.append(entry)
    if root_files:
        slices.append(", ".join(root_files[:6]))
    if len(slices) <= 1:
        return [", ".join(config.scope)]
    return slices[:12]


def _in_git_repo(root):
    ceilings = {Path(p).resolve() for p in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if p}
    cursor = Path(root).resolve()
    while True:
        if (cursor / ".git").exists():
            return True
        if cursor in ceilings or cursor.parent == cursor:
            return False
        cursor = cursor.parent


def _git_ignored(config):
    if not config.scope or not _in_git_repo(config.root):
        return frozenset(), ()
    try:
        result = subprocess.run(
            ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
             "--", *(f":(literal){name}" for name in config.scope)],
            cwd=config.root, capture_output=True, timeout=30,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return frozenset(), ()
    if result.returncode != 0 or not result.stdout:
        return frozenset(), ()
    files, dirs = set(), []
    for entry in result.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if not entry:
            continue
        if entry.endswith("/"):
            dirs.append(entry[:-1])
        else:
            files.add(entry)
    return frozenset(files), tuple(dirs)


def _file_digest(path, info, now_ns):
    # Skip cache for files modified within the racy coarse-timer window.
    cacheable = (
        now_ns - info.st_mtime_ns > _RACY_WINDOW_NS
        and now_ns - info.st_ctime_ns > _RACY_WINDOW_NS
    )
    key = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
    if cacheable and key in _HASH_CACHE:
        return _HASH_CACHE[key]
    value = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    hashed = value.hexdigest()
    if cacheable:
        if len(_HASH_CACHE) >= _HASH_CACHE_MAX:
            _HASH_CACHE.clear()
        _HASH_CACHE[key] = hashed
    return hashed


def snapshot(config):
    result = {}
    device = config.root.stat().st_dev
    ignored_files, ignored_dirs = _git_ignored(config)
    ignored_dir_set = frozenset(ignored_dirs)
    now_ns = time.time_ns()

    def visit(path):
        try:
            relative = path.relative_to(config.root).as_posix()
        except ValueError:
            return
        if config.is_excluded(relative):
            return
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if relative in ignored_files or relative in ignored_dir_set or (
            ignored_dirs and any(relative.startswith(prefix + "/") for prefix in ignored_dirs)
        ):
            return
        if stat.S_ISLNK(info.st_mode):
            result[relative] = "link:" + os.readlink(path)
        elif info.st_dev != device:
            raise Blocked(f"refusing to read a filesystem mounted inside scope: {relative}")
        elif stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                children = sorted(entry.name for entry in entries)
            for child in children:
                visit(path / child)
        elif stat.S_ISREG(info.st_mode):
            result[relative] = f"{info.st_mode & 0o777}:{_file_digest(path, info, now_ns)}"
        else:
            raise Blocked(f"unsupported special file in scope: {relative}")
        if len(result) > 100000:
            raise Blocked("scope exceeds 100,000 files; narrow scope or configure build exclusions")

    for name in config.scope:
        visit(config.root / name)
    return result


def changed(before, after):
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def _has_text_stamp(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in TIME_KEYS and isinstance(item, str) and item.strip():
                return True
            if isinstance(item, (dict, list)) and _has_text_stamp(item):
                return True
    elif isinstance(value, list):
        return any(_has_text_stamp(item) for item in value)
    return False


_V4_EXTRA_DDL = """
    CREATE TABLE IF NOT EXISTS project_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
        note_key TEXT NOT NULL UNIQUE, content TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'controller', updated INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS discovery_coverage (
        slice TEXT NOT NULL, mode TEXT NOT NULL, last_head TEXT NOT NULL DEFAULT '',
        last_run INTEGER NOT NULL DEFAULT 0, findings_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending', detail TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(slice, mode)
    );
    CREATE TABLE IF NOT EXISTS phase_metrics (
        id INTEGER PRIMARY KEY AUTOINCREMENT, stamp INTEGER NOT NULL,
        run_token TEXT NOT NULL, item_id INTEGER, phase TEXT NOT NULL,
        outcome TEXT NOT NULL, seconds REAL NOT NULL DEFAULT 0,
        repairs INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
        model TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
    );
"""


class Store:
    def __init__(self, config):
        self.config = config
        path = config.runtime / "state.sqlite3"
        if path.is_symlink():
            raise Blocked("state database cannot be a symlink")
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, 4):
            self.db.close()
            raise Blocked(f"unsupported state database version: {version}")
        if self.db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        tables = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not BASE_TABLES.issubset(tables):
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, issue_key TEXT NOT NULL,
                    title TEXT NOT NULL, priority TEXT NOT NULL, risk TEXT NOT NULL,
                    area TEXT NOT NULL, evidence TEXT NOT NULL, acceptance TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    stalls INTEGER NOT NULL DEFAULT 0, signature TEXT NOT NULL DEFAULT '',
                    last_failure TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                    revision TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, updated INTEGER NOT NULL,
                    UNIQUE(kind, issue_key)
                );
                CREATE TABLE IF NOT EXISTS completions (
                    token TEXT PRIMARY KEY, item_id INTEGER NOT NULL, stamp INTEGER NOT NULL,
                    summary TEXT NOT NULL, revision TEXT NOT NULL, checks TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    token TEXT PRIMARY KEY, pid INTEGER NOT NULL, started INTEGER NOT NULL,
                    finished INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL DEFAULT 'running',
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, stamp INTEGER NOT NULL,
                    kind TEXT NOT NULL, item_id INTEGER, detail TEXT NOT NULL
                );
                """ + _V4_EXTRA_DDL
            )
            tables = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if self._needs_stamp_normalization():
            self._normalize_stamps()
        if self._needs_retime():
            self._retime_columns()
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(items)")}
        if version < 4 or not set(ITEM_EXTRA_COLUMNS).issubset(columns) or not REQUIRED_TABLES.issubset(tables):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in self.db.execute("PRAGMA table_info(items)")}
                for name, declaration in ITEM_EXTRA_COLUMNS.items():
                    if name not in columns:
                        self.db.execute(f"ALTER TABLE items ADD COLUMN {name} {declaration}")
                self.db.execute(
                    """CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, stamp INTEGER NOT NULL,
                    kind TEXT NOT NULL, item_id INTEGER, detail TEXT NOT NULL)"""
                )
                for stmt in _V4_EXTRA_DDL.strip().split(";"):
                    if stmt.strip():
                        self.db.execute(stmt)
                self.db.execute("PRAGMA user_version=4")

    def _needs_stamp_normalization(self):
        for table, columns in TIME_COLUMNS.items():
            for column in columns:
                row = self.db.execute(
                    f"SELECT 1 FROM {table} WHERE typeof({column}) = 'text' AND {column} != '' LIMIT 1"
                ).fetchone()
                if row is not None:
                    return True
        for key in ("current", "last_audit", "last_reconciliation", "halted"):
            value = self.get(key)
            if isinstance(value, (dict, list)) and _has_text_stamp(value):
                return True
        return False

    def _needs_retime(self):
        for table, time_columns in TIME_COLUMNS.items():
            info = self.db.execute(f"PRAGMA table_info({table})").fetchall()
            declared = {row["name"]: (row["type"] or "").upper() for row in info}
            if any(declared.get(name, "").startswith("TEXT") for name in time_columns if name in declared):
                return True
        return False

    def _normalize_stamps(self):
        """Convert any legacy text stamp to an epoch integer so no date format is stored."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for table, columns in TIME_COLUMNS.items():
                for column in columns:
                    rows = self.db.execute(
                        f"SELECT rowid AS rid, {column} AS value FROM {table} "
                        f"WHERE typeof({column}) = 'text' AND {column} != ''"
                    ).fetchall()
                    for row in rows:
                        self.db.execute(
                            f"UPDATE {table} SET {column}=? WHERE rowid=?",
                            (epoch(row["value"]), row["rid"]),
                        )
            for key in ("current", "last_audit", "last_reconciliation", "halted"):
                value = self.get(key)
                if isinstance(value, (dict, list)):
                    normalized = self._epochs(value)
                    if normalized != value:
                        self.put(key, normalized)

    def _retime_columns(self):
        """Rebuild tables whose time columns were declared TEXT by an older release."""
        for table, time_columns in TIME_COLUMNS.items():
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                info = self.db.execute(f"PRAGMA table_info({table})").fetchall()
                declared = {row["name"]: (row["type"] or "").upper() for row in info}
                if not any(declared.get(name, "").startswith("TEXT") for name in time_columns if name in declared):
                    continue
                ddl = self.db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()["sql"]
                rebuilt = f"CREATE TABLE {table}__rebuild " + ddl[ddl.index("("):]
                for name in time_columns:
                    rebuilt, updated = re.subn(rf"\b{name}\s+TEXT\b", f"{name} INTEGER", rebuilt)
                    if not updated:
                        raise ValueError(f"cannot retype {table}.{name}; repair the state schema explicitly")
                columns = [row["name"] for row in info]
                selection = ", ".join(f"CAST({name} AS INTEGER)" if name in time_columns else name for name in columns)
                self.db.execute(rebuilt)
                self.db.execute(
                    f"INSERT INTO {table}__rebuild ({', '.join(columns)}) SELECT {selection} FROM {table}"
                )
                self.db.execute(f"DROP TABLE {table}")
                self.db.execute(f"ALTER TABLE {table}__rebuild RENAME TO {table}")

    def _epochs(self, value):
        if isinstance(value, dict):
            return {
                key: (
                    epoch(item) if key in TIME_KEYS and not isinstance(item, (dict, list)) else self._epochs(item)
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._epochs(item) for item in value]
        return value

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute(
            "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    def save(self, current):
        with self.db:
            self.put("current", current)

    def begin_run(self, receipt):
        with self.db:
            self.db.execute(
                "INSERT INTO runs(token,pid,started) VALUES(?,?,?)",
                (receipt["token"], receipt["pid"], receipt["started"]),
            )

    def finish_run(self, token, outcome, detail):
        with self.db:
            self.db.execute(
                "UPDATE runs SET finished=?,outcome=?,detail=? WHERE token=?",
                (now(), outcome, detail[:4000], token),
            )
            self.db.execute(
                "DELETE FROM runs WHERE rowid NOT IN (SELECT rowid FROM runs ORDER BY rowid DESC LIMIT 20)"
            )

    def run_result(self, token=None):
        row = (
            self.db.execute("SELECT * FROM runs WHERE token=?", (token,)).fetchone()
            if token
            else self.db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        )
        return dict(row) if row else None

    @staticmethod
    def public(row):
        if row is None:
            return None
        result = dict(row)
        result["label"] = ("P" if result["kind"] == "problem" else "I") + f"-{result['id']:05d}"
        return result

    def item(self, identifier):
        prefix, identifier = item_identity(identifier)
        item = self.public(self.db.execute("SELECT * FROM items WHERE id=?", (identifier,)).fetchone())
        return None if item and prefix and not item["label"].startswith(prefix + "-") else item

    def items(self):
        return [
            dict(row, label=("P" if row["kind"] == "problem" else "I") + f"-{row['id']:05d}")
            for row in self.db.execute("SELECT * FROM items ORDER BY id")
        ]

    def open_ideas_count(self):
        return self.db.execute(
            "SELECT count(*) FROM items WHERE kind='idea' AND status NOT IN ('done','dismissed','duplicate')"
        ).fetchone()[0]

    def _deps_satisfied(self, item, status_by_id):
        raw = item.get("depends_on") or "[]"
        try:
            deps = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            return True
        if not deps:
            return True
        return all(status_by_id.get(dep_id) == "done" for dep_id in deps)

    def next_item(self, exclude_ids=()):
        pending = (self.get("workspace") or {}).get("pending_review")
        if pending:
            item = self.item(pending)
            if item and item["status"] in {"ready", "candidate", "proposed"}:
                return item
            if item and item["status"] not in TERMINAL:
                return None
        excluded = set(exclude_ids)
        rows = self.items()
        status_by_id = {x["id"]: x["status"] for x in rows}
        eligible = [
            x for x in rows
            if x["status"] in {"ready", "candidate", "proposed"}
            and x["id"] not in excluded
            and self._deps_satisfied(x, status_by_id)
        ]
        if not eligible:
            return None
        eligible.sort(
            key=lambda x: (
                0 if x["status"] == "ready" else 1,
                x["priority"],
                -(IMPACT.get(x.get("impact", "medium"), 1) - EFFORT.get(x.get("effort", "medium"), 1)),
                0 if x["kind"] == "problem" else 1,
                x["id"],
            )
        )
        return eligible[0]

    def add(self, finding, approved=False, parent_id=None, created_head="", depends_on=None):
        if not self.config.in_scope(finding["area"]):
            raise Blocked(f"finding area is outside configured scope: {finding['area']}")
        key = " ".join(finding["key"].casefold().split())
        old = self.db.execute("SELECT * FROM items WHERE kind=? AND issue_key=?", (finding["kind"], key)).fetchone()
        if not old and not approved:
            other = self.db.execute(
                "SELECT id, status, evidence FROM items WHERE issue_key=? AND status IN ('done','dismissed','duplicate') LIMIT 1",
                (key,),
            ).fetchone()
            if other:
                if other["status"] in {"dismissed", "duplicate"} or not finding.get("reopen", False):
                    return other["id"], False
                if finding["evidence"].strip() == other["evidence"].strip():
                    return other["id"], False
        status = "ready" if approved else "candidate"
        impact = finding.get("impact") if finding.get("impact") in IMPACT else "medium"
        effort = finding.get("effort") if finding.get("effort") in EFFORT else "medium"
        deps_json = json.dumps(list(depends_on or []))
        if old:
            if old["status"] in {"dismissed", "duplicate"} and not approved:
                return old["id"], False
            if old["status"] in TERMINAL and not finding.get("reopen", False):
                return old["id"], False
            if old["status"] in TERMINAL and finding["evidence"].strip() == old["evidence"].strip():
                return old["id"], False
            new = old["status"] in TERMINAL
            promote = approved and old["status"] in {"candidate", "proposed", "deferred"}
            keep_evidence = old["status"] in {"working", "verifying"} and not approved
            evidence = old["evidence"] if keep_evidence else finding["evidence"]
            risk = max(old["risk"], finding["risk"], key=lambda name: RISK[name])
            approved_flag = int(approved) if new else max(old["approved"], int(approved))
            self.db.execute(
                """UPDATE items SET evidence=?, priority=?, risk=?, impact=?, effort=?, updated=?, approved=?,
                status=?, stalls=CASE WHEN ? THEN 0 ELSE stalls END,
                resolution_request=CASE WHEN ? THEN '' ELSE resolution_request END,
                duplicate_of=CASE WHEN ? THEN NULL ELSE duplicate_of END,
                disposition_reason=CASE WHEN ? THEN '' ELSE disposition_reason END,
                blocker_kind=CASE WHEN ? THEN '' ELSE blocker_kind END,
                quarantine_ref=CASE WHEN ? THEN '' ELSE quarantine_ref END,
                created_head=CASE WHEN ? THEN ? ELSE created_head END
                WHERE id=?""",
                (
                    evidence, min(old["priority"], finding["priority"]), risk, impact, effort, now(), approved_flag,
                    status if new or promote else old["status"],
                    new, new, new, new, new, new, new, created_head, old["id"],
                ),
            )
            return old["id"], new
        cursor = self.db.execute(
            """INSERT INTO items
            (kind,issue_key,title,priority,risk,area,evidence,acceptance,status,created,updated,origin,approved,parent_id,
             impact,effort,depends_on,created_head)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                finding["kind"], key, finding["title"], finding["priority"], finding["risk"], finding["area"],
                finding["evidence"], finding["acceptance"], status, now(), now(),
                "operator" if approved else "worker", int(approved), parent_id,
                impact, effort, deps_json, created_head,
            ),
        )
        return cursor.lastrowid, True

    def event(self, kind, item_id, detail):
        self.db.execute(
            "INSERT INTO events(stamp,kind,item_id,detail) VALUES(?,?,?,?)",
            (now(), kind, item_id, detail[:4000]),
        )
        self.db.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 200)")

    def add_note(self, kind, note_key, content, source="controller"):
        text = " ".join(str(content).split())[:600]
        if not text:
            return
        self.db.execute(
            """INSERT INTO project_notes(kind,note_key,content,source,updated) VALUES(?,?,?,?,?)
            ON CONFLICT(note_key) DO UPDATE SET kind=excluded.kind, content=excluded.content,
            source=excluded.source, updated=excluded.updated""",
            (kind, note_key[:160], text, source[:64], now()),
        )
        self.db.execute(
            "DELETE FROM project_notes WHERE id NOT IN (SELECT id FROM project_notes ORDER BY updated DESC, id DESC LIMIT 60)"
        )

    def notes(self, limit=18):
        return [
            dict(row) for row in self.db.execute(
                "SELECT kind, note_key, content, source, updated FROM project_notes ORDER BY updated DESC, id DESC LIMIT ?",
                (limit,),
            )
        ]

    def record_discovery(self, slice_name, mode, head, findings_count, status, detail=""):
        self.db.execute(
            """INSERT INTO discovery_coverage(slice,mode,last_head,last_run,findings_count,status,detail)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(slice,mode) DO UPDATE SET last_head=excluded.last_head, last_run=excluded.last_run,
            findings_count=excluded.findings_count, status=excluded.status, detail=excluded.detail""",
            (slice_name[:240], mode, head, now(), int(findings_count), status, detail[:1000]),
        )

    def discovery_status(self):
        return [
            dict(row) for row in self.db.execute(
                "SELECT * FROM discovery_coverage ORDER BY last_run DESC, slice, mode"
            )
        ]

    def record_metric(self, run_token, item_id, phase, outcome, seconds, repairs=0, tool_calls=0, model="", detail=""):
        self.db.execute(
            """INSERT INTO phase_metrics(stamp,run_token,item_id,phase,outcome,seconds,repairs,tool_calls,model,detail)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (now(), run_token or "", item_id, phase, outcome, round(float(seconds), 2),
             int(repairs), int(tool_calls), str(model or "")[:120], str(detail or "")[:400]),
        )
        self.db.execute(
            "DELETE FROM phase_metrics WHERE id NOT IN (SELECT id FROM phase_metrics ORDER BY id DESC LIMIT 500)"
        )

    def metrics_summary(self):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM phase_metrics ORDER BY id DESC")]
        by_phase = {}
        for r in rows:
            bucket = by_phase.setdefault(r["phase"], {"count": 0, "ok": 0, "repairs": 0, "tool_calls": 0, "seconds": 0.0})
            bucket["count"] += 1
            if r["outcome"] in {"ok", "pass", "ready", "complete", "implement", "resolved", "decompose", "dismiss", "duplicate"}:
                bucket["ok"] += 1
            bucket["repairs"] += r["repairs"]
            bucket["tool_calls"] += r["tool_calls"]
            bucket["seconds"] = round(bucket["seconds"] + r["seconds"], 2)
        for bucket in by_phase.values():
            bucket["avg_seconds"] = round(bucket["seconds"] / bucket["count"], 2) if bucket["count"] else 0.0
        hotspots = {}
        for item in self.items():
            if item["status"] == "done" or item["attempts"] > 0:
                area = item["area"].split(":", 1)[0].split(" ", 1)[0]
                hotspots[area] = hotspots.get(area, 0) + 1
        top_hotspots = sorted(hotspots.items(), key=lambda pair: (-pair[1], pair[0]))[:10]
        counts = {}
        for item in self.items():
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        return {
            "queue_counts": counts,
            "phases": by_phase,
            "hotspots": [{"area": k, "items": v} for k, v in top_hotspots],
            "discovery_coverage": self.discovery_status(),
            "notes_count": self.db.execute("SELECT count(*) FROM project_notes").fetchone()[0],
        }

    def disposition(self, identifier, status, reason, duplicate_of=None):
        item = self.item(identifier)
        if not item or status not in {"dismissed", "duplicate", "deferred", "proposed"} or not reason.strip():
            raise ValueError("disposition requires an existing item, supported status and evidence/reason")
        if status == "duplicate":
            target = self.item(duplicate_of) if duplicate_of else None
            if not target or target["id"] == item["id"] or target["status"] in TERMINAL:
                raise ValueError("duplicate must reference a different canonical item")
            duplicate_of = target["id"]
        self.db.execute(
            "UPDATE items SET status=?,disposition_reason=?,duplicate_of=?,updated=? WHERE id=?",
            (status, reason, duplicate_of, now(), item["id"]),
        )
        self.event("approval" if status == "proposed" else status, item["id"], reason)

    def status(self, identifier, status, note="", blocker_kind=None, quarantine_ref=None):
        if status not in STATUSES:
            raise ValueError(status)
        if blocker_kind is not None or quarantine_ref is not None:
            self.db.execute(
                "UPDATE items SET status=?, last_failure=?, blocker_kind=?, quarantine_ref=?, updated=? WHERE id=?",
                (status, note, blocker_kind or "", quarantine_ref or "", now(), identifier),
            )
        else:
            self.db.execute(
                "UPDATE items SET status=?, last_failure=?, updated=? WHERE id=?",
                (status, note, now(), identifier),
            )

    def render(self):
        fd = os.open(self.config.runtime / "views.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self._render()

    def ledger_entries(self, slice_prefix="", limit=250):
        prefixes = [p.strip().rstrip("/") for p in str(slice_prefix or "").split(",") if p.strip()]
        recorded = [
            x for x in self.items()
            if x["status"] in {"done", "dismissed", "duplicate", "deferred", "blocked"}
        ]
        def _matches_slice(item):
            if not prefixes:
                return False
            area = item["area"].split(":", 1)[0].strip()
            return any(area == p or area.startswith(p + "/") for p in prefixes)
        recorded.sort(key=lambda x: (_matches_slice(x), x["updated"], x["id"]), reverse=True)
        entries = []
        for x in recorded[:limit]:
            entries.append({
                "label": x["label"],
                "kind": x["kind"],
                "status": x["status"],
                "key": x["issue_key"],
                "area": line(x["area"], 140),
                "title": line(x["title"], 180),
                "revision": (x["revision"] or "")[:12],
                "reason": line(x["disposition_reason"] or x["last_failure"] or x["summary"], 180),
            })
        return entries, len(recorded)

    def _render(self):
        rows = self.items()
        limit = self.config.get("recent_completed", 20)
        for kind, filename, title in (("problem", "problems.md", "Problems"), ("idea", "ideas.md", "Ideas")):
            active = [x for x in rows if x["kind"] == kind and x["status"] not in TERMINAL]
            complete = sorted(
                (x for x in rows if x["kind"] == kind and x["status"] == "done"),
                key=lambda x: (x["updated"], x["id"]), reverse=True,
            )[:limit]
            text = [f"# {title}", "", "Generated view; use the CLI to add/approve/reopen work. Do not edit.", ""]
            if self.get("workspace"):
                text += ["Completions refer to the isolated checkout. Use workspace status/integrate for the operator checkout.", ""]
            for item in active:
                meta = f"{item['priority']} · {item['status']}"
                if item.get("impact") and item.get("effort"):
                    meta += f" · {item['impact']}/{item['effort']}"
                text += [
                    f"- [ ] **{item['label']}** · {meta} · {line(item['title'])}",
                    f"  - Area: `{line(item['area'])}`. Evidence: {line(item['evidence'])}",
                    f"  - Done when: {line(item['acceptance'], 360)}",
                ]
                if item["last_failure"]:
                    text += [f"  - Last obstacle: {line(item['last_failure'])}"]
            if not active:
                text += ["No active items."]
            text += ["", f"Recent completions (up to {limit}):", ""]
            if complete:
                text += [
                    f"- [x] **{x['label']}** · {line(x['title'])} · "
                    + ((x["revision"][:12] or "verified; no commit") if x["resolution"] else "legacy done; evidence not recorded")
                    for x in complete
                ]
            else:
                text += ["None yet."]
            dispositions = sorted(
                (x for x in rows if x["kind"] == kind and x["status"] in {"dismissed", "duplicate"}),
                key=lambda x: (x["updated"], x["id"]), reverse=True,
            )[:limit]
            if dispositions:
                text += ["", "Recent dispositions (not completed fixes):", ""]
                text += [f"- {x['label']} · {x['status']} · {line(x['disposition_reason'])}" for x in dispositions]
            atomic_write(self.config.home / filename, "\n".join(text) + "\n")
        events = self.db.execute("SELECT * FROM completions ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
        text = ["# Changelog", "", f"Latest {limit} verified completions. Attempts and idle passes do not add entries.", ""]
        for event in events:
            item = self.item(event["item_id"])
            label = item["label"] if item else f"#{event['item_id']}"
            text.append(
                f"- {agents.local_stamp(event['stamp'], seconds=False)} {label} · {line(event['summary'], 180)} · "
                f"checks: {line(event['checks'], 100)} · {event['revision'][:12] or 'no commit'}"
            )
        if not events:
            text.append("No verified completions yet.")
        atomic_write(self.config.home / "changelog.md", "\n".join(text) + "\n")
        ledger_lines = [
            "# Ledger",
            "",
            "Generated complete record of completed, dismissed, duplicate, blocked, and deferred items. Do not edit.",
            "",
        ]
        sections = (
            ("Completed (done)", [x for x in rows if x["status"] == "done"]),
            ("Dismissed and duplicate", [x for x in rows if x["status"] in {"dismissed", "duplicate"}]),
            ("Blocked and deferred", [x for x in rows if x["status"] in {"blocked", "deferred"}]),
        )
        any_recorded = False
        for heading, group in sections:
            if not group:
                continue
            any_recorded = True
            group.sort(key=lambda x: (x["updated"], x["id"]), reverse=True)
            ledger_lines += [f"## {heading} ({len(group)})", ""]
            for x in group:
                stamp = agents.local_stamp(x["updated"], seconds=False)
                tail = (x["revision"][:12] or "verified; no commit") if x["status"] == "done" else line(
                    x["disposition_reason"] or x["last_failure"] or x["status"], 160
                )
                ledger_lines.append(
                    f"- **{x['label']}** ({x['kind']}, {x['status']}) · `{x['issue_key']}` · `{line(x['area'], 100)}` · "
                    f"{line(x['title'], 160)} · {tail}" + (f" · {stamp}" if stamp else "")
                )
            ledger_lines.append("")
        if not any_recorded:
            ledger_lines.append("No recorded items yet.")
        atomic_write(self.config.home / "ledger.md", "\n".join(ledger_lines) + "\n")


@contextlib.contextmanager
def controller_lock(config):
    shared = Path(tempfile.gettempdir()) / f"steadyloop-locks-{os.getuid()}"
    shared.mkdir(mode=0o700, exist_ok=True)
    if shared.is_symlink() or shared.stat().st_uid != os.getuid():
        raise Blocked("shared lock directory has unexpected ownership or is a symlink")
    paths = (config.runtime / "controller.lock", shared / (digest(str(config.root)) + ".lock"))
    with contextlib.ExitStack() as stack:
        descriptors = []
        for path in paths:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            handle = stack.enter_context(os.fdopen(fd, "w"))
            for attempt in range(5):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as error:
                    if attempt == 4:
                        raise Blocked("another controller or its worker still owns this workspace") from error
                    time.sleep(0.01)
            descriptors.append(handle.fileno())
        yield tuple(descriptors)
