#!/usr/bin/env python3
"""SteadyLoop Web Cockpit server: read-only telemetry + graceful CLI controls over LAN."""

import argparse
import calendar
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import parse_qs, unquote, urlparse


WEB_DIR = Path(__file__).resolve().parent
MASTER_DIR = WEB_DIR.parent
if str(WEB_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DIR))
if str(MASTER_DIR) not in sys.path:
    sys.path.insert(0, str(MASTER_DIR))

import deploy as deploy_engine  # noqa: E402
import install as distribution  # noqa: E402
import lifecycle  # noqa: E402
import sqlite_backup as sqlite_backup_mod  # noqa: E402

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8780
SCAN_SKIP_DIRS = {
    ".git", ".hermes", ".cache", ".local", ".npm", ".cargo", ".rustup",
    ".steadyloop-worktrees", "node_modules", "target", "dist", "dist-types",
    "__pycache__", ".venv", "venv", "downloads", "media", "backups",
}
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
ITEM_LABEL_RE = re.compile(r"^[PI]-\d{1,6}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
INSTALL_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")
LOG_FILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}\.log$")
INSTALL_MARKER = ".steadyloop-install.json"
SCOPE_DIR_CANDIDATES = (
    "src", "apps", "packages", "crates", "routes", "web", "public",
    "test", "tests", "scripts", "lib", "cmd", "internal", "config", "docs", "sidecar",
)
PROJECT_MARKER_FILES = (
    "package.json", "pyproject.toml", "Cargo.toml", "go.mod", "server.js", "setup.py", "pytest.ini",
)

_RESTART_LOCK = threading.Lock()
_RESTART_JOBS = {}
_SERVICES_CACHE = {"path": None, "mtime": 0.0, "data": []}
_CACHE_LOCK = threading.Lock()
_DISCOVER_CACHE = {}
_GIT_STATE_CACHE = {}
_SUMMARY_AHEAD_CACHE = {}
_COMMITS_CACHE = {}
_SERVICE_PROBE_CACHE = {}
_BUILD_MTIME_CACHE = {}
_CLI_COMMAND_CACHE = {}
_DISCOVER_TTL_S = 5.0
_GIT_STATE_TTL_S = 3.0
_SUMMARY_AHEAD_TTL_S = 3.0
_COMMITS_TTL_S = 3.0
_SERVICE_PROBE_TTL_S = 8.0
_BUILD_MTIME_TTL_S = 10.0
_STATIC_ASSETS = {
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


def invalidate_caches():
    with _CACHE_LOCK:
        _DISCOVER_CACHE.clear()
        _GIT_STATE_CACHE.clear()
        _SUMMARY_AHEAD_CACHE.clear()
        _COMMITS_CACHE.clear()
        _SERVICE_PROBE_CACHE.clear()
        _BUILD_MTIME_CACHE.clear()
        _CLI_COMMAND_CACHE.clear()


def _cache_get(store, key, ttl_s):
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = store.get(key)
        if entry is not None and (now - entry[0]) < ttl_s:
            return True, entry[1]
    return False, None


def _cache_put(store, key, value, max_entries=128):
    now = time.monotonic()
    with _CACHE_LOCK:
        if len(store) >= max_entries:
            store.clear()
        store[key] = (now, value)


def _safe_mtime_ns(path):
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _resolve_git_dir(repo_root):
    dot_git = Path(repo_root) / ".git"
    try:
        if dot_git.is_dir():
            return dot_git, dot_git
        if dot_git.is_file():
            text = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if text.startswith("gitdir:"):
                raw = text.split(":", 1)[1].strip()
                gdir = Path(raw)
                if not gdir.is_absolute():
                    gdir = (dot_git.parent / gdir).resolve()
                common_file = gdir / "commondir"
                common_dir = gdir
                if common_file.is_file():
                    crel = common_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if crel:
                        cpath = Path(crel)
                        common_dir = cpath if cpath.is_absolute() else (gdir / cpath).resolve()
                return gdir, common_dir
    except OSError:
        return None, None
    return None, None


def _git_dir_fingerprint(repo_root):
    gdir, common_dir = _resolve_git_dir(repo_root)
    if gdir is None:
        return None
    head_path = gdir / "HEAD"
    head_txt = ""
    try:
        head_txt = head_path.read_text(encoding="utf-8", errors="ignore").strip()[:128]
    except OSError:
        pass
    ref_fp = None
    if head_txt.startswith("ref:"):
        ref_rel = head_txt.split(":", 1)[1].strip()
        ref_fp = _safe_mtime_ns(common_dir / ref_rel) or _safe_mtime_ns(gdir / ref_rel)
    return (
        head_txt,
        _safe_mtime_ns(head_path),
        ref_fp,
        _safe_mtime_ns(common_dir / "packed-refs"),
        _safe_mtime_ns(gdir / "index"),
        _safe_mtime_ns(repo_root),
    )


def now_ms():
    return int(time.time() * 1000)


def to_epoch_ms(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return int(value * 1000) if value < 10_000_000_000 else int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return to_epoch_ms(int(text))
    return None


def compute_build_stamp():
    h = hashlib.sha256()
    for name in ("index.html", "app.css", "app.js", "icon.svg", "server.py", "deploy.py"):
        path = WEB_DIR / name
        if path.is_file():
            h.update(path.read_bytes())
    return h.hexdigest()[:8]


def master_version():
    vpath = MASTER_DIR / "VERSION"
    if vpath.is_file():
        return vpath.read_text(encoding="ascii").strip()
    return "unknown"


def subproc_env():
    env = dict(os.environ)
    home = Path.home()
    extra = [
        str(home / ".local" / "bin"),
        str(home / ".cargo" / "bin"),
        str(Path(sys.executable).parent),
    ]
    current = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    parts = [p for p in extra if Path(p).is_dir()] + [current]
    env["PATH"] = ":".join(dict.fromkeys(parts))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_git(cwd, *args, timeout=15):
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=subproc_env(),
        )
        return res.returncode, res.stdout, res.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _pid_is_controller(pid, loop_dir):
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    try:
        raw = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
    except OSError:
        return False
    loop_str = str(Path(loop_dir).resolve())
    return (
        f"{loop_str}/run.py" in raw
        or f"{loop_str}/runner.py" in raw
        or ("run.py" in raw and loop_str in raw)
        or ("runner.py" in raw and loop_str in raw)
    )


def read_active_controller(loop_dir):
    active_path = loop_dir / ".runtime" / "active.json"
    if not active_path.is_file():
        return None
    try:
        data = json.loads(active_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = data.get("pid")
    if not _pid_is_controller(pid, loop_dir):
        return None
    try:
        pause_state, pause_request = lifecycle.pause_status(loop_dir / ".runtime", data)
        pause_error = None
    except ValueError as error:
        pause_state, pause_request, pause_error = "error", None, str(error)
    return {
        "pid": pid,
        "token": data.get("token", ""),
        "started_ms": to_epoch_ms(data.get("started")),
        "pause_state": pause_state,
        "pause_owner": pause_request["owner"] if pause_request else "",
        "pause_error": pause_error,
    }


def read_install_version(loop_dir):
    vfile = loop_dir / "VERSION"
    ver = vfile.read_text(encoding="ascii").strip() if vfile.is_file() else "unversioned"
    marker = loop_dir / ".steadyloop-install.json"
    install_state = "unmanaged"
    if marker.is_file():
        try:
            rec = json.loads(marker.read_text(encoding="utf-8"))
            install_state = rec.get("state", "ready")
            if rec.get("version"):
                ver = rec["version"]
        except (OSError, ValueError):
            install_state = "invalid"
    return ver, install_state


def default_scan_roots():
    env_roots = os.environ.get("STEADYLOOP_SCAN_ROOTS", "").strip()
    if env_roots:
        return [Path(p).expanduser().resolve() for p in env_roots.split(":") if p.strip()]
    home = Path.home()
    roots = []
    for candidate in (home / "code", home):
        if _safe_is_dir(candidate):
            roots.append(candidate.resolve())
    return roots


def _safe_is_file(path):
    try:
        return Path(path).is_file()
    except OSError:
        return False


def _safe_is_dir(path):
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def discover_projects(scan_roots=None, force_refresh=False):
    roots = scan_roots if scan_roots is not None else default_scan_roots()
    cache_key = (
        tuple(str(r) for r in roots),
        tuple(_safe_mtime_ns(r) for r in roots),
    )
    if not force_refresh:
        hit, cached = _cache_get(_DISCOVER_CACHE, cache_key, _DISCOVER_TTL_S)
        if hit:
            return dict(cached)
    found = {}
    seen_loop_dirs = set()

    def _register(loop_dir):
        try:
            loop_dir = loop_dir.resolve()
        except OSError:
            return
        if loop_dir in seen_loop_dirs or loop_dir == MASTER_DIR:
            return
        if not _safe_is_file(loop_dir / "run.py") or not _safe_is_file(loop_dir / "config.json"):
            return
        seen_loop_dirs.add(loop_dir)
        project_dir = loop_dir.parent
        raw_slug = re.sub(r"[^a-z0-9._-]+", "-", project_dir.name.lower()).strip("-") or "project"
        slug = raw_slug
        n = 2
        while slug in found:
            slug = f"{raw_slug}-{n}"
            n += 1
        found[slug] = {
            "id": slug,
            "name": project_dir.name,
            "project_root": project_dir,
            "loop_dir": loop_dir,
        }

    for base in roots:
        if not _safe_is_dir(base):
            continue
        # Check direct children and depth-2 children (e.g. ~/code/my-app/loop/run.py).
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in entries:
            if not _safe_is_dir(child) or child.is_symlink() or child.name in SCAN_SKIP_DIRS:
                continue
            try:
                if child.resolve() == MASTER_DIR:
                    continue
            except OSError:
                continue
            direct_loop = child / "loop"
            if _safe_is_dir(direct_loop) and not direct_loop.is_symlink():
                _register(direct_loop)
            if child.name == "loop" and base != MASTER_DIR:
                _register(child)
            # A copy installed with --directory NAME is still a project installation.
            try:
                subdirs = sorted(p for p in child.iterdir() if p.is_dir() and not p.is_symlink())
            except OSError:
                subdirs = []
            for sub in subdirs:
                if sub.name == "loop" or sub.name.startswith(".") or sub.name in SCAN_SKIP_DIRS:
                    continue
                if _safe_is_file(sub / INSTALL_MARKER):
                    _register(sub)
    _cache_put(_DISCOVER_CACHE, cache_key, dict(found), max_entries=16)
    return found


def _project_install_dirs(project_dir):
    """Return every SteadyLoop installation directory inside a project checkout."""
    found = []
    project_dir = Path(project_dir)
    try:
        children = sorted(p for p in project_dir.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return found
    for child in children:
        if child.name.startswith(".") or child.name in SCAN_SKIP_DIRS:
            continue
        if not _safe_is_file(child / "run.py") or not _safe_is_file(child / "config.json"):
            continue
        if child.name == "loop" or _safe_is_file(child / INSTALL_MARKER):
            found.append(child)
    return found


def open_ro_db(loop_dir):
    db_path = loop_dir / ".runtime" / "state.sqlite3"
    if not db_path.is_file():
        return None
    uri = db_path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def read_meta(conn):
    if conn is None:
        return {}
    meta = {}
    try:
        for row in conn.execute("SELECT key, value FROM meta"):
            try:
                meta[row["key"]] = json.loads(row["value"])
            except (ValueError, TypeError):
                meta[row["key"]] = row["value"]
    except sqlite3.Error:
        pass
    return meta


def format_item_label(kind, item_id):
    return ("I-" if kind == "idea" else "P-") + f"{int(item_id):05d}"


def _services_json_path():
    override = os.environ.get("STEADYLOOP_SERVICES_JSON", "").strip()
    if override:
        return Path(override).expanduser()
    default = Path.home() / "dashboard" / "services.json"
    return default if default.is_file() else None


def _read_dashboard_services():
    path = _services_json_path()
    if path is None or not path.is_file():
        return []
    try:
        resolved = str(path.resolve())
        mtime = path.stat().st_mtime
        if resolved != _SERVICES_CACHE["path"] or mtime != _SERVICES_CACHE["mtime"]:
            data = json.loads(path.read_text(encoding="utf-8"))
            _SERVICES_CACHE["data"] = data.get("services") or []
            _SERVICES_CACHE["path"] = resolved
            _SERVICES_CACHE["mtime"] = mtime
        return _SERVICES_CACHE["data"]
    except (OSError, ValueError):
        return []


def _match_service_for_project(project_id, project_name):
    services = _read_dashboard_services()
    candidates = {project_id.lower(), project_name.lower()}
    if "-" in project_id:
        candidates.add(project_id.split("-")[0].lower())
    for svc in services:
        sid = str(svc.get("id", "")).lower()
        title = str(svc.get("title", "")).lower()
        if sid in candidates or title in candidates:
            matched = dict(svc)
            matched["actions_supported"] = True
            return matched
    return None


def _probe_systemd_unit(unit_type, unit_name, force_refresh=False):
    cache_key = (unit_type, unit_name)
    if not force_refresh:
        hit, cached = _cache_get(_SERVICE_PROBE_CACHE, cache_key, _SERVICE_PROBE_TTL_S)
        if hit:
            return dict(cached) if cached is not None else None
    cmd = ["systemctl"]
    if unit_type == "systemd-user":
        cmd.append("--user")
    cmd += [
        "show", unit_name,
        "--property=ActiveState,SubState,ActiveEnterTimestamp",
        "--timestamp=unix",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=4, env=subproc_env())
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        _cache_put(_SERVICE_PROBE_CACHE, cache_key, None)
        return None
    parsed = {}
    for line_text in res.stdout.splitlines():
        if "=" in line_text:
            k, v = line_text.split("=", 1)
            parsed[k.strip()] = v.strip()
    enter_raw = parsed.get("ActiveEnterTimestamp", "")
    started_ms = None
    if enter_raw.startswith("@"):
        try:
            started_ms = int(float(enter_raw[1:]) * 1000)
        except ValueError:
            started_ms = None
    result = {
        "unit": unit_name,
        "scope": unit_type,
        "active_state": parsed.get("ActiveState", "unknown"),
        "sub_state": parsed.get("SubState", ""),
        "started_ms": started_ms,
    }
    _cache_put(_SERVICE_PROBE_CACHE, cache_key, dict(result))
    return result


def _parse_docker_time(raw):
    """Convert a Docker RFC3339 timestamp into epoch milliseconds for internal use."""
    if not raw or raw.startswith("0001-01-01"):
        return None
    try:
        text = raw.strip().replace("Z", "+00:00")
        if "." in text:
            head, rest = text.split(".", 1)
            digits = ""
            tail = ""
            for idx, ch in enumerate(rest):
                if ch.isdigit():
                    digits += ch
                else:
                    tail = rest[idx:]
                    break
            text = f"{head}.{digits[:6].ljust(6, '0')}{tail}"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, OverflowError):
        return None


def _probe_docker_container(container, force_refresh=False):
    cache_key = ("docker", container)
    if not force_refresh:
        hit, cached = _cache_get(_SERVICE_PROBE_CACHE, cache_key, _SERVICE_PROBE_TTL_S)
        if hit:
            return dict(cached) if cached is not None else None
    try:
        res = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Status}}|{{.State.Running}}|{{.State.StartedAt}}", container],
            capture_output=True, text=True, timeout=4, env=subproc_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        _cache_put(_SERVICE_PROBE_CACHE, cache_key, None)
        return None
    parts = res.stdout.strip().split("|")
    if len(parts) < 3:
        return None
    status, running, started_raw = parts[0].strip(), parts[1].strip(), parts[2].strip()
    result = {
        "unit": container,
        "container": container,
        "scope": "docker",
        "active_state": "active" if running.lower() == "true" else status,
        "sub_state": status,
        "started_ms": _parse_docker_time(started_raw),
    }
    _cache_put(_SERVICE_PROBE_CACHE, cache_key, dict(result))
    return result


def _newest_mtime_under(path, max_entries=4000):
    p = Path(path)
    newest = None
    try:
        if p.is_file():
            return int(p.stat().st_mtime * 1000)
        if not p.is_dir():
            return None
        seen = 0
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if d not in {"node_modules", ".git", "__pycache__"}]
            for name in files:
                seen += 1
                if seen > max_entries:
                    return newest
                try:
                    mt = int((Path(root) / name).stat().st_mtime * 1000)
                except OSError:
                    continue
                newest = mt if newest is None else max(newest, mt)
    except OSError:
        return newest
    return newest


def _newest_build_artifact_ms(origin_root, project_name=None, deploy_cfg=None, force_refresh=False):
    root = Path(origin_root)
    extra_paths = tuple((deploy_cfg or {}).get("build_artifact_paths") or ())
    cache_key = (str(root), project_name or "", extra_paths)
    if not force_refresh:
        hit, cached = _cache_get(_BUILD_MTIME_CACHE, cache_key, _BUILD_MTIME_TTL_S)
        if hit:
            return cached
    probe_paths = [
        root / "dist" / "server" / "index.js",
        root / "dist" / "web" / "index.html",
        root / "dist" / "index.js",
        root / "dist" / "index.html",
        root / ".next" / "BUILD_ID",
        root / "target" / "release",
    ]
    # Monorepo dist output directories.
    for pattern in ("apps/*/dist", "packages/*/dist", "web/app/dist"):
        probe_paths.extend(sorted(root.glob(pattern)))
    # Installed CLI binary for this project (e.g. ~/.local/bin/my-cli).
    if project_name:
        probe_paths.append(Path.home() / ".local" / "bin" / project_name)
    # Explicit artifact paths from deploy.json.
    for extra in extra_paths:
        candidate = Path(extra).expanduser()
        probe_paths.append(candidate if candidate.is_absolute() else root / candidate)

    newest = None
    for p in probe_paths:
        try:
            if p.is_dir():
                mt = _newest_mtime_under(p)
            elif p.is_file():
                try:
                    mt = int(p.stat().st_mtime * 1000)
                except OSError:
                    mt = None
            else:
                mt = None
        except OSError:
            mt = None
        if mt is not None:
            newest = mt if newest is None else max(newest, mt)
    _cache_put(_BUILD_MTIME_CACHE, cache_key, newest)
    return newest


def inspect_git_and_build(project_id, project_name, config_data, meta, loop_dir, force_refresh=False):
    ws = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else None
    raw_root = config_data.get("root", "..")
    active_root = (loop_dir / raw_root).resolve()
    if ws and ws.get("path"):
        origin_root = Path(ws["origin"]).resolve()
        workspace_mode = "isolated"
        target_branch = ws.get("target_branch") or "main"
        base_sha = ws.get("base") or ""
        pending_review_id = ws.get("pending_review")
    else:
        origin_root = active_root
        workspace_mode = "shared"
        target_branch = ""
        base_sha = ""
        pending_review_id = None

    ws_verified = meta.get("workspace_verified") if isinstance(meta.get("workspace_verified"), dict) else None
    git_cache_key = (
        project_id,
        workspace_mode,
        str(active_root),
        str(origin_root),
        target_branch,
        base_sha,
        pending_review_id,
        ws_verified.get("revision") if ws_verified else None,
        ws_verified.get("base") if ws_verified else None,
        _git_dir_fingerprint(active_root),
        _git_dir_fingerprint(origin_root) if origin_root != active_root else None,
        _safe_mtime_ns(loop_dir / "deploy.json"),
        _safe_mtime_ns(loop_dir / ".runtime" / "deploys.jsonl"),
        str(_services_json_path() or ""),
    )
    if not force_refresh:
        hit, cached = _cache_get(_GIT_STATE_CACHE, git_cache_key, _GIT_STATE_TTL_S)
        if hit:
            return copy.deepcopy(cached)

    rc_b, out_b, _ = run_git(active_root, "symbolic-ref", "--short", "HEAD")
    branch = out_b.strip() if rc_b == 0 else ""
    rc_h, out_h, _ = run_git(active_root, "rev-parse", "HEAD")
    head = out_h.strip() if rc_h == 0 else ""

    origin_head = head
    origin_branch = branch
    ahead_of_origin = 0
    behind_origin = 0
    if workspace_mode == "isolated" and origin_root.is_dir():
        rc_ob, out_ob, _ = run_git(origin_root, "symbolic-ref", "--short", "HEAD")
        origin_branch = out_ob.strip() if rc_ob == 0 else ""
        rc_oh, out_oh, _ = run_git(origin_root, "rev-parse", f"refs/heads/{target_branch}")
        if rc_oh != 0:
            rc_oh, out_oh, _ = run_git(origin_root, "rev-parse", "HEAD")
        origin_head = out_oh.strip() if rc_oh == 0 else ""
        if head and origin_head:
            rc_cnt, out_cnt, _ = run_git(active_root, "rev-list", "--left-right", "--count", f"{origin_head}...{head}")
            if rc_cnt == 0 and "\t" in out_cnt.strip():
                b_str, a_str = out_cnt.strip().split("\t", 1)
                behind_origin = int(b_str)
                ahead_of_origin = int(a_str)

    def _porcelain(path_root):
        if not path_root.is_dir():
            return []
        rc_s, out_s, _ = run_git(path_root, "status", "--porcelain=v1", "--untracked-files=normal")
        if rc_s != 0:
            return []
        files = []
        for raw_line in out_s.splitlines():
            if len(raw_line) >= 4:
                files.append({"xy": raw_line[:2], "path": raw_line[3:]})
        return files

    dirty_files = _porcelain(active_root)
    origin_dirty = _porcelain(origin_root)
    ws_verified = meta.get("workspace_verified") if isinstance(meta.get("workspace_verified"), dict) else None
    ff_target = (ws_verified.get("revision") if ws_verified else None) or head
    origin_blocking, origin_benign = (
        deploy_engine._classify_origin_dirt(origin_root, origin_head, ff_target)
        if origin_root.is_dir()
        else ([], [])
    )

    # Commits only on active branch (not yet on origin_head)
    ahead_shas = set()
    if workspace_mode == "isolated" and head and origin_head and ahead_of_origin > 0:
        rc_ah, out_ah, _ = run_git(active_root, "rev-list", f"{origin_head}..{head}")
        if rc_ah == 0:
            ahead_shas = {s.strip() for s in out_ah.splitlines() if s.strip()}

    commits_total = 0
    recent_commits = []
    if head:
        rc_tot, out_tot, _ = run_git(active_root, "rev-list", "--count", "HEAD")
        if rc_tot == 0 and out_tot.strip().isdigit():
            commits_total = int(out_tot.strip())
        rc_log, out_log, _ = run_git(
            active_root, "log", "-n", "15", "--format=%H%x1f%h%x1f%ct%x1f%an%x1f%s",
        )
        if rc_log == 0:
            for row in out_log.splitlines():
                parts = row.split("\x1f")
                if len(parts) == 5:
                    sha, short_sha, ct, author, subject = parts
                    recent_commits.append({
                        "sha": sha,
                        "short_sha": short_sha,
                        "timestamp_ms": int(ct) * 1000 if ct.isdigit() else None,
                        "author": author,
                        "subject": subject,
                        "unintegrated": sha in ahead_shas,
                    })

    # Verified-ready check for isolated worktree integration (benign untracked origin files do not block).
    verified_ready = bool(
        workspace_mode == "isolated"
        and ws_verified
        and ws_verified.get("revision") == head
        and ws_verified.get("base") == base_sha
        and origin_head == base_sha
        and origin_branch == target_branch
        and not pending_review_id
        and ahead_of_origin > 0
        and not dirty_files
        and not origin_blocking
    )

    # Build/deploy drift against origin checkout.
    deploy_cfg, _ = deploy_engine.load_deploy_config(loop_dir)
    build_mtime_ms = _newest_build_artifact_ms(origin_root, project_name, deploy_cfg, force_refresh=force_refresh)
    svc_match = _match_service_for_project(project_id, project_name)
    svc_info = None
    if svc_match:
        st = svc_match.get("status") or {}
        if st.get("type") in {"systemd-user", "systemd-system"} and st.get("unit"):
            svc_info = _probe_systemd_unit(st["type"], st["unit"], force_refresh=force_refresh)
        elif st.get("type") == "docker" and st.get("container"):
            svc_info = _probe_docker_container(st["container"], force_refresh=force_refresh)
        if svc_info:
            svc_info["url"] = svc_match.get("url")
            svc_info["title"] = svc_match.get("title")
            svc_info["service_id"] = svc_match.get("id")
            svc_info["actions_supported"] = True

    latest_ok_sha = None
    for rec in deploy_engine.read_deploy_history(loop_dir, limit=20):
        sha = str(rec.get("target_sha") or "")
        if rec.get("status") == "succeeded" and HEX_SHA_RE.match(sha):
            latest_ok_sha = sha
            break

    def _commits_newer_than(repo_root, ref, cutoff_ms):
        if not ref:
            return None
        if latest_ok_sha:
            rc_a, _, _ = run_git(repo_root, "merge-base", "--is-ancestor", latest_ok_sha, ref)
            if rc_a == 0:
                rc_c, out_c, _ = run_git(repo_root, "rev-list", "--count", f"{latest_ok_sha}..{ref}")
                if rc_c == 0 and out_c.strip().isdigit():
                    return int(out_c.strip())
        if not cutoff_ms:
            return None
        cutoff_sec = max(0, int(cutoff_ms) // 1000)
        rc_c, out_c, _ = run_git(repo_root, "rev-list", "--count", f"--since={cutoff_sec}", ref)
        if rc_c == 0 and out_c.strip().isdigit():
            return int(out_c.strip())
        return None

    origin_commits_since_build = _commits_newer_than(origin_root, origin_head, build_mtime_ms)
    origin_commits_since_start = _commits_newer_than(
        origin_root, origin_head, svc_info["started_ms"] if svc_info else None,
    )

    result = {
        "workspace_mode": workspace_mode,
        "active_root": str(active_root),
        "origin_root": str(origin_root),
        "branch": branch,
        "target_branch": target_branch or branch,
        "head": head,
        "head_short": head[:10],
        "origin_head": origin_head,
        "origin_head_short": origin_head[:10],
        "origin_branch": origin_branch,
        "base": base_sha,
        "base_short": base_sha[:10],
        "ahead_of_origin": ahead_of_origin,
        "behind_origin": behind_origin,
        "dirty_files": dirty_files,
        "origin_dirty_files": origin_dirty,
        "origin_blocking_files": origin_blocking,
        "origin_benign_untracked": origin_benign,
        "verified_ready": verified_ready,
        "pending_review_id": pending_review_id,
        "commits_total": commits_total,
        "recent_commits": recent_commits,
        "build_drift": {
            "build_mtime_ms": build_mtime_ms,
            "commits_since_build": origin_commits_since_build,
            "service": svc_info,
            "commits_since_service_start": origin_commits_since_start,
        },
    }
    _cache_put(_GIT_STATE_CACHE, git_cache_key, copy.deepcopy(result))
    return result


def _controller_run_state(active, stop_requested, restarting, halted, unconfigured):
    if restarting:
        return "restarting"
    if active and stop_requested:
        return "stopping"
    if active:
        pause_state = active.get("pause_state", "running")
        if pause_state == "error":
            return "error"
        if pause_state in {"pausing", "paused", "resuming"}:
            return pause_state
        return "running"
    if halted:
        return "halted"
    return "unconfigured" if unconfigured else "idle"


def read_project_summary(proj):
    loop_dir = proj["loop_dir"]
    m_ver = master_version()
    ver, install_state = read_install_version(loop_dir)
    active = read_active_controller(loop_dir)
    stop_path = loop_dir / ".runtime" / "STOP"
    stop_requested = stop_path.is_file()

    with _RESTART_LOCK:
        restart_job = dict(_RESTART_JOBS.get(proj["id"]) or {}) or None

    config_data = {}
    try:
        config_data = json.loads((loop_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass

    problems_done = ideas_done = open_count = blocked_count = 0
    stage = "idle"
    active_item = None
    active_title = ""
    halted = None
    updated_ms = None
    meta = {}

    conn = open_ro_db(loop_dir)
    try:
        if conn is not None:
            meta = read_meta(conn)
            halted = meta.get("halted")
            current = meta.get("current") if isinstance(meta.get("current"), dict) else None
            if current:
                stage = current.get("stage") or "idle"
                if current.get("item_id"):
                    row = conn.execute("SELECT id, kind, title FROM items WHERE id=?", (current["item_id"],)).fetchone()
                    if row:
                        active_item = format_item_label(row["kind"], row["id"])
                        active_title = row["title"]
            for row in conn.execute("SELECT kind, status, COUNT(*) as c, MAX(updated) as u FROM items GROUP BY kind, status"):
                cnt = row["c"]
                u = to_epoch_ms(row["u"])
                if u and (updated_ms is None or u > updated_ms):
                    updated_ms = u
                if row["status"] == "done":
                    if row["kind"] == "problem":
                        problems_done += cnt
                    else:
                        ideas_done += cnt
                elif row["status"] in {"ready", "candidate", "working", "verifying", "proposed"}:
                    open_count += cnt
                elif row["status"] == "blocked":
                    blocked_count += cnt
    finally:
        if conn is not None:
            conn.close()

    ws = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else None
    worktree_ahead = 0
    if ws and ws.get("path") and ws.get("origin"):
        # Count against the live origin target branch HEAD, never a stale stored base.
        target_branch = ws.get("target_branch") or "main"
        origin_root = Path(ws["origin"])
        wt_path = Path(ws["path"])
        ahead_key = (
            str(origin_root),
            target_branch,
            str(wt_path),
            _git_dir_fingerprint(origin_root),
            _git_dir_fingerprint(wt_path),
        )
        hit, cached_ahead = _cache_get(_SUMMARY_AHEAD_CACHE, ahead_key, _SUMMARY_AHEAD_TTL_S)
        if hit:
            worktree_ahead = cached_ahead
        else:
            rc_oh, out_oh, _ = run_git(origin_root, "rev-parse", f"refs/heads/{target_branch}")
            if rc_oh != 0:
                rc_oh, out_oh, _ = run_git(origin_root, "rev-parse", "HEAD")
            origin_head = out_oh.strip() if rc_oh == 0 else ""
            if origin_head:
                rc_c, out_c, _ = run_git(wt_path, "rev-list", "--count", f"{origin_head}..HEAD")
                if rc_c == 0 and out_c.strip().isdigit():
                    worktree_ahead = int(out_c.strip())
            _cache_put(_SUMMARY_AHEAD_CACHE, ahead_key, worktree_ahead)

    has_checks = bool(config_data.get("checks"))
    run_state = _controller_run_state(
        active,
        stop_requested,
        bool(restart_job and restart_job.get("state") in {"stopping", "starting"}),
        halted,
        not has_checks and conn is None,
    )

    return {
        "id": proj["id"],
        "name": proj["name"],
        "project_root": str(proj["project_root"]),
        "loop_dir": str(loop_dir),
        "version": ver,
        "master_version": m_ver,
        "outdated": ver != m_ver,
        "installation_state": install_state,
        "run_state": run_state,
        "stage": stage,
        "active_item": active_item,
        "active_title": active_title,
        "halted": halted,
        "problems_done": problems_done,
        "ideas_done": ideas_done,
        "open_count": open_count,
        "blocked_count": blocked_count,
        "worktree_ahead": worktree_ahead,
        "workspace_mode": "isolated" if ws else "shared",
        "updated_ms": updated_ms,
    }


def _resolve_agent(config_data, phase):
    base = dict(config_data.get("agent") or {})
    override = (config_data.get("phase_agents") or {}).get(phase)
    if phase == "assess" and not override:
        override = (config_data.get("phase_agents") or {}).get("verify")
    if isinstance(override, dict):
        merged = dict(base)
        merged.update(override)
        return merged
    return base


def read_project_state(proj):
    loop_dir = proj["loop_dir"]
    m_ver = master_version()
    ver, install_state = read_install_version(loop_dir)
    active = read_active_controller(loop_dir)
    stop_path = loop_dir / ".runtime" / "STOP"
    stop_requested = stop_path.is_file()
    stop_immediate = False
    if stop_requested:
        try:
            stop_immediate = bool(json.loads(stop_path.read_text(encoding="utf-8")).get("immediate"))
        except (OSError, ValueError):
            stop_immediate = False

    with _RESTART_LOCK:
        restart_job = dict(_RESTART_JOBS.get(proj["id"]) or {}) or None

    config_data = {}
    try:
        config_data = json.loads((loop_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass

    goal_path = loop_dir / "goal.md"
    goal_text = goal_path.read_text(encoding="utf-8").strip() if goal_path.is_file() else ""

    meta = {}
    active_item = None
    phase_stats = []
    hotspots = []
    last_run = None
    verified_commits = 0
    counts = {
        "problems_done": 0,
        "ideas_done": 0,
        "problems_open": 0,
        "ideas_open": 0,
        "blocked": 0,
        "dismissed": 0,
        "duplicate": 0,
        "deferred": 0,
        "total_items": 0,
        "verified_commits": 0,
        "events_total": 0,
        "slices_total": 0,
    }

    conn = open_ro_db(loop_dir)
    try:
        if conn is not None:
            meta = read_meta(conn)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
            item_rows = conn.execute("SELECT * FROM items ORDER BY id DESC").fetchall()
            current_state = meta.get("current") if isinstance(meta.get("current"), dict) else None
            current_item_id = current_state.get("item_id") if current_state else None
            area_counts = {}
            for row in item_rows:
                rd = dict(row)
                st = rd["status"]
                kind = rd["kind"]
                counts["total_items"] += 1
                if st == "done":
                    if kind == "problem":
                        counts["problems_done"] += 1
                    else:
                        counts["ideas_done"] += 1
                    if rd.get("revision"):
                        verified_commits += 1
                    root_area = str(rd.get("area", "")).split(":", 1)[0].split(" ", 1)[0]
                    if root_area:
                        area_counts[root_area] = area_counts.get(root_area, 0) + 1
                elif st in {"ready", "candidate", "working", "verifying", "proposed"}:
                    if kind == "problem":
                        counts["problems_open"] += 1
                    else:
                        counts["ideas_open"] += 1
                elif st in counts:
                    counts[st] += 1
                if current_item_id and rd["id"] == current_item_id:
                    active_item = {
                        "id": rd["id"],
                        "label": format_item_label(kind, rd["id"]),
                        "kind": kind,
                        "status": st,
                        "priority": rd.get("priority", "p2"),
                        "title": rd.get("title", ""),
                        "area": rd.get("area", ""),
                    }
            counts["verified_commits"] = verified_commits

            # Latest runs row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "runs" in tables:
                rr = conn.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
                if rr:
                    rd = dict(rr)
                    last_run = {
                        "token": rd.get("token", ""),
                        "pid": rd.get("pid"),
                        "started_ms": to_epoch_ms(rd.get("started")),
                        "finished_ms": to_epoch_ms(rd.get("finished")),
                        "outcome": rd.get("outcome", ""),
                        "detail": rd.get("detail", ""),
                    }
            if "events" in tables:
                ev_cnt = conn.execute("SELECT COUNT(*) FROM events").fetchone()
                counts["events_total"] = int(ev_cnt[0]) if ev_cnt else 0
            if "phase_metrics" in tables:
                for pr in conn.execute(
                    """SELECT phase, COUNT(*) as runs, ROUND(AVG(seconds), 1) as avg_sec,
                       ROUND(AVG(tool_calls), 1) as avg_tools,
                       SUM(CASE WHEN repairs > 0 THEN 1 ELSE 0 END) as repaired,
                       SUM(CASE WHEN outcome='ok' THEN 1 ELSE 0 END) as ok_runs
                       FROM phase_metrics GROUP BY phase ORDER BY phase"""
                ):
                    phase_stats.append(dict(pr))
            if "discovery_coverage" in tables:
                sl_cnt = conn.execute("SELECT COUNT(*) FROM discovery_coverage").fetchone()
                counts["slices_total"] = int(sl_cnt[0]) if sl_cnt else 0
            hotspots = [
                {"area": a, "done_count": c}
                for a, c in sorted(area_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
            ]
    finally:
        if conn is not None:
            conn.close()

    current = meta.get("current") if isinstance(meta.get("current"), dict) else None
    halted = meta.get("halted")

    inflight = None
    if current and isinstance(current.get("inflight"), dict):
        inf = current["inflight"]
        started_ms = to_epoch_ms(inf.get("started"))
        elapsed_s = inf.get("elapsed_seconds")
        if active and started_ms:
            elapsed_s = max(float(elapsed_s or 0), round((now_ms() - started_ms) / 1000.0, 1))
        inflight = {
            "phase": inf.get("phase", ""),
            "started_ms": started_ms,
            "tool_calls": inf.get("tool_calls", 0),
            "last_tool": inf.get("last_tool", ""),
            "elapsed_seconds": elapsed_s,
            "session_id": inf.get("session_id", ""),
            "escalated": bool(inf.get("escalated")),
            "agent": inf.get("agent") or {},
        }

    last_audit = None
    if isinstance(meta.get("last_audit"), dict):
        la = meta["last_audit"]
        rep = la.get("report") if isinstance(la.get("report"), dict) else {}
        last_audit = {
            "topic": la.get("topic", ""),
            "mode": la.get("mode", ""),
            "slice": la.get("slice", ""),
            "time_ms": to_epoch_ms(la.get("time")),
            "findings_count": len(rep.get("findings") or []),
            "summary": (rep.get("summary") or "")[:360],
        }

    last_error = None
    if current and isinstance(current.get("last_error"), dict):
        le = dict(current["last_error"])
        le["time_ms"] = to_epoch_ms(le.pop("time", None))
        last_error = le

    run_state = _controller_run_state(
        active,
        stop_requested,
        bool(restart_job and restart_job.get("state") in {"stopping", "starting"}),
        halted,
        not config_data.get("checks") and counts["total_items"] == 0,
    )

    git_info = inspect_git_and_build(proj["id"], proj["name"], config_data, meta, loop_dir)
    counts["commits_total"] = git_info.get("commits_total", 0)
    deploy_pf = deploy_engine.preflight(proj, git_info, meta, active)
    # Keep verified_ready strictly consistent with receipt policy & source verification.
    if git_info.get("workspace_mode") == "isolated":
        git_info["verified_ready"] = bool(
            git_info.get("verified_ready")
            and deploy_pf.get("verified")
            and deploy_pf.get("target_sha") == git_info.get("head")
        )
    deploy_summary = {
        "configured": deploy_pf["configured"],
        "config_error": deploy_pf["config_error"],
        "name": deploy_pf["name"],
        "can_ship_now": deploy_pf["can_ship_now"],
        "commits_to_ship": deploy_pf["commits_to_ship"],
        "target_short": deploy_pf["target_short"],
        "migrations_count": len(deploy_pf["migrations_detected"]),
        "will_backup": deploy_pf["will_backup"],
        "needs_build_or_restart": deploy_pf["needs_build_or_restart"],
        "ship_modes": deploy_pf["ship_modes"],
        "blockers": deploy_pf["blockers"],
        "active_job": deploy_pf["active_job"],
        "last_deploy": deploy_pf["history"][0] if deploy_pf["history"] else None,
    }

    return {
        "project": {
            "id": proj["id"],
            "name": proj["name"],
            "project_root": str(proj["project_root"]),
            "loop_dir": str(loop_dir),
            "version": ver,
            "master_version": m_ver,
            "outdated": ver != m_ver,
            "installation_state": install_state,
            "goal": goal_text,
        },
        "runtime": {
            "run_state": run_state,
            "pid": active["pid"] if active else None,
            "run_id": active["token"] if active else "",
            "started_ms": active["started_ms"] if active else None,
            "stop_requested": stop_requested,
            "stop_immediate": stop_immediate,
            "pause_state": active.get("pause_state", "idle") if active else "idle",
            "pause_owner": active.get("pause_owner", "") if active else "",
            "pause_error": active.get("pause_error") if active else None,
            "halted": halted,
            "stage": current.get("stage", "idle") if current else "idle",
            "active_item": active_item,
            "inflight": inflight,
            "restart_job": restart_job,
            "last_run": last_run,
            "last_error": last_error,
            "last_audit": last_audit,
        },
        "counts": counts,
        "config": {
            "agents": {p: _resolve_agent(config_data, p) for p in ("discover", "assess", "implement", "verify")},
            "escalation_agent": config_data.get("escalation_agent"),
            "discovery_round": config_data.get("discovery_round"),
            "ideation": config_data.get("ideation") or {},
            "checks": [c.get("name", "check") for c in (config_data.get("checks") or [])],
            "fast_checks": [c.get("name", "fast") for c in (config_data.get("fast_checks") or [])],
            "scope": config_data.get("scope") or [],
            "commit_on_pass": bool(config_data.get("commit_on_pass", True)),
            "quarantine_policy": config_data.get("quarantine_policy", "auto"),
            "timeout_seconds": config_data.get("timeout_seconds"),
            "inactivity_timeout_seconds": config_data.get("inactivity_timeout_seconds"),
        },
        "git": git_info,
        "deploy": deploy_summary,
        "metrics": {
            "phases": phase_stats,
            "hotspots": hotspots,
        },
        "server_now": now_ms(),
    }


def read_item_detail(proj, label):
    if not ITEM_LABEL_RE.match(label):
        return None
    item_id = int(label.split("-", 1)[1])
    conn = open_ro_db(proj["loop_dir"])
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return None
        rd = dict(row)
        actual_label = format_item_label(rd["kind"], rd["id"])
        if actual_label != label:
            return None
        qref = rd.get("quarantine_ref") or ""
        patch_text = ""
        if qref:
            qp = Path(qref)
            if qp.is_file() and proj["loop_dir"].resolve() in qp.resolve().parents:
                patch_text = qp.read_text(encoding="utf-8", errors="replace")[:80000]
        return {
            "label": actual_label,
            "kind": rd["kind"],
            "status": rd["status"],
            "key": rd.get("issue_key", ""),
            "priority": rd.get("priority", "p2"),
            "risk": rd.get("risk", "low"),
            "impact": rd.get("impact", "medium"),
            "effort": rd.get("effort", "medium"),
            "area": rd.get("area", ""),
            "title": rd.get("title", ""),
            "evidence": rd.get("evidence", ""),
            "acceptance": rd.get("acceptance", ""),
            "summary": rd.get("summary", ""),
            "last_failure": rd.get("last_failure", ""),
            "disposition_reason": rd.get("disposition_reason", ""),
            "blocker_kind": rd.get("blocker_kind", ""),
            "revision": rd.get("revision", ""),
            "attempts": rd.get("attempts", 0),
            "stalls": rd.get("stalls", 0),
            "created_ms": to_epoch_ms(rd.get("created")),
            "updated_ms": to_epoch_ms(rd.get("updated")),
            "quarantine_patch": patch_text,
        }
    finally:
        conn.close()


def _clamp_int(raw, default, lo, hi):
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _parse_cli_json_object(out):
    """Parse a JSON object printed by a CLI command, ignoring trailing prose lines."""
    text = (out or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    try:
        parsed, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _serialize_item_row(rd, cols):
    qref = rd.get("quarantine_ref", "") if "quarantine_ref" in cols else ""
    return {
        "id": rd["id"],
        "label": format_item_label(rd["kind"], rd["id"]),
        "kind": rd["kind"],
        "status": rd["status"],
        "key": rd.get("issue_key", ""),
        "priority": rd.get("priority", "p2"),
        "risk": rd.get("risk", "low"),
        "impact": rd.get("impact", "medium") if "impact" in cols else "medium",
        "effort": rd.get("effort", "medium") if "effort" in cols else "medium",
        "area": rd.get("area", ""),
        "title": rd.get("title", ""),
        "attempts": rd.get("attempts", 0),
        "stalls": rd.get("stalls", 0),
        "blocker_kind": rd.get("blocker_kind", "") if "blocker_kind" in cols else "",
        "last_failure": rd.get("last_failure", ""),
        "disposition_reason": rd.get("disposition_reason", "") if "disposition_reason" in cols else "",
        "revision": (rd.get("revision") or "")[:12],
        "created_ms": to_epoch_ms(rd.get("created")),
        "updated_ms": to_epoch_ms(rd.get("updated")),
        "has_quarantine_patch": bool(qref and Path(qref).is_file()),
    }


def read_paginated_items(proj, bucket="queue", page=1, page_size=25, kind="all", status="all", q=""):
    bucket = bucket if bucket in {"queue", "ledger", "dispositions", "all"} else "queue"
    page = _clamp_int(page, 1, 1, 10000)
    page_size = _clamp_int(page_size, 25, 5, 200)
    q_norm = str(q or "").strip().lower()
    kind = str(kind or "all").strip().lower()
    status = str(status or "all").strip().lower()

    conn = open_ro_db(proj["loop_dir"])
    if conn is None:
        return {
            "items": [], "total": 0, "page": 1, "page_size": page_size,
            "total_pages": 1, "bucket": bucket, "kind": kind, "status": status, "q": q_norm, "server_now": now_ms(),
        }
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
        rows = [dict(r) for r in conn.execute("SELECT * FROM items")]
    finally:
        conn.close()

    queue_statuses = {"working", "verifying", "ready", "candidate", "proposed"}
    disp_statuses = {"blocked", "dismissed", "duplicate", "deferred"}

    filtered = []
    for rd in rows:
        st = rd.get("status", "")
        kd = rd.get("kind", "")
        if bucket == "queue" and st not in queue_statuses:
            continue
        if bucket == "ledger" and st != "done":
            continue
        if bucket == "dispositions" and st not in disp_statuses:
            continue
        if kind in {"problem", "idea"} and kd != kind:
            continue
        if status != "all" and st != status:
            continue
        item = _serialize_item_row(rd, cols)
        if q_norm:
            hay = " ".join(str(x or "") for x in (
                item["label"], item["title"], item["area"], item["key"],
                item["revision"], item["status"], item["blocker_kind"],
                item["disposition_reason"], item["last_failure"], rd.get("summary", ""),
            )).lower()
            if q_norm not in hay:
                continue
        filtered.append(item)

    if bucket == "queue":
        rank = {"working": 0, "verifying": 0, "ready": 1, "candidate": 2, "proposed": 3}
        filtered.sort(key=lambda x: (rank.get(x["status"], 9), x["id"]))
    else:
        filtered.sort(key=lambda x: (x["updated_ms"] or 0, x["id"]), reverse=True)

    total = len(filtered)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    start = (page - 1) * page_size
    page_items = filtered[start:start + page_size]

    return {
        "items": page_items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "bucket": bucket,
        "kind": kind,
        "status": status,
        "q": q_norm,
        "server_now": now_ms(),
    }


def read_paginated_events(proj, page=1, page_size=50, kind="all", q=""):
    page = _clamp_int(page, 1, 1, 10000)
    page_size = _clamp_int(page_size, 50, 10, 200)
    kind = str(kind or "all").strip()
    q_norm = str(q or "").strip().lower()

    conn = open_ro_db(proj["loop_dir"])
    if conn is None:
        return {
            "events": [], "total": 0, "page": 1, "page_size": page_size,
            "total_pages": 1, "kinds": [], "kind": kind, "q": q_norm, "server_now": now_ms(),
        }
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "events" not in tables:
            return {
                "events": [], "total": 0, "page": 1, "page_size": page_size,
                "total_pages": 1, "kinds": [], "kind": kind, "q": q_norm, "server_now": now_ms(),
            }
        label_by_id = {}
        if "items" in tables:
            for ir in conn.execute("SELECT id, kind FROM items"):
                label_by_id[ir["id"]] = format_item_label(ir["kind"], ir["id"])

        kinds = [r[0] for r in conn.execute("SELECT DISTINCT kind FROM events ORDER BY kind") if r[0]]
        where = []
        params = []
        if kind and kind != "all":
            where.append("kind = ?")
            params.append(kind)
        if q_norm:
            like = f"%{q_norm}%"
            matched_ids = [
                iid for iid, lbl in label_by_id.items() if q_norm in lbl.lower()
            ]
            if matched_ids:
                placeholders = ",".join("?" for _ in matched_ids)
                where.append(f"(LOWER(detail) LIKE ? OR LOWER(kind) LIKE ? OR item_id IN ({placeholders}))")
                params.extend([like, like, *matched_ids])
            else:
                where.append("(LOWER(detail) LIKE ? OR LOWER(kind) LIKE ?)")
                params.extend([like, like])

        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        total = int(conn.execute(f"SELECT COUNT(*) FROM events{where_sql}", params).fetchone()[0])
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        rows = conn.execute(
            f"SELECT id, stamp, kind, item_id, detail FROM events{where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, page_size, offset],
        ).fetchall()
    finally:
        conn.close()

    events = [
        {
            "id": er["id"],
            "stamp_ms": to_epoch_ms(er["stamp"]),
            "kind": er["kind"],
            "item_label": label_by_id.get(er["item_id"], ""),
            "detail": er["detail"],
        }
        for er in rows
    ]
    return {
        "events": events,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "kinds": kinds,
        "kind": kind,
        "q": q_norm,
        "server_now": now_ms(),
    }


def read_paginated_coverage(proj, page=1, page_size=25, q=""):
    page = _clamp_int(page, 1, 1, 10000)
    page_size = _clamp_int(page_size, 25, 5, 200)
    q_norm = str(q or "").strip().lower()

    conn = open_ro_db(proj["loop_dir"])
    if conn is None:
        return {
            "slices": [], "total": 0, "page": 1, "page_size": page_size,
            "total_pages": 1, "q": q_norm, "server_now": now_ms(),
        }
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "discovery_coverage" not in tables:
            return {
                "slices": [], "total": 0, "page": 1, "page_size": page_size,
                "total_pages": 1, "q": q_norm, "server_now": now_ms(),
            }
        where_sql = ""
        params = []
        if q_norm:
            like = f"%{q_norm}%"
            where_sql = " WHERE LOWER(slice) LIKE ? OR LOWER(mode) LIKE ? OR LOWER(status) LIKE ? OR LOWER(detail) LIKE ?"
            params = [like, like, like, like]
        total = int(conn.execute(f"SELECT COUNT(*) FROM discovery_coverage{where_sql}", params).fetchone()[0])
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        rows = conn.execute(
            f"""SELECT slice, mode, last_head, findings_count, status, detail, last_run
                FROM discovery_coverage{where_sql}
                ORDER BY last_run DESC LIMIT ? OFFSET ?""",
            [*params, page_size, offset],
        ).fetchall()
    finally:
        conn.close()

    slices = [
        {
            "slice": dr["slice"],
            "mode": dr["mode"],
            "head": (dr["last_head"] or "")[:10],
            "findings_count": dr["findings_count"],
            "status": dr["status"],
            "summary": dr["detail"],
            "stamp_ms": to_epoch_ms(dr["last_run"]),
        }
        for dr in rows
    ]
    return {
        "slices": slices,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "q": q_norm,
        "server_now": now_ms(),
    }


def read_paginated_commits(proj, page=1, page_size=25, q=""):
    page = _clamp_int(page, 1, 1, 10000)
    page_size = _clamp_int(page_size, 25, 5, 100)
    q_norm = str(q or "").strip()

    loop_dir = proj["loop_dir"]
    config_data = {}
    try:
        config_data = json.loads((loop_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    meta = {}
    conn = open_ro_db(loop_dir)
    if conn is not None:
        try:
            meta = read_meta(conn)
        finally:
            conn.close()

    ws = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else None
    active_root = (loop_dir / config_data.get("root", "..")).resolve()
    origin_root = Path(ws["origin"]).resolve() if (ws and ws.get("origin")) else None
    target_branch = (ws.get("target_branch") or "main") if ws else ""
    commits_key = (
        str(active_root),
        str(origin_root) if origin_root else "",
        target_branch,
        _git_dir_fingerprint(active_root),
        _git_dir_fingerprint(origin_root) if origin_root and origin_root != active_root else None,
        page,
        page_size,
        q_norm,
    )
    hit, cached = _cache_get(_COMMITS_CACHE, commits_key, _COMMITS_TTL_S)
    if hit:
        out = copy.deepcopy(cached)
        out["server_now"] = now_ms()
        return out

    ahead_shas = set()
    if origin_root is not None:
        rc_oh, out_oh, _ = run_git(origin_root, "rev-parse", f"refs/heads/{target_branch}")
        if rc_oh != 0:
            rc_oh, out_oh, _ = run_git(origin_root, "rev-parse", "HEAD")
        origin_head = out_oh.strip() if rc_oh == 0 else ""
        if origin_head:
            rc_ah, out_ah, _ = run_git(active_root, "rev-list", f"{origin_head}..HEAD")
            if rc_ah == 0:
                ahead_shas = {s.strip() for s in out_ah.splitlines() if s.strip()}

    count_args = ["rev-list", "--count", "HEAD"]
    if q_norm:
        count_args = ["rev-list", "--count", "--fixed-strings", "-i", f"--grep={q_norm}", "HEAD"]
    rc_c, out_c, _ = run_git(active_root, *count_args)
    total = int(out_c.strip()) if rc_c == 0 and out_c.strip().isdigit() else 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    skip = (page - 1) * page_size

    log_args = ["log", f"--skip={skip}", f"-n{page_size}", "--format=%H%x1f%h%x1f%ct%x1f%an%x1f%s"]
    if q_norm:
        log_args.extend(["--fixed-strings", "-i", f"--grep={q_norm}"])
    commits = []
    if total > 0:
        rc_l, out_l, _ = run_git(active_root, *log_args)
        if rc_l == 0:
            for row in out_l.splitlines():
                parts = row.split("\x1f")
                if len(parts) == 5:
                    sha, short_sha, ct, author, subject = parts
                    commits.append({
                        "sha": sha,
                        "short_sha": short_sha,
                        "timestamp_ms": int(ct) * 1000 if ct.isdigit() else None,
                        "author": author,
                        "subject": subject,
                        "unintegrated": sha in ahead_shas,
                    })
    result = {
        "commits": commits,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "q": q_norm,
        "server_now": now_ms(),
    }
    _cache_put(_COMMITS_CACHE, commits_key, copy.deepcopy(result))
    return result


def _slice_lines(raw_lines, name, mtime_ms=None, size_bytes=None, max_lines=500, offset=0, q=""):
    total_lines = len(raw_lines)
    q_norm = str(q or "").strip().lower()
    if q_norm:
        filtered = [ln for ln in raw_lines if q_norm in ln.lower()]
    else:
        filtered = raw_lines
    matched = len(filtered)
    end_idx = max(0, matched - offset)
    start_idx = max(0, end_idx - max_lines)
    sliced = filtered[start_idx:end_idx]
    return {
        "name": name or "",
        "mtime_ms": mtime_ms,
        "size_bytes": size_bytes or 0,
        "total_lines": total_lines,
        "matched_lines": matched,
        "start_line": start_idx + 1 if sliced else 0,
        "end_line": end_idx if sliced else 0,
        "has_older": start_idx > 0,
        "has_newer": end_idx < matched,
        "lines": sliced,
    }


def _empty_log_slice(name=""):
    return {
        "name": name or "",
        "mtime_ms": None,
        "size_bytes": 0,
        "total_lines": 0,
        "matched_lines": 0,
        "start_line": 0,
        "end_line": 0,
        "has_older": False,
        "has_newer": False,
        "lines": [],
    }


def _slice_log_file(path, max_lines=500, offset=0, q=""):
    if not path or not _safe_is_file(path):
        return _empty_log_slice(path.name if path else "")
    try:
        st = path.stat()
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return _empty_log_slice(path.name)
    return _slice_lines(raw_lines, path.name, int(st.st_mtime * 1000), st.st_size, max_lines, offset, q)


def _finnish_log_stamp(ms):
    return datetime.fromtimestamp(ms / 1000.0).strftime("%d.%m.%Y %H.%M.%S")


DOCKER_LOG_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\s?(.*)$"
)


def _service_log_source(proj, limit):
    """Read bounded live service log lines without leaking raw machine timestamps."""
    svc = _match_service_for_project(proj["id"], proj["name"])
    if not svc:
        return None, "", "no service"
    st = svc.get("status") or {}
    stype = st.get("type")
    if stype in {"systemd-user", "systemd-system"} and st.get("unit"):
        unit = st["unit"]
        cmd = ["sudo", "-n", "journalctl"] if stype == "systemd-system" else ["journalctl", "--user"]
        cmd += ["-u", unit, "-n", str(limit), "--no-pager", "--output=json"]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=12, env=subproc_env())
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"{unit} (journalctl error: {exc})", stype
        if res.returncode != 0 and not res.stdout.strip():
            detail = (res.stderr or res.stdout or "").strip()[:200]
            return [], f"{unit} (journalctl failed: {detail})", stype
        lines = []
        for raw_line in res.stdout.splitlines():
            raw_line = raw_line.strip()
            if not raw_line.startswith("{"):
                continue
            try:
                rec = json.loads(raw_line)
            except ValueError:
                continue
            ts_raw = str(rec.get("__REALTIME_TIMESTAMP", ""))
            ms = int(ts_raw) // 1000 if ts_raw.isdigit() else None
            msg = rec.get("MESSAGE", "")
            if isinstance(msg, list):
                try:
                    msg = bytes(msg).decode("utf-8", errors="replace")
                except (TypeError, ValueError):
                    msg = str(msg)
            stamp = _finnish_log_stamp(ms) if ms else ""
            lines.append(f"{stamp} {msg}".strip())
        return lines, f"{unit} (journalctl)", stype
    if stype == "docker" and st.get("container"):
        container = st["container"]
        cmd = ["docker", "logs", "--tail", str(limit), "--timestamps", container]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=subproc_env())
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"{container} (docker logs error: {exc})", stype
        if res.returncode != 0 and not (res.stdout.strip() or res.stderr.strip()):
            return [], f"{container} (docker logs failed)", stype
        timed = []
        for stream in (res.stdout, res.stderr):
            for raw_line in stream.splitlines():
                match = DOCKER_LOG_TS_RE.match(raw_line)
                if not match:
                    timed.append((None, raw_line))
                    continue
                ms = _parse_docker_time(match.group(1))
                stamp = _finnish_log_stamp(ms) if ms else ""
                timed.append((ms, f"{stamp} {match.group(2)}".strip()))
        if all(ms is not None for ms, _ in timed):
            timed.sort(key=lambda pair: pair[0])
        return [text for _, text in timed], f"{container} (docker logs)", stype
    return None, f"{svc.get('title') or svc.get('id')} (unsupported service type)", stype


def read_project_logs(proj, max_lines=500, source="", file_name="", offset=0, q=""):
    max_lines = _clamp_int(max_lines, 500, 50, 5000)
    offset = _clamp_int(offset, 0, 0, 500_000)
    runtime = proj["loop_dir"] / ".runtime"
    logs_dir = runtime / "logs"

    phase_files = []
    if _safe_is_dir(logs_dir):
        sized = []
        try:
            for p in logs_dir.iterdir():
                if not _safe_is_file(p) or p.suffix != ".log":
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                sized.append((st.st_mtime, p, st))
        except OSError:
            sized = []
        sized.sort(key=lambda item: item[0], reverse=True)
        for _mtime, p, st in sized[:50]:
            phase_files.append({
                "name": p.name,
                "mtime_ms": int(st.st_mtime * 1000),
                "size_bytes": st.st_size,
            })

    chosen_worker = None
    if file_name and LOG_FILE_RE.match(file_name):
        cand = logs_dir / file_name
        if cand.is_file() and logs_dir.resolve() in cand.resolve().parents:
            chosen_worker = cand
    if chosen_worker is None and phase_files:
        chosen_worker = logs_dir / phase_files[0]["name"]

    ctrl_path = runtime / "controller.log"
    deploy_path = runtime / "deploy-latest.log"

    src_key = source if source in {"worker", "controller", "deploy", "service"} else ""
    service_meta = None
    if src_key == "controller":
        active_slice = _slice_log_file(ctrl_path, max_lines=max_lines, offset=offset, q=q)
    elif src_key == "deploy":
        active_slice = _slice_log_file(deploy_path, max_lines=max_lines, offset=offset, q=q)
    elif src_key == "service":
        limit = min(max_lines + offset, 5000)
        svc_lines, svc_name, svc_type = _service_log_source(proj, limit)
        service_meta = {"matched": svc_lines is not None, "name": svc_name, "type": svc_type}
        if svc_lines is None:
            active_slice = _empty_log_slice(svc_name)
        else:
            active_slice = _slice_lines(svc_lines, svc_name, now_ms(), None, max_lines, offset, q)
    else:
        active_slice = _slice_log_file(chosen_worker, max_lines=max_lines, offset=offset, q=q)

    # Backward-compatible fields when called without `source`
    ctrl_compat = active_slice["lines"] if src_key == "controller" else _slice_log_file(ctrl_path, max_lines=min(max_lines, 500))["lines"]
    worker_compat = active_slice if src_key not in {"controller", "deploy", "service"} else _slice_log_file(chosen_worker, max_lines=min(max_lines, 500))

    return {
        "source": src_key or "worker",
        "active": active_slice,
        "files": phase_files,
        "has_deploy_log": deploy_path.is_file() and deploy_path.stat().st_size > 0,
        "controller": ctrl_compat,
        "service": service_meta,
        "worker": {
            "name": worker_compat["name"],
            "mtime_ms": worker_compat["mtime_ms"],
            "lines": worker_compat["lines"],
            "total_lines": worker_compat["total_lines"],
        },
        "server_now": now_ms(),
    }


def read_project_deploy(proj, force_refresh=False):
    loop_dir = proj["loop_dir"]
    config_data = {}
    try:
        config_data = json.loads((loop_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    meta = {}
    conn = open_ro_db(loop_dir)
    if conn is not None:
        try:
            meta = read_meta(conn)
        finally:
            conn.close()
    active = read_active_controller(loop_dir)
    git_info = inspect_git_and_build(
        proj["id"], proj["name"], config_data, meta, loop_dir, force_refresh=force_refresh,
    )
    return deploy_engine.preflight(proj, git_info, meta, active, force_refresh=force_refresh)


def read_commit_diff(proj, sha):
    if not HEX_SHA_RE.match(sha):
        return None
    loop_dir = proj["loop_dir"]
    config_data = {}
    try:
        config_data = json.loads((loop_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    active_root = (loop_dir / config_data.get("root", "..")).resolve()
    rc_m, out_m, _ = run_git(
        active_root, "show", "-s", "--format=%H%x1f%h%x1f%ct%x1f%an%x1f%s%x1f%b", sha,
    )
    if rc_m != 0:
        return None
    parts = out_m.split("\x1f", 5)
    if len(parts) < 5:
        return None
    rc_d, out_d, _ = run_git(active_root, "show", "--stat", "--patch", "--no-color", "-M", sha, timeout=20)
    diff_text = out_d if rc_d == 0 else ""
    truncated = len(diff_text) > 120_000
    return {
        "sha": parts[0].strip(),
        "short_sha": parts[1].strip(),
        "timestamp_ms": int(parts[2].strip()) * 1000 if parts[2].strip().isdigit() else None,
        "author": parts[3].strip(),
        "subject": parts[4].strip(),
        "body": parts[5].strip() if len(parts) > 5 else "",
        "diff": diff_text[:120_000],
        "truncated": truncated,
    }


def run_loop_cli(loop_dir, *cli_args, timeout=45):
    cmd = [sys.executable, str(loop_dir / "run.py"), *cli_args]
    try:
        res = subprocess.run(
            cmd,
            cwd=str(loop_dir.parent),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=subproc_env(),
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"CLI timed out after {timeout}s"
    except OSError as exc:
        return 1, "", str(exc)


# DeepSeek API pricing: peak (2x) Monday-Friday 01:00-04:00 and 06:00-10:00 UTC;
# every other hour, all weekend, and Chinese public holidays are off-peak (0.5x).
# Only UTC is evaluated so daylight saving never shifts the windows.
DEEPSEEK_PEAK_WINDOWS_UTC = ((1, 4), (6, 10))
# Chinese public holidays in China Standard Time that DeepSeek bills off-peak.
# Extend this static table yearly from the State Council holiday notice; the
# guard makes no network call.
DEEPSEEK_HOLIDAY_DATES = frozenset({
    # 2027: State Council notice 国办发明电〔2026〕10号
    (2027, 1, 1), (2027, 1, 2), (2027, 1, 3),
    (2027, 2, 5), (2027, 2, 6), (2027, 2, 7), (2027, 2, 8), (2027, 2, 9),
    (2027, 2, 10), (2027, 2, 11), (2027, 2, 12), (2027, 2, 13),
    (2027, 4, 3), (2027, 4, 4), (2027, 4, 5),
    (2027, 5, 1), (2027, 5, 2), (2027, 5, 3), (2027, 5, 4), (2027, 5, 5),
    (2027, 6, 9),
    (2027, 9, 15),
    (2027, 10, 1), (2027, 10, 2), (2027, 10, 3), (2027, 10, 4),
    (2027, 10, 5), (2027, 10, 6), (2027, 10, 7),
})
DEEPSEEK_PRE_PEAK_MS = 300_000
DEEPSEEK_GUARD_RESUME_BACKOFF_MS = 60_000
DEEPSEEK_GUARD_TICK_S = 10.0
DEEPSEEK_GUARD_STATE_ENV = "STEADYLOOP_DEEPSEEK_GUARD_STATE"
_DEEPSEEK_GUARD_LOCK = threading.Lock()


def _deepseek_peak_intervals(day):
    if day.weekday() >= 5 or (day.year, day.month, day.day) in DEEPSEEK_HOLIDAY_DATES:
        return []
    midnight_ms = calendar.timegm(day.timetuple()) * 1000
    return [
        (midnight_ms + start_hour * 3_600_000, midnight_ms + end_hour * 3_600_000)
        for start_hour, end_hour in DEEPSEEK_PEAK_WINDOWS_UTC
    ]


def deepseek_peak_status(now_ms_value):
    """Return peak flag plus the epoch ms where the next peak/off-peak flip happens."""
    now_value = int(now_ms_value)
    day = datetime.fromtimestamp(now_value / 1000, tz=timezone.utc).date()
    for offset in range(0, 400):
        for start_ms, end_ms in _deepseek_peak_intervals(day + timedelta(days=offset)):
            if start_ms <= now_value < end_ms:
                return {"peak": True, "next_change_ms": end_ms}
            if now_value < start_ms:
                return {"peak": False, "next_change_ms": start_ms}
    raise ValueError(f"no DeepSeek peak boundary found after {now_value}")


def deepseek_guard_state_path():
    override = os.environ.get(DEEPSEEK_GUARD_STATE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "steadyloop-web" / "deepseek-guard.json"


def _deepseek_guard_default_state():
    return {"enabled": True, "paused": {}, "windows": {}}


def read_deepseek_guard_state():
    state = _deepseek_guard_default_state()
    try:
        raw = json.loads(deepseek_guard_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if not isinstance(raw, dict):
        return state
    state["enabled"] = bool(raw.get("enabled", True))
    paused = raw.get("paused")
    if isinstance(paused, dict):
        for pid, entry in paused.items():
            if not isinstance(pid, str) or not isinstance(entry, dict):
                continue
            since = entry.get("since_ms")
            clean = {
                "since_ms": int(since) if isinstance(since, (int, float)) and not isinstance(since, bool) else 0,
            }
            for key in ("run_id", "owner"):
                value = entry.get(key)
                if isinstance(value, str) and 1 <= len(value) <= 128:
                    clean[key] = value
            if entry.get("pending") in {"pause", "resume"}:
                clean["pending"] = entry["pending"]
            state["paused"][pid] = clean
    windows = raw.get("windows")
    if isinstance(windows, dict):
        for pid, win in windows.items():
            if not isinstance(pid, str) or not isinstance(win, dict):
                continue
            clean = {
                key: int(value)
                for key, value in win.items()
                if key in {"pause_fail", "resume_fail"}
                and isinstance(value, (int, float)) and not isinstance(value, bool)
            }
            if isinstance(win.get("run_id"), str) and win["run_id"]:
                clean["run_id"] = win["run_id"]
            if clean:
                state["windows"][pid] = clean
    return state


def write_deepseek_guard_state(state):
    path = deepseek_guard_state_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
    except OSError:
        pass
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}-{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def deepseek_guard_status(now_value=None):
    current_ms = now_ms() if now_value is None else int(now_value)
    status = deepseek_peak_status(current_ms)
    state = read_deepseek_guard_state()
    return {
        "now_ms": current_ms,
        "peak": status["peak"],
        "next_change_ms": status["next_change_ms"],
        "guard_enabled": state["enabled"],
        "paused": sorted(state["paused"].keys()),
    }


def _guard_backoff(win, run_id, key, current_ms):
    if win.get("run_id") != run_id:
        return False
    failed_ms = int(win.get(key) or 0)
    return bool(failed_ms and (current_ms - failed_ms) < DEEPSEEK_GUARD_RESUME_BACKOFF_MS)


def deepseek_guard_plan(now_ms_value, projects, state):
    """Plan same-run graceful pauses and resumes without subprocesses or file access."""
    if not state.get("enabled", True):
        return []
    current_ms = int(now_ms_value)
    status = deepseek_peak_status(current_ms)
    peak = status["peak"]
    next_change_ms = status["next_change_ms"]
    pre_peak = (not peak) and (next_change_ms - current_ms) <= DEEPSEEK_PRE_PEAK_MS
    paused = state.get("paused") or {}
    windows = state.get("windows") or {}
    actions = []
    for proj in projects:
        pid = proj["id"]
        active = bool(proj.get("active"))
        run_id = proj.get("run_id") or ""
        pause_state = proj.get("pause_state") or ("running" if active else "idle")
        win = windows.get(pid) or {}
        if peak or pre_peak:
            if not active or not run_id or pause_state != "running":
                continue
            if _guard_backoff(win, run_id, "pause_fail", current_ms):
                continue
            actions.append({
                "action": "pause",
                "project_id": pid,
                "loop_dir": proj["loop_dir"],
                "args": ["pause", "--owner", "deepseek-guard", "--expect-run-id", run_id],
                "timeout": 20,
                "run_id": run_id,
                "window_ms": next_change_ms,
                "paused_entry": {
                    "since_ms": current_ms,
                    "run_id": run_id,
                    "owner": "deepseek-guard",
                },
            })
            continue
        entry = paused.get(pid)
        if (
            not active or not run_id or not isinstance(entry, dict)
            or entry.get("run_id") != run_id or entry.get("owner") != "deepseek-guard"
            or proj.get("pause_owner") != "deepseek-guard"
            or pause_state not in {"pausing", "paused"}
        ):
            continue
        if _guard_backoff(win, run_id, "resume_fail", current_ms):
            continue
        actions.append({
            "action": "resume",
            "project_id": pid,
            "loop_dir": proj["loop_dir"],
            "args": ["resume", "--owner", "deepseek-guard", "--expect-run-id", run_id],
            "timeout": 20,
            "run_id": run_id,
        })
    return actions


def deepseek_guard_apply(state, action, ok, now_ms_value):
    """Record one executed guard action into the in-memory state dict."""
    pid = action["project_id"]
    kind = action["action"]
    run_id = action["run_id"]
    windows = state.setdefault("windows", {})
    win = windows.get(pid) or {}
    if win.get("run_id") != run_id:
        win = {"run_id": run_id}
        windows[pid] = win
    paused = state.setdefault("paused", {})
    entry = paused.get(pid)
    if kind == "pause":
        if ok:
            win.pop("pause_fail", None)
            paused[pid] = dict(action["paused_entry"])
        else:
            win["pause_fail"] = int(now_ms_value)
            if isinstance(entry, dict) and entry.get("run_id") == run_id:
                paused.pop(pid, None)
        return
    if kind == "resume":
        if ok:
            paused.pop(pid, None)
            win.pop("resume_fail", None)
        else:
            win["resume_fail"] = int(now_ms_value)
            if isinstance(entry, dict):
                entry.pop("pending", None)
        return
    raise ValueError(f"unknown DeepSeek guard action: {kind}")


def _guard_project(pid, proj):
    receipt = read_active_controller(proj["loop_dir"])
    return {
        "id": pid,
        "loop_dir": proj["loop_dir"],
        "active": bool(receipt),
        "run_id": receipt.get("token", "") if receipt else "",
        "pause_state": receipt.get("pause_state", "running") if receipt else "idle",
        "pause_owner": receipt.get("pause_owner", "") if receipt else "",
    }


def _reconcile_guard_state(state, projects):
    """Drop stale, legacy, manually owned, and already-resumed markers."""
    by_id = {proj["id"]: proj for proj in projects}
    paused = state.setdefault("paused", {})
    changed = False
    for pid, entry in list(paused.items()):
        proj = by_id.get(pid)
        run_id = entry.get("run_id") if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict) or not run_id or not proj or not proj["active"]
            or proj["run_id"] != run_id
        ):
            paused.pop(pid, None)
            changed = True
            continue
        if (
            proj["pause_state"] in {"running", "resuming"}
            or proj["pause_owner"] != "deepseek-guard"
            or entry.get("owner") != "deepseek-guard"
        ):
            paused.pop(pid, None)
            changed = True
            continue
        if "pending" in entry:
            entry.pop("pending", None)
            changed = True
    return changed


def _journal_guard_action(action):
    """Persist intent before invoking the CLI so a web crash is recoverable."""
    with _DEEPSEEK_GUARD_LOCK:
        state = read_deepseek_guard_state()
        pid = action["project_id"]
        existing = state.setdefault("paused", {}).get(pid)
        if action["action"] == "pause":
            entry = dict(action["paused_entry"])
        else:
            if (
                not isinstance(existing, dict)
                or existing.get("run_id") != action["run_id"]
                or existing.get("owner") != "deepseek-guard"
            ):
                return False
            entry = dict(existing)
        entry["pending"] = action["action"]
        state["paused"][pid] = entry
        write_deepseek_guard_state(state)
        return True


def deepseek_guard_tick(now_ms_value=None):
    """Pause active controllers near peak and resume only guard-owned runs off-peak."""
    with _DEEPSEEK_GUARD_LOCK:
        state = read_deepseek_guard_state()
        if not state["enabled"]:
            return []
    projects = [
        _guard_project(pid, proj)
        for pid, proj in discover_projects().items()
    ]
    current_ms = now_ms() if now_ms_value is None else int(now_ms_value)
    with _DEEPSEEK_GUARD_LOCK:
        state = read_deepseek_guard_state()
        if _reconcile_guard_state(state, projects):
            write_deepseek_guard_state(state)
    actions = deepseek_guard_plan(current_ms, projects, state)
    executed = []
    for action in actions:
        command = action["args"][0]
        if not _cli_supports_command(action["loop_dir"], command, "--expect-run-id"):
            rc, out, err = 1, "", f"{command} is unsupported; upgrade this project copy before enabling the guard"
        elif not _journal_guard_action(action):
            continue
        else:
            rc, out, err = run_loop_cli(action["loop_dir"], *action["args"], timeout=action["timeout"])
        with _DEEPSEEK_GUARD_LOCK:
            latest = read_deepseek_guard_state()
            deepseek_guard_apply(latest, action, rc == 0, now_ms())
            try:
                write_deepseek_guard_state(latest)
            except OSError as exc:
                sys.stderr.write(f"[steadyloop-web] deepseek guard state write failed: {exc}\n")
                sys.stderr.flush()
        if rc != 0:
            sys.stdout.write(
                f"[steadyloop-web] deepseek guard {action['action']} failed for "
                f"{action['project_id']}: {err or out}\n"
            )
            sys.stdout.flush()
        executed.append({**action, "ok": rc == 0})
    return executed


def start_deepseek_guard_thread():
    def _loop():
        while True:
            try:
                deepseek_guard_tick()
            except Exception:  # noqa: BLE001 - the guard thread must never take the server down
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
            time.sleep(DEEPSEEK_GUARD_TICK_S)

    thread = threading.Thread(target=_loop, name="steadyloop-deepseek-guard", daemon=True)
    thread.start()
    return thread


# Master update check: compares the local master VERSION with the latest GitHub
# Release tag. State is cached in the user state dir; the browser poll only reads it.
UPDATE_STATE_ENV = "STEADYLOOP_UPDATE_STATE"
UPDATE_API_URL = "https://api.github.com/repos/fonexgg/steadyloop/releases/latest"
UPDATE_RELEASE_URL = "https://github.com/fonexgg/steadyloop/releases/tag/"
UPDATE_RESTART_UNIT = "steadyloop-web.service"
UPDATE_CHECK_TTL_MS = 6 * 3_600_000
UPDATE_CHECK_MIN_INTERVAL_MS = 30_000
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_UPDATE_LOCK = threading.Lock()
_UPDATE_CHECKING = {"active": False}
_UPDATE_RECONCILED = {"done": False}


def parse_semver(text):
    if not isinstance(text, str):
        return None
    match = SEMVER_RE.match(text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def format_semver(parts):
    return f"{parts[0]}.{parts[1]}.{parts[2]}"


def update_available_for(current, latest):
    cur = parse_semver(current)
    lat = parse_semver(latest)
    if cur is None or lat is None:
        return False
    return lat > cur


def update_state_path():
    override = os.environ.get(UPDATE_STATE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "steadyloop-web" / "update-state.json"


def _clean_update_job(raw):
    if not isinstance(raw, dict):
        return None
    state = raw.get("state")
    target = parse_semver(raw.get("target")) if isinstance(raw.get("target"), str) else None
    if state not in {"applying", "restarting", "done", "failed"} or target is None:
        return None
    return {
        "state": state,
        "target": format_semver(target),
        "prev_head": raw.get("prev_head") if isinstance(raw.get("prev_head"), str) else "",
        "started_ms": int(raw["started_ms"]) if isinstance(raw.get("started_ms"), (int, float)) and not isinstance(raw.get("started_ms"), bool) else None,
        "finished_ms": int(raw["finished_ms"]) if isinstance(raw.get("finished_ms"), (int, float)) and not isinstance(raw.get("finished_ms"), bool) else None,
        "error": raw.get("error") if isinstance(raw.get("error"), str) else None,
        "success": raw.get("success") if isinstance(raw.get("success"), bool) else None,
    }


def default_update_state():
    return {
        "etag": None,
        "checked_ms": None,
        "latest_version": None,
        "release_url": "",
        "release_title": "",
        "published_ms": None,
        "last_error": None,
        "job": None,
    }


def read_update_state():
    state = default_update_state()
    try:
        raw = json.loads(update_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("etag"), str):
        state["etag"] = raw["etag"]
    for key in ("checked_ms", "published_ms"):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            state[key] = int(value)
    for key in ("release_url", "release_title"):
        if isinstance(raw.get(key), str):
            state[key] = raw[key]
    if isinstance(raw.get("latest_version"), str) and parse_semver(raw["latest_version"]) is not None:
        state["latest_version"] = format_semver(parse_semver(raw["latest_version"]))
    if isinstance(raw.get("last_error"), str):
        state["last_error"] = raw["last_error"]
    state["job"] = _clean_update_job(raw.get("job"))
    return state


def write_update_state(state):
    path = update_state_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
    except OSError:
        pass
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}-{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def github_get_release(url=None, headers=None, timeout=5):
    """Fetch the GitHub release endpoint; returns (status, headers, body bytes)."""
    request = urllib_request.Request(url or UPDATE_API_URL, headers=headers or {})
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            return response.status, {k: v for k, v in response.headers.items()}, response.read()
    except urllib_error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        return exc.code, resp_headers, body
    except (urllib_error.URLError, OSError, TimeoutError) as exc:
        raise RuntimeError(str(exc)) from exc


def _parse_github_date(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _git_ls_remote_latest_tags():
    rc, out, _err = run_git(MASTER_DIR, "ls-remote", "--tags", "origin", timeout=8)
    if rc != 0:
        return []
    versions = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
            continue
        name = parts[1][len("refs/tags/"):]
        if name.endswith("^{}"):
            continue
        version = parse_semver(name)
        if version is not None and version not in versions:
            versions.append(version)
    return sorted(versions)


def _fetch_update_state(state, now):
    updated = copy.deepcopy(state)
    updated["checked_ms"] = now
    headers = {
        "User-Agent": f"SteadyLoop/{master_version()}",
        "Accept": "application/vnd.github+json",
    }
    if isinstance(state.get("etag"), str) and state["etag"]:
        headers["If-None-Match"] = state["etag"]
    try:
        status, resp_headers, body = github_get_release(UPDATE_API_URL, headers, 5)
        if status == 304:
            updated["last_error"] = None
            return updated
        if status != 200:
            raise RuntimeError(f"GitHub API returned {status}")
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError("GitHub API returned a non-object payload")
        tag_version = parse_semver(payload.get("tag_name"))
        if tag_version is None:
            raise RuntimeError("latest GitHub Release tag is not a plain semantic version")
        canonical = format_semver(tag_version)
        etag = resp_headers.get("ETag") or resp_headers.get("etag")
        updated["etag"] = etag if isinstance(etag, str) else state.get("etag")
        updated["latest_version"] = canonical
        url = payload.get("html_url")
        updated["release_url"] = url if isinstance(url, str) else ""
        title = payload.get("name")
        updated["release_title"] = title if isinstance(title, str) and title.strip() else f"Release {canonical}"
        updated["published_ms"] = _parse_github_date(payload.get("published_at"))
        updated["last_error"] = None
        return updated
    except Exception as exc:  # noqa: BLE001 - a failed check keeps the last good release
        updated["last_error"] = str(exc) or exc.__class__.__name__
        if updated.get("latest_version") is None:
            try:
                tags = _git_ls_remote_latest_tags()
            except Exception:  # noqa: BLE001
                tags = []
            if tags:
                latest = format_semver(tags[-1])
                updated["latest_version"] = latest
                updated["release_url"] = f"{UPDATE_RELEASE_URL}v{latest}"
                updated["release_title"] = ""
                updated["published_ms"] = None
        return updated


def _store_fetched_update(fetched):
    with _UPDATE_LOCK:
        latest = read_update_state()
        fetched["job"] = latest.get("job")
        write_update_state(fetched)


def check_for_update(force=True, now_value=None):
    current_ms = now_ms() if now_value is None else int(now_value)
    with _UPDATE_LOCK:
        state = read_update_state()
        if not force and state["checked_ms"] is not None and current_ms - state["checked_ms"] < UPDATE_CHECK_MIN_INTERVAL_MS:
            return state
        if _UPDATE_CHECKING["active"]:
            return state
        _UPDATE_CHECKING["active"] = True
    try:
        fetched = _fetch_update_state(state, current_ms)
    finally:
        with _UPDATE_LOCK:
            _UPDATE_CHECKING["active"] = False
    _store_fetched_update(fetched)
    return fetched


def _background_update_check():
    try:
        state = read_update_state()
        fetched = _fetch_update_state(state, now_ms())
        _store_fetched_update(fetched)
    finally:
        with _UPDATE_LOCK:
            _UPDATE_CHECKING["active"] = False


def start_background_update_check():
    with _UPDATE_LOCK:
        if _UPDATE_CHECKING["active"]:
            return False
        _UPDATE_CHECKING["active"] = True
    thread = threading.Thread(target=_background_update_check, daemon=True, name="steadyloop-update-check")
    thread.start()
    return True


def reconcile_update_job(force=False):
    with _UPDATE_LOCK:
        if _UPDATE_RECONCILED["done"] and not force:
            return
        _UPDATE_RECONCILED["done"] = True
        state = read_update_state()
        job = state.get("job")
        if not isinstance(job, dict) or job.get("state") != "restarting":
            return
        current = master_version()
        if current == job.get("target"):
            job["state"] = "done"
            job["success"] = True
            job["error"] = None
        else:
            job["state"] = "failed"
            job["success"] = False
            job["error"] = f"restart did not load v{job.get('target')} (running v{current})"
        job["finished_ms"] = now_ms()
        state["job"] = job
        write_update_state(state)


def active_update_projects(scan_roots=None):
    projects = discover_projects(scan_roots)
    active = []
    for project_id in sorted(projects):
        if read_active_controller(Path(projects[project_id]["loop_dir"])):
            active.append(project_id)
    return active


def update_status(scan_roots=None):
    reconcile_update_job()
    with _UPDATE_LOCK:
        state = read_update_state()
        checking = bool(_UPDATE_CHECKING["active"])
    now = now_ms()
    job = state.get("job")
    job_state = job.get("state") if isinstance(job, dict) else None
    busy = job_state in {"applying", "restarting"}
    if not busy and not checking:
        checked = state.get("checked_ms")
        if checked is None or now - checked >= UPDATE_CHECK_TTL_MS:
            start_background_update_check()
            with _UPDATE_LOCK:
                checking = bool(_UPDATE_CHECKING["active"])
    current = master_version()
    latest = state.get("latest_version")
    available = update_available_for(current, latest)
    active = active_update_projects(scan_roots)
    if job_state in {"applying", "restarting"}:
        state_name = job_state
    elif checking:
        state_name = "checking"
    else:
        state_name = "idle"
    blocked_reason = None
    if available and active:
        blocked_reason = f"stop active controllers before updating: {', '.join(active)}"
    return {
        "current_version": current,
        "latest_version": latest,
        "update_available": available,
        "release_url": state.get("release_url") or "",
        "release_title": state.get("release_title") or "",
        "published_ms": state.get("published_ms"),
        "checked_ms": state.get("checked_ms"),
        "error": state.get("last_error"),
        "checking": checking,
        "state": state_name,
        "job": job,
        "blocked_reason": blocked_reason,
        "active_projects": active,
    }


def _chmod_writable(root):
    root = Path(root)
    try:
        os.chmod(root, os.stat(root).st_mode | 0o200)
    except OSError:
        pass
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in dirs:
            try:
                path = Path(cur) / name
                os.chmod(path, path.stat().st_mode | 0o200)
            except OSError:
                pass
        for name in files:
            try:
                path = Path(cur) / name
                os.chmod(path, path.stat().st_mode | 0o200)
            except OSError:
                pass


def _git_env():
    env = subproc_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_fetch_tags(master_dir):
    try:
        res = subprocess.run(
            ["git", "fetch", "--tags", "origin"],
            cwd=str(master_dir), capture_output=True, text=True, timeout=30, env=_git_env(),
        )
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "git fetch --tags origin timed out after 30s"
    except OSError as exc:
        return 1, "", str(exc)


def _find_release_tag(master_dir, target):
    rc, out, _err = run_git(master_dir, "tag", "--list")
    if rc != 0:
        return None
    wanted = parse_semver(target)
    matches = [name.strip() for name in out.splitlines() if parse_semver(name.strip()) == wanted]
    for preferred in (f"v{format_semver(wanted)}", format_semver(wanted)):
        if preferred in matches:
            return preferred
    return matches[0] if matches else None


def _start_update_worker(fn, *args):
    thread = threading.Thread(target=fn, args=args, daemon=True, name="steadyloop-update-apply")
    thread.start()
    return thread


def _restart_web_service():
    subprocess.Popen(
        ["systemctl", "--user", "restart", UPDATE_RESTART_UNIT],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=subproc_env(),
    )


def _set_update_job(**fields):
    with _UPDATE_LOCK:
        state = read_update_state()
        job = state.get("job")
        if not isinstance(job, dict):
            job = {}
        job.update(fields)
        state["job"] = job
        write_update_state(state)
        return job


def _reseal_master(master_dir):
    master_path = Path(master_dir)
    lock_path = master_path / distribution.SEAL
    record = json.loads(lock_path.read_text(encoding="utf-8"))
    files = sorted(record["files"].keys())
    distribution.verify_template(master_path)  # tag content must match the lock it shipped
    distribution.seal(master_path, files)
    return distribution.verify_template(master_path)


def _run_update_job(target, tag, prev_head):
    master = MASTER_DIR
    try:
        _chmod_writable(master)
        rc, out, err = run_git(master, "checkout", "--detach", f"refs/tags/{tag}")
        if rc != 0:
            raise RuntimeError(f"git checkout {tag} failed: {err or out}")
        _reseal_master(master)
        try:
            res = subprocess.run(
                [sys.executable, "-B", "run.py", "version", "--json"],
                cwd=str(master), capture_output=True, text=True, timeout=60, env=subproc_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("run.py version --json timed out") from exc
        if res.returncode != 0:
            raise RuntimeError(f"run.py version failed: {(res.stderr or res.stdout).strip()}")
        text = (res.stdout or "").strip()
        try:
            payload = json.loads(text if text else "{}")
        except ValueError as exc:
            raise RuntimeError("run.py version --json returned invalid JSON") from exc
        if not isinstance(payload, dict) or str(payload.get("version")) != target:
            reported = payload.get("version") if isinstance(payload, dict) else None
            raise RuntimeError(f"checked out tree reports version {reported}, expected {target}")
        if payload.get("modified_files") != []:
            raise RuntimeError("checked out tree does not match its sealed file list")
    except Exception as exc:  # noqa: BLE001 - rollback and record the failure
        error = str(exc) or exc.__class__.__name__
        try:
            _chmod_writable(master)
            rc, _out, _err = run_git(master, "checkout", "--detach", prev_head)
            if rc == 0:
                _reseal_master(master)
        except Exception:  # noqa: BLE001 - keep the original failure as the recorded error
            pass
        _set_update_job(state="failed", success=False, error=error, finished_ms=now_ms())
        return
    _set_update_job(state="restarting", error=None)
    try:
        _restart_web_service()
    except Exception as exc:  # noqa: BLE001
        _set_update_job(state="failed", success=False, error=f"service restart failed: {exc}", finished_ms=now_ms())


def apply_update(body, scan_roots=None):
    target_parts = parse_semver(body.get("version"))
    if target_parts is None:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "version must be a plain semantic version"}
    target = format_semver(target_parts)
    state = read_update_state()
    job = state.get("job")
    if isinstance(job, dict) and job.get("state") in {"applying", "restarting"}:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "an update is already in progress", "job": job}
    if state.get("latest_version") is None:
        check_for_update(force=True)
        state = read_update_state()
    current = master_version()
    latest = state.get("latest_version")
    if not update_available_for(current, latest) or parse_semver(latest) != target_parts:
        return HTTPStatus.CONFLICT, {"ok": False, "error": f"no update available to v{target}"}
    if parse_semver(current) == target_parts:
        return HTTPStatus.CONFLICT, {"ok": False, "error": f"master is already at v{target}"}
    active = active_update_projects(scan_roots)
    if active:
        reason = f"stop active controllers before updating: {', '.join(active)}"
        return HTTPStatus.CONFLICT, {
            "ok": False,
            "error": reason,
            "blocked_reason": reason,
            "active_projects": active,
        }

    master = MASTER_DIR
    rc, out, _err = run_git(master, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or out.strip() != "true":
        return HTTPStatus.CONFLICT, {"ok": False, "error": "master is not a git work tree; update it manually"}
    rc, top, _err = run_git(master, "rev-parse", "--show-toplevel")
    if rc != 0 or Path(top.strip()).resolve() != Path(master).resolve():
        return HTTPStatus.CONFLICT, {"ok": False, "error": "master is not a repository root; update it manually"}
    rc, origin, _err = run_git(master, "remote", "get-url", "origin")
    if rc != 0 or not origin.strip():
        return HTTPStatus.CONFLICT, {"ok": False, "error": "master has no git origin remote; update it manually"}
    rc, porcelain, err = run_git(master, "status", "--porcelain")
    if rc != 0:
        return HTTPStatus.CONFLICT, {"ok": False, "error": f"git status failed: {err or porcelain}"}
    if porcelain.strip():
        return HTTPStatus.CONFLICT, {"ok": False, "error": "master working tree has uncommitted changes; commit or clean them before updating"}
    rc, head, err = run_git(master, "rev-parse", "HEAD")
    if rc != 0 or not HEX_SHA_RE.match(head.strip()):
        return HTTPStatus.CONFLICT, {"ok": False, "error": f"could not read master HEAD: {err or head}"}
    prev_head = head.strip()
    rc, out, err = _git_fetch_tags(master)
    if rc != 0:
        return HTTPStatus.CONFLICT, {"ok": False, "error": f"git fetch --tags origin failed: {err or out}"}
    tag = _find_release_tag(master, target)
    if not tag:
        return HTTPStatus.CONFLICT, {"ok": False, "error": f"release tag v{target} was not found on origin"}
    job = {
        "state": "applying",
        "target": target,
        "prev_head": prev_head,
        "started_ms": now_ms(),
        "finished_ms": None,
        "error": None,
        "success": None,
    }
    with _UPDATE_LOCK:
        latest_state = read_update_state()
        latest_state["job"] = job
        write_update_state(latest_state)
    _start_update_worker(_run_update_job, target, tag, prev_head)
    return HTTPStatus.ACCEPTED, {"ok": True, "job": job}


def read_service_status(proj):
    svc = _match_service_for_project(proj["id"], proj["name"])
    if not svc:
        return None
    st = svc.get("status") or {}
    stype = st.get("type")
    info = None
    if stype in {"systemd-user", "systemd-system"} and st.get("unit"):
        info = _probe_systemd_unit(stype, st["unit"])
    elif stype == "docker" and st.get("container"):
        info = _probe_docker_container(st["container"])
    if info is None:
        info = {
            "unit": st.get("unit") or st.get("container") or "",
            "scope": stype or "unknown",
            "active_state": "unknown",
            "sub_state": "",
            "started_ms": None,
        }
    info.update({
        "title": svc.get("title"),
        "url": svc.get("url"),
        "service_id": svc.get("id"),
        "status_type": stype,
        "actions": svc.get("actions") or [],
        "actions_supported": True,
    })
    return info


def control_service(proj, action):
    if action not in {"restart", "start", "stop"}:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"unsupported service action: {action}"}
    svc = _match_service_for_project(proj["id"], proj["name"])
    if not svc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "No service in services.json matches this project."}
    st = svc.get("status") or {}
    stype = st.get("type")
    timeout = 45
    if stype == "systemd-user" and st.get("unit"):
        cmd = ["systemctl", "--user", action, st["unit"]]
        timeout = 35
    elif stype == "systemd-system" and st.get("unit"):
        cmd = ["sudo", "-n", "systemctl", action, st["unit"]]
        timeout = 35
    elif stype == "docker" and st.get("container"):
        cmd = ["docker", action, st["container"]]
    else:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "error": f"Service status type '{stype}' cannot be controlled from the Cockpit.",
        }
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=subproc_env())
    except subprocess.TimeoutExpired:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Service {action} timed out after {timeout}s"}
    except OSError as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
    out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    if res.returncode != 0:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "error": out or f"Service {action} failed (exit {res.returncode})",
            "command": cmd,
        }
    invalidate_caches()
    updated = read_service_status(proj)
    return HTTPStatus.OK, {
        "ok": True,
        "action": action,
        "output": out,
        "message": f"Service {action} succeeded.",
        "service": updated,
    }


_CLI_HELP_CACHE = {}


def _cli_supports_flag(loop_dir, verb, flag):
    run_py = Path(loop_dir) / "run.py"
    try:
        mtime = run_py.stat().st_mtime_ns
    except OSError:
        mtime = None
    key = (str(Path(loop_dir).resolve()), verb, mtime)
    cached = _CLI_HELP_CACHE.get(key)
    if cached is None:
        _rc, out, err = run_loop_cli(loop_dir, verb, "--help", timeout=10)
        cached = (out or "") + "\n" + (err or "")
        if len(_CLI_HELP_CACHE) > 64:
            _CLI_HELP_CACHE.clear()
        _CLI_HELP_CACHE[key] = cached
    return flag in cached


def _cli_supports_command(loop_dir, command, required_flag=None):
    if command not in {"pause", "resume", "stop"}:
        return False
    run_py = Path(loop_dir) / "run.py"
    runner_py = Path(loop_dir) / "runner.py"
    try:
        stamp = (run_py.stat().st_mtime_ns, runner_py.stat().st_mtime_ns)
    except OSError:
        stamp = (None, None)
    key = (str(Path(loop_dir).resolve()), command, stamp, required_flag)
    if key not in _CLI_COMMAND_CACHE:
        rc, out, err = run_loop_cli(loop_dir, command, "--help", timeout=10)
        supported = rc == 0 and (required_flag is None or required_flag in ((out or "") + "\n" + (err or "")))
        if len(_CLI_COMMAND_CACHE) > 64:
            _CLI_COMMAND_CACHE.clear()
        _CLI_COMMAND_CACHE[key] = supported
    return _CLI_COMMAND_CACHE[key]


def upgrade_project(proj):
    loop_dir = Path(proj["loop_dir"])
    if read_active_controller(loop_dir):
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Stop the SteadyLoop controller before upgrading this copy."}
    old_version, _state = read_install_version(loop_dir)
    backup_path = None
    db_path = loop_dir / ".runtime" / "state.sqlite3"
    if db_path.is_file():
        try:
            backup = sqlite_backup_mod.backup_sqlite(
                str(db_path), str(loop_dir / ".runtime" / "backups"),
                tag=f"upgrade-v{old_version}", keep=10,
            )
            backup_path = backup.get("backup_path")
        except Exception as exc:  # noqa: BLE001 - surface any backup failure verbatim
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"SQLite backup before upgrade failed: {exc}"}
    cmd = [
        sys.executable, str(MASTER_DIR / "run.py"), "install",
        str(proj["project_root"]), "--directory", loop_dir.name, "--upgrade",
    ]
    try:
        res = subprocess.run(
            cmd, cwd=str(proj["project_root"]), capture_output=True, text=True, timeout=90, env=subproc_env(),
        )
    except subprocess.TimeoutExpired:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "install --upgrade timed out after 90s", "backup_path": backup_path}
    except OSError as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc), "backup_path": backup_path}
    install_out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    if res.returncode != 0:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "error": install_out or f"install --upgrade failed (exit {res.returncode})",
            "backup_path": backup_path,
        }
    rc_s, out_s, err_s = run_loop_cli(loop_dir, "status", timeout=90)
    if rc_s != 0:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "error": err_s or out_s or f"status failed after upgrade (exit {rc_s})",
            "backup_path": backup_path,
            "install_output": install_out[:4000],
        }
    rc_v, out_v, err_v = run_loop_cli(loop_dir, "version", "--json", timeout=30)
    version_payload = None
    new_version = None
    if rc_v == 0 and out_v:
        try:
            version_payload = json.loads(out_v.splitlines()[-1] if "\n" in out_v else out_v)
        except ValueError:
            version_payload = None
    if isinstance(version_payload, dict) and version_payload.get("version"):
        new_version = str(version_payload["version"])
    if not new_version:
        new_version, _ = read_install_version(loop_dir)
    return HTTPStatus.OK, {
        "ok": True,
        "project_id": proj["id"],
        "old_version": old_version,
        "version": new_version,
        "backup_path": backup_path,
        "install_output": install_out[:4000],
        "status_output": out_s[:4000],
        "version_payload": version_payload,
    }


def _parse_profile_config(path):
    provider = model = reasoning = ""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"provider": "", "model": "", "reasoning_effort": ""}
    in_model = False
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            stripped = line.strip()
            in_model = stripped == "model:" or stripped.startswith("model:")
            continue
        if not in_model:
            continue
        stripped = line.strip()
        if stripped.startswith("provider:"):
            provider = stripped.split(":", 1)[1].strip().strip("\"'")
        elif stripped.startswith("default:"):
            model = stripped.split(":", 1)[1].strip().strip("\"'")
        elif stripped.startswith("reasoning_effort:"):
            reasoning = stripped.split(":", 1)[1].strip().strip("\"'")
    return {"provider": provider, "model": model, "reasoning_effort": reasoning}


def read_worker_profiles():
    hermes_dir = Path.home() / ".hermes"
    profiles = [{"name": "default", **_parse_profile_config(hermes_dir / "config.yaml")}]
    pdir = hermes_dir / "profiles"
    if _safe_is_dir(pdir):
        try:
            children = sorted(p for p in pdir.iterdir() if _safe_is_dir(p) and not p.is_symlink())
        except OSError:
            children = []
        for child in children:
            cfg = child / "config.yaml"
            if _safe_is_file(cfg):
                profiles.append({"name": child.name, **_parse_profile_config(cfg)})
    return profiles


def _suggested_checks(repo):
    checks = []
    pkg = repo / "package.json"
    if _safe_is_file(pkg):
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        scripts = data.get("scripts") if isinstance(data, dict) else None
        if isinstance(scripts, dict):
            for script_name in ("typecheck", "lint", "build", "test"):
                if isinstance(scripts.get(script_name), str) and scripts[script_name].strip():
                    cmd = ["npm", "test"] if script_name == "test" else ["npm", "run", script_name]
                    checks.append({"name": script_name, "command": cmd})
    if _safe_is_file(repo / "Cargo.toml"):
        checks.append({"name": "cargo-test", "command": ["cargo", "test"]})
    if _safe_is_file(repo / "pyproject.toml") or _safe_is_file(repo / "pytest.ini") or _safe_is_dir(repo / "tests"):
        if _safe_is_file(repo / "pyproject.toml") or _safe_is_file(repo / "pytest.ini"):
            checks.append({"name": "pytest", "command": ["python3", "-m", "pytest"]})
    return checks


def _service_summary(svc):
    if not svc:
        return None
    st = svc.get("status") or {}
    return {
        "id": svc.get("id"),
        "title": svc.get("title"),
        "url": svc.get("url"),
        "status": {"type": st.get("type"), "unit": st.get("unit"), "container": st.get("container")},
        "actions": svc.get("actions") or [],
        "health": svc.get("health"),
    }


def read_installable_repos(scan_roots=None):
    roots = scan_roots if scan_roots is not None else default_scan_roots()
    home = Path.home().resolve()
    seen = set()
    candidates = []
    for base in roots:
        base = Path(base)
        if not _safe_is_dir(base):
            continue
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in entries:
            try:
                if not _safe_is_dir(child) or child.is_symlink():
                    continue
                if child.name.startswith(".") or child.name in SCAN_SKIP_DIRS:
                    continue
                resolved = child.resolve()
                if resolved in seen or resolved == home or resolved == MASTER_DIR or MASTER_DIR in resolved.parents:
                    continue
                seen.add(resolved)
                if _project_install_dirs(resolved):
                    continue
                is_git = (resolved / ".git").exists()
                branch = ""
                if is_git:
                    rc_b, out_b, _ = run_git(resolved, "symbolic-ref", "--short", "HEAD")
                    branch = out_b.strip() if rc_b == 0 else ""
                has_marker = any(_safe_is_file(resolved / name) for name in PROJECT_MARKER_FILES)
                if not is_git and not has_marker:
                    continue
                scope = [d for d in SCOPE_DIR_CANDIDATES if _safe_is_dir(resolved / d)]
                slug = re.sub(r"[^a-z0-9._-]+", "-", resolved.name.lower()).strip("-") or "project"
                matched = _service_summary(_match_service_for_project(slug, resolved.name))
                candidates.append({
                    "name": resolved.name,
                    "path": str(resolved),
                    "is_git": is_git,
                    "branch": branch,
                    "suggested_scope": scope,
                    "suggested_checks": _suggested_checks(resolved),
                    "matched_service": matched,
                })
            except OSError:
                continue
    return {"repos": candidates, "profiles": read_worker_profiles(), "server_now": now_ms()}


def _install_step(name, argv, cwd, timeout=120):
    try:
        res = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=subproc_env())
        out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
        return {
            "name": name,
            "command": argv,
            "ok": res.returncode == 0,
            "exit_code": res.returncode,
            "output": out[:8000],
        }
    except subprocess.TimeoutExpired:
        return {"name": name, "command": argv, "ok": False, "exit_code": 124, "output": f"Timed out after {timeout}s"}
    except OSError as exc:
        return {"name": name, "command": argv, "ok": False, "exit_code": 1, "output": str(exc)}


def _validate_argv(value, field):
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x.strip() for x in value):
        raise ValueError(f"{field} must be a non-empty list of strings")
    return [x.strip() for x in value]


def _install_fail(error, steps, failed_step=None):
    payload = {"ok": False, "error": error, "steps": steps}
    if failed_step is not None:
        payload["failed_step"] = failed_step
    return HTTPStatus.BAD_REQUEST, payload


def perform_install(body):
    home = Path.home().resolve()
    try:
        raw_path = body.get("project_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("project_path is required")
        candidate = Path(raw_path.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = home / candidate
        project_path = candidate.resolve()
        if not project_path.is_dir():
            raise ValueError(f"project_path is not an existing directory: {project_path}")
        if project_path == home or home not in project_path.parents:
            raise ValueError("project_path must be a directory strictly inside your home directory")
        hermes_dir = (home / ".hermes").resolve()
        if project_path == hermes_dir or hermes_dir in project_path.parents:
            raise ValueError("project_path cannot be inside ~/.hermes")
        if project_path == MASTER_DIR or MASTER_DIR in project_path.parents:
            raise ValueError("project_path cannot be the SteadyLoop master or inside it")

        directory = str(body.get("directory") or "loop").strip()
        if not INSTALL_DIR_RE.match(directory):
            raise ValueError("directory must match ^[a-z0-9][a-z0-9._-]{0,40}$")
        loop_dir = project_path / directory
        if loop_dir.exists() or loop_dir.is_symlink():
            raise ValueError(f"{loop_dir} already exists; choose another directory name")

        goal = body.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal is required")
        goal = goal.strip()

        scope_raw = body.get("scope")
        if not isinstance(scope_raw, list) or not scope_raw:
            raise ValueError("scope must be a non-empty list of relative paths")
        scope = []
        for entry in scope_raw:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("scope entries must be non-empty strings")
            entry = entry.strip()
            parts = Path(entry).parts
            if entry.startswith("/") or not parts or ".." in parts:
                raise ValueError(f"scope entry must be a relative path without '..': {entry}")
            if entry not in scope:
                scope.append(entry)

        checks_raw = body.get("checks")
        if not isinstance(checks_raw, list) or not checks_raw:
            raise ValueError("checks must be a non-empty list")
        checks = []
        seen_names = set()
        for idx, entry in enumerate(checks_raw, 1):
            if not isinstance(entry, dict):
                raise ValueError(f"checks[{idx}] must be an object with name and command")
            cname = str(entry.get("name") or "").strip()
            if not cname or cname in seen_names:
                raise ValueError(f"checks[{idx}] needs a unique non-empty name")
            seen_names.add(cname)
            cmd = _validate_argv(entry.get("command"), f"checks[{idx}].command")
            checks.append({"name": cname, "command": cmd})

        no_commit = bool(body.get("no_commit", False))
        isolated_worktree = bool(body.get("isolated_worktree", False))
        add_git_exclude = bool(body.get("add_git_exclude", False))

        discovery_round = body.get("discovery_round")
        if discovery_round is not None:
            if not isinstance(discovery_round, dict):
                raise ValueError("discovery_round must be an object with problems and ideas")
            dr = {}
            for key in ("problems", "ideas"):
                val = discovery_round.get(key)
                if val is None:
                    continue
                if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= 10:
                    raise ValueError(f"discovery_round.{key} must be an integer between 0 and 10")
                dr[key] = val
            discovery_round = dr or None

        agent = body.get("agent")
        agent_profile = agent_model = agent_provider = agent_reasoning = None
        agent_max_turns = None
        if agent is not None:
            if not isinstance(agent, dict):
                raise ValueError("agent must be an object")
            agent_profile = str(agent.get("profile") or "").strip() or None
            agent_model = str(agent.get("model") or "").strip() or None
            agent_provider = str(agent.get("provider") or "").strip() or None
            agent_reasoning = str(agent.get("reasoning") or "").strip() or None
            if agent.get("max_turns") is not None:
                mt = agent.get("max_turns")
                if isinstance(mt, bool) or not isinstance(mt, int) or mt <= 0:
                    raise ValueError("agent.max_turns must be a positive integer")
                agent_max_turns = mt
            if (agent_provider or agent_reasoning or agent_max_turns) and not (agent_profile and agent_model):
                raise ValueError("agent.profile and agent.model are required to pin provider, reasoning, or max_turns")

        create_deploy_json = bool(body.get("create_deploy_json", False))
        deploy_body = body.get("deploy") if isinstance(body.get("deploy"), dict) else {}
        deploy_payload = None
        if create_deploy_json:
            restart_cmd = _validate_argv(deploy_body.get("restart_command"), "deploy.restart_command")
            deploy_payload = {
                "name": str(deploy_body.get("name") or f"{project_path.name} live service"),
                "restart": {
                    "name": f"Restart {deploy_body.get('restart_name') or restart_cmd[-1]}",
                    "command": restart_cmd,
                    "timeout_seconds": 45,
                },
            }
            if deploy_body.get("build_command"):
                deploy_payload["build"] = {
                    "name": "Build project assets",
                    "command": _validate_argv(deploy_body.get("build_command"), "deploy.build_command"),
                    "timeout_seconds": 300,
                }
            if deploy_body.get("backup_command"):
                deploy_payload["backup_on_migration"] = {
                    "name": "Back up SQLite database",
                    "command": _validate_argv(deploy_body.get("backup_command"), "deploy.backup_command"),
                    "timeout_seconds": 90,
                }
            mig = deploy_body.get("migration_glob")
            if mig:
                if not isinstance(mig, str):
                    raise ValueError("deploy.migration_glob must be a string")
                deploy_payload["migration_glob"] = mig.strip()
            snaps = deploy_body.get("snapshot_paths") or []
            if snaps:
                if not isinstance(snaps, list) or not all(
                    isinstance(x, str) and x.strip() and not Path(x).is_absolute() and ".." not in Path(x).parts for x in snaps
                ):
                    raise ValueError("deploy.snapshot_paths must be relative paths without '..'")
                deploy_payload["snapshot_paths"] = [x.strip() for x in snaps]
            health_url = str(deploy_body.get("health_url") or "").strip()
            if health_url:
                if not health_url.startswith(("http://", "https://")):
                    raise ValueError("deploy.health_url must be an http(s) URL")
                deploy_payload["health"] = {
                    "url": health_url,
                    "expect_status": [int(x) for x in (deploy_body.get("expect_status") or [200])],
                    "timeout_seconds": 10,
                    "retries": 12,
                    "retry_delay_seconds": 1.5,
                }
    except ValueError as exc:
        return _install_fail(str(exc), [])

    steps = []
    python = sys.executable
    master_run = str(MASTER_DIR / "run.py")
    loop_run = str(loop_dir / "run.py")

    step = _install_step(
        "Install SteadyLoop files",
        [python, master_run, "install", str(project_path), "--directory", directory],
        home, timeout=90,
    )
    steps.append(step)
    if not step["ok"]:
        return _install_fail(step["output"] or "install failed", steps, step)

    setup_argv = [python, loop_run, "setup", "--agent", "hermes"]
    if agent_profile:
        setup_argv += ["--profile", agent_profile]
    for entry in scope:
        setup_argv += ["--scope", entry]
    for check in checks:
        setup_argv += ["--check-json", json.dumps({"name": check["name"], "command": check["command"], "timeout_seconds": 0})]
    setup_argv += ["--goal", goal]
    if no_commit:
        setup_argv.append("--no-commit")
    step = _install_step("Configure scope, checks, and goal", setup_argv, project_path, timeout=90)
    steps.append(step)
    if not step["ok"]:
        return _install_fail(step["output"] or "setup failed", steps, step)

    if discovery_round:
        step = _install_step(
            "Configure discovery round",
            [python, loop_run, "config", "set", "discovery_round", json.dumps(discovery_round)],
            project_path, timeout=45,
        )
        steps.append(step)
        if not step["ok"]:
            return _install_fail(step["output"] or "discovery_round setup failed", steps, step)

    if agent_profile and agent_model:
        for phase in ("discover", "assess", "implement", "verify"):
            argv = [python, loop_run, "agent", "--phase", phase, "--profile", agent_profile, "--model", agent_model]
            if agent_provider:
                argv += ["--provider", agent_provider]
            if agent_reasoning:
                argv += ["--reasoning", agent_reasoning]
            if agent_max_turns:
                argv += ["--max-turns", str(agent_max_turns)]
            step = _install_step(f"Pin {phase} worker", argv, project_path, timeout=45)
            steps.append(step)
            if not step["ok"]:
                return _install_fail(step["output"] or f"agent pin failed for {phase}", steps, step)

    if isolated_worktree:
        step = _install_step("Create isolated worktree", [python, loop_run, "workspace", "create"], project_path, timeout=90)
        steps.append(step)
        if not step["ok"]:
            return _install_fail(step["output"] or "workspace create failed", steps, step)

    if add_git_exclude:
        git_dir = project_path / ".git"
        if git_dir.is_dir():
            exclude_path = git_dir / "info" / "exclude"
            try:
                exclude_path.parent.mkdir(parents=True, exist_ok=True)
                existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
                entry = f"/{directory}/"
                if entry not in existing.splitlines():
                    addition = ("" if existing.endswith("\n") or not existing else "\n") + entry + "\n"
                    exclude_path.write_text(existing + addition, encoding="utf-8")
                    result = {"name": "Add install dir to .git/info/exclude", "command": ["write", str(exclude_path)], "ok": True, "exit_code": 0, "output": f"Added {entry}"}
                else:
                    result = {"name": "Add install dir to .git/info/exclude", "command": ["write", str(exclude_path)], "ok": True, "exit_code": 0, "output": f"{entry} already listed"}
            except OSError as exc:
                result = {"name": "Add install dir to .git/info/exclude", "command": ["write", str(exclude_path)], "ok": False, "exit_code": 1, "output": str(exc)}
            steps.append(result)
            if not result["ok"]:
                return _install_fail(result["output"], steps, result)

    if deploy_payload is not None:
        deploy_path = loop_dir / "deploy.json"
        try:
            deploy_path.write_text(json.dumps(deploy_payload, indent=2) + "\n", encoding="utf-8")
            cfg_check, cfg_err = deploy_engine.load_deploy_config(loop_dir)
            if cfg_check is None:
                deploy_path.unlink(missing_ok=True)
                result = {"name": "Write starter deploy.json", "command": ["write", str(deploy_path)], "ok": False, "exit_code": 1, "output": cfg_err or "deploy.json validation failed"}
            else:
                result = {"name": "Write starter deploy.json", "command": ["write", str(deploy_path)], "ok": True, "exit_code": 0, "output": json.dumps(deploy_payload, indent=2)}
        except OSError as exc:
            result = {"name": "Write starter deploy.json", "command": ["write", str(deploy_path)], "ok": False, "exit_code": 1, "output": str(exc)}
        steps.append(result)
        if not result["ok"]:
            return _install_fail(result["output"], steps, result)

    step = _install_step("Run doctor", [python, loop_run, "doctor"], project_path, timeout=90)
    steps.append(step)
    if not step["ok"]:
        return _install_fail(step["output"] or "doctor failed", steps, step)

    version, _state = read_install_version(loop_dir)
    project_id = re.sub(r"[^a-z0-9._-]+", "-", project_path.name.lower()).strip("-") or "project"
    projects = discover_projects()
    for slug, entry in projects.items():
        if Path(entry["project_root"]).resolve() == project_path:
            project_id = slug
            break
    return HTTPStatus.CREATED, {
        "ok": True,
        "project_id": project_id,
        "version": version,
        "doctor_output": step["output"],
        "steps": steps,
    }


def _graceful_restart_worker(project_id, loop_dir, watch=True, expected_run_id=None):
    def _set(state, message, finished=False):
        with _RESTART_LOCK:
            job = _RESTART_JOBS.setdefault(project_id, {"started_ms": now_ms()})
            job["state"] = state
            job["message"] = message
            if finished:
                job["finished_ms"] = now_ms()

    try:
        receipt = read_active_controller(loop_dir)
        if expected_run_id is not None and (
            not receipt or receipt.get("token") != expected_run_id
        ):
            _set("error", "Controller run changed before restart; no replacement was started.", finished=True)
            return
        if receipt:
            _set("stopping", "Requested graceful stop; waiting for active phase to finish.")
            args = ["stop"]
            if expected_run_id is not None:
                args.extend(["--expect-run-id", expected_run_id])
            rc, out, err = run_loop_cli(loop_dir, *args, timeout=20)
            if rc != 0:
                _set("error", err or out or f"stop failed (exit {rc})", finished=True)
                return
            deadline = time.monotonic() + 300
            while True:
                current = read_active_controller(loop_dir)
                if not current:
                    break
                if expected_run_id is not None and current.get("token") != expected_run_id:
                    _set("error", "Controller run changed during restart; the replacement was left untouched.", finished=True)
                    return
                if time.monotonic() >= deadline:
                    _set("error", "Controller did not exit within 300s; use Stop Now if it is stuck.", finished=True)
                    return
                time.sleep(1.0)
        _set("starting", "Starting controller.")
        args = ["start", "--watch"] if watch else ["start"]
        rc, out, err = run_loop_cli(loop_dir, *args, timeout=30)
        if rc != 0:
            _set("error", err or out or f"start failed (exit {rc})", finished=True)
            return
        first_line = (out.splitlines() or ["Controller started."])[0]
        _set("done", first_line, finished=True)
    except Exception as exc:
        _set("error", f"Restart failed: {exc}", finished=True)


class CockpitHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True
    allow_reuse_address = True


def make_handler(scan_roots=None):
    class SteadyLoopWebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15

        def log_message(self, format, *args):
            sys.stdout.write(f"[steadyloop-web] {self.address_string()} - {format % args}\n")
            sys.stdout.flush()

        def _send_bytes(self, status, body, content_type, *, cache_control="no-store", clear_cache=False, head_only=False):
            self._response_started = True
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", cache_control)
                self.send_header("X-Content-Type-Options", "nosniff")
                if clear_cache:
                    self.send_header("Clear-Site-Data", '"cache"')
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True

        def _send_json(self, status, payload, *, head_only=False):
            body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", cache_control="no-store", head_only=head_only)

        def _dispatch_safe(self, fn, *, head_only=False):
            self._response_started = False
            try:
                fn()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                self.close_connection = True
            except Exception as exc:  # noqa: BLE001 - prevent raw socket drops (502) on unexpected handler errors
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
                self.close_connection = True
                if not getattr(self, "_response_started", False):
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"ok": False, "error": f"Internal server error: {exc}"},
                        head_only=head_only,
                    )

        def _check_origin(self):
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = (self.headers.get("Host") or "").strip().lower()
            netloc = (urlparse(origin).netloc or "").strip().lower()
            return bool(host and netloc == host)

        def _read_json_body(self):
            raw_len = self.headers.get("Content-Length", "0").strip()
            if not raw_len.isdigit():
                raise ValueError("invalid Content-Length")
            length = int(raw_len)
            if length > 262_144:
                raise ValueError("request body too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def _get_project(self, project_id):
            if not SLUG_RE.match(project_id):
                return None
            proj = discover_projects(scan_roots).get(project_id)
            if proj is None:
                proj = discover_projects(scan_roots, force_refresh=True).get(project_id)
            return proj

        def _serve_shell(self, head_only=False):
            html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            stamp = compute_build_stamp()
            html = html.replace("__BUILD_STAMP__", stamp)
            self._send_bytes(
                HTTPStatus.OK,
                html.encode("utf-8"),
                "text/html; charset=utf-8",
                cache_control="no-store",
                clear_cache=True,
                head_only=head_only,
            )

        def _handle_get_or_head(self, head_only=False):
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                self._serve_shell(head_only=head_only)
                return

            if path in _STATIC_ASSETS:
                fname, ctype = _STATIC_ASSETS[path]
                asset_path = WEB_DIR / fname
                if not asset_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "asset not found"}, head_only=head_only)
                    return
                self._send_bytes(
                    HTTPStatus.OK,
                    asset_path.read_bytes(),
                    ctype,
                    cache_control="no-cache",
                    head_only=head_only,
                )
                return

            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "version": master_version(),
                        "build": compute_build_stamp(),
                        "server_now": now_ms(),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/projects":
                projects = discover_projects(scan_roots)
                summaries = [read_project_summary(p) for p in projects.values()]
                # Sort running/stopping/restarting first, then halted, then idle, then name.
                rank = {"running": 0, "stopping": 1, "pausing": 1, "resuming": 1, "restarting": 1,
                        "paused": 2, "error": 2, "halted": 3, "idle": 4, "unconfigured": 5}
                summaries.sort(key=lambda s: (rank.get(s["run_state"], 9), -(s["updated_ms"] or 0), s["name"].lower()))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "master_version": master_version(),
                        "projects": summaries,
                        "server_now": now_ms(),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/install/repos":
                self._send_json(HTTPStatus.OK, read_installable_repos(scan_roots), head_only=head_only)
                return

            if path == "/api/deepseek/peak":
                self._send_json(HTTPStatus.OK, deepseek_guard_status(), head_only=head_only)
                return

            if path == "/api/update/status":
                self._send_json(HTTPStatus.OK, update_status(scan_roots), head_only=head_only)
                return

            parts = [unquote(seg) for seg in path.strip("/").split("/") if seg]
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects":
                proj = self._get_project(parts[2])
                if not proj:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown project"}, head_only=head_only)
                    return
                if len(parts) == 4 and parts[3] == "state":
                    self._send_json(HTTPStatus.OK, read_project_state(proj), head_only=head_only)
                    return
                if len(parts) == 4 and parts[3] == "items":
                    qs = parse_qs(parsed.query)
                    self._send_json(
                        HTTPStatus.OK,
                        read_paginated_items(
                            proj,
                            bucket=qs.get("bucket", ["queue"])[0],
                            page=qs.get("page", ["1"])[0],
                            page_size=qs.get("page_size", ["25"])[0],
                            kind=qs.get("kind", ["all"])[0],
                            status=qs.get("status", ["all"])[0],
                            q=qs.get("q", [""])[0],
                        ),
                        head_only=head_only,
                    )
                    return
                if len(parts) == 4 and parts[3] == "events":
                    qs = parse_qs(parsed.query)
                    self._send_json(
                        HTTPStatus.OK,
                        read_paginated_events(
                            proj,
                            page=qs.get("page", ["1"])[0],
                            page_size=qs.get("page_size", ["50"])[0],
                            kind=qs.get("kind", ["all"])[0],
                            q=qs.get("q", [""])[0],
                        ),
                        head_only=head_only,
                    )
                    return
                if len(parts) == 4 and parts[3] == "coverage":
                    qs = parse_qs(parsed.query)
                    self._send_json(
                        HTTPStatus.OK,
                        read_paginated_coverage(
                            proj,
                            page=qs.get("page", ["1"])[0],
                            page_size=qs.get("page_size", ["25"])[0],
                            q=qs.get("q", [""])[0],
                        ),
                        head_only=head_only,
                    )
                    return
                if len(parts) == 4 and parts[3] == "commits":
                    qs = parse_qs(parsed.query)
                    self._send_json(
                        HTTPStatus.OK,
                        read_paginated_commits(
                            proj,
                            page=qs.get("page", ["1"])[0],
                            page_size=qs.get("page_size", ["25"])[0],
                            q=qs.get("q", [""])[0],
                        ),
                        head_only=head_only,
                    )
                    return
                if len(parts) == 4 and parts[3] == "deploy":
                    self._send_json(HTTPStatus.OK, read_project_deploy(proj), head_only=head_only)
                    return
                if len(parts) == 4 and parts[3] == "logs":
                    qs = parse_qs(parsed.query)
                    self._send_json(
                        HTTPStatus.OK,
                        read_project_logs(
                            proj,
                            max_lines=qs.get("lines", ["500"])[0],
                            source=qs.get("source", [""])[0],
                            file_name=qs.get("file", [""])[0],
                            offset=qs.get("offset", ["0"])[0],
                            q=qs.get("q", [""])[0],
                        ),
                        head_only=head_only,
                    )
                    return
                if len(parts) == 5 and parts[3] == "items":
                    detail = read_item_detail(proj, parts[4])
                    if not detail:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown item"}, head_only=head_only)
                        return
                    self._send_json(HTTPStatus.OK, detail, head_only=head_only)
                    return
                if len(parts) == 5 and parts[3] == "commits":
                    diff = read_commit_diff(proj, parts[4])
                    if not diff:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown commit"}, head_only=head_only)
                        return
                    self._send_json(HTTPStatus.OK, diff, head_only=head_only)
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"}, head_only=head_only)

        def do_GET(self):
            self._dispatch_safe(lambda: self._handle_get_or_head(head_only=False), head_only=False)

        def do_HEAD(self):
            self._dispatch_safe(lambda: self._handle_get_or_head(head_only=True), head_only=True)

        def do_POST(self):
            self._dispatch_safe(self._handle_post_with_invalidation, head_only=False)

        def _handle_post_with_invalidation(self):
            try:
                self._handle_post()
            finally:
                invalidate_caches()

        def _handle_post(self):
            if not self._check_origin():
                self.close_connection = True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross-origin write refused"})
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            parts = [unquote(seg) for seg in urlparse(self.path).path.strip("/").split("/") if seg]
            if len(parts) == 2 and parts[0] == "api" and parts[1] == "install":
                status, payload = perform_install(body)
                self._send_json(status, payload)
                return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "update":
                if parts[2] == "check":
                    force_raw = body.get("force", True)
                    force = force_raw if isinstance(force_raw, bool) else True
                    check_for_update(force=force)
                    self._send_json(HTTPStatus.OK, update_status(scan_roots))
                    return
                if parts[2] == "apply":
                    status, payload = apply_update(body, scan_roots)
                    self._send_json(status, payload)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "deepseek" and parts[2] == "guard":
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "enabled must be true or false"})
                    return
                with _DEEPSEEK_GUARD_LOCK:
                    guard_state = read_deepseek_guard_state()
                    guard_state["enabled"] = enabled
                    write_deepseek_guard_state(guard_state)
                self._send_json(HTTPStatus.OK, deepseek_guard_status())
                return
            if len(parts) < 4 or parts[0] != "api" or parts[1] != "projects":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            proj = self._get_project(parts[2])
            if not proj:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown project"})
                return
            loop_dir = proj["loop_dir"]

            if len(parts) == 4 and parts[3] == "control":
                action = str(body.get("action", "")).strip()
                expected_run_id = body.get("expect_run_id")
                if (
                    action in {"pause", "resume", "stop", "stop_now", "restart"}
                    and expected_run_id is not None
                    and (
                        not isinstance(expected_run_id, str)
                        or not 1 <= len(expected_run_id) <= 128
                    )
                ):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expect_run_id must be a nonempty string of at most 128 characters"})
                    return
                if action == "start":
                    rc, out, err = run_loop_cli(loop_dir, "start", "--watch", timeout=30)
                elif action == "start_once":
                    rc, out, err = run_loop_cli(loop_dir, "start", timeout=30)
                elif action in {"pause", "resume", "stop", "stop_now"}:
                    command = "stop" if action == "stop_now" else action
                    args = [command]
                    if action == "stop_now":
                        args.append("--now")
                    required_flag = "--expect-run-id" if expected_run_id is not None else None
                    needs_probe = action in {"pause", "resume"} or expected_run_id is not None
                    if needs_probe and not _cli_supports_command(loop_dir, command, required_flag):
                        rc, out, err = 1, "", (
                            f"{action} with run identity protection is unsupported; upgrade this project copy"
                            if expected_run_id is not None else
                            f"{action} is unsupported; upgrade this project copy to enable graceful controller pause"
                        )
                    else:
                        if expected_run_id is not None:
                            args.extend(["--expect-run-id", expected_run_id])
                        rc, out, err = run_loop_cli(loop_dir, *args, timeout=20)
                elif action == "restart":
                    if expected_run_id is not None and not _cli_supports_command(loop_dir, "stop", "--expect-run-id"):
                        self._send_json(HTTPStatus.BAD_REQUEST, {
                            "error": "restart with run identity protection is unsupported; upgrade this project copy",
                        })
                        return
                    with _RESTART_LOCK:
                        existing = _RESTART_JOBS.get(proj["id"])
                        if existing and existing.get("state") in {"stopping", "starting"}:
                            self._send_json(HTTPStatus.CONFLICT, {"error": "graceful restart already in progress"})
                            return
                        _RESTART_JOBS[proj["id"]] = {
                            "state": "stopping",
                            "message": "Initiating graceful restart.",
                            "started_ms": now_ms(),
                            "finished_ms": None,
                        }
                    watch = bool(body.get("watch", True))
                    t = threading.Thread(
                        target=_graceful_restart_worker,
                        args=(proj["id"], loop_dir, watch, expected_run_id),
                        daemon=True,
                    )
                    t.start()
                    self._send_json(
                        HTTPStatus.ACCEPTED,
                        {"ok": True, "action": "restart", "message": "Graceful restart started; waiting for active phase to finish."},
                    )
                    return
                elif action == "retry":
                    reason = str(body.get("reason", "")).strip()
                    if not reason:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provide a concrete reason to clear the blocker"})
                        return
                    rc, out, err = run_loop_cli(loop_dir, "retry", "--reason", reason, timeout=20)
                    if rc == 0 and body.get("auto_start"):
                        rc2, out2, err2 = run_loop_cli(loop_dir, "start", "--watch", timeout=30)
                        if rc2 != 0:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err2 or out2, "retry_output": out})
                            return
                        out = (out + "\n" + out2).strip()
                elif action == "abandon":
                    reason = str(body.get("reason", "")).strip()
                    if not reason:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provide a concrete reason to abandon the checkpoint"})
                        return
                    rc, out, err = run_loop_cli(loop_dir, "abandon", "--reason", reason, timeout=20)
                elif action in {"reconcile_preview", "reconcile_apply"}:
                    reason = str(body.get("reason", "")).strip()
                    if not reason:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provide a concrete reason for reconciliation"})
                        return
                    if action == "reconcile_preview":
                        rc, out, err = run_loop_cli(loop_dir, "reconcile", "--reason", reason, timeout=45)
                        if rc == 0:
                            preview = _parse_cli_json_object(out)
                            self._send_json(HTTPStatus.OK, {
                                "ok": True,
                                "action": action,
                                "output": out,
                                "preview": preview,
                                "head": (preview or {}).get("head", ""),
                            })
                            return
                    else:
                        expect_head = str(body.get("expect_head", "")).strip()
                        if not HEX_SHA_RE.match(expect_head):
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "reconcile_apply requires a valid expect_head SHA from the preview"})
                            return
                        rc, out, err = run_loop_cli(
                            loop_dir, "reconcile", "--reason", reason, "--apply", "--expect-head", expect_head, timeout=60,
                        )
                        if rc == 0:
                            self._send_json(HTTPStatus.OK, {"ok": True, "action": action, "output": out})
                            return
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"unsupported control action: {action}"})
                    return

                if rc != 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or out or f"command failed ({rc})"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "action": action, "output": out})
                return

            if len(parts) == 4 and parts[3] == "deploy":
                action = str(body.get("action", "ship")).strip()
                if action == "ship":
                    mode = str(body.get("mode", "auto")).strip()
                    status_code, payload = deploy_engine.start_deploy(
                        proj,
                        preflight_fn=read_project_deploy,
                        read_active_fn=read_active_controller,
                        run_loop_cli_fn=run_loop_cli,
                        mode=mode,
                    )
                    self._send_json(status_code, payload)
                    return
                if action == "cancel":
                    ok, msg = deploy_engine.cancel_deploy(proj["id"])
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg, "error": None if ok else msg})
                    return
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"unsupported deploy action: {action}"})
                return

            if len(parts) == 4 and parts[3] == "workspace":
                action = str(body.get("action", "")).strip()
                if action == "create":
                    if read_active_controller(loop_dir):
                        self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "stop the controller before creating an isolated worktree"})
                        return
                    rc, out, err = run_loop_cli(loop_dir, "workspace", "create", timeout=90)
                elif action == "sync":
                    rc, out, err = run_loop_cli(loop_dir, "workspace", "sync", timeout=45)
                elif action == "integrate":
                    expect_head = str(body.get("expect_head", "")).strip()
                    if not HEX_SHA_RE.match(expect_head):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "integrate requires a valid expect_head SHA"})
                        return
                    rc, out, err = run_loop_cli(loop_dir, "workspace", "integrate", "--expect-head", expect_head, timeout=45)
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"unsupported workspace action: {action}"})
                    return
                if rc != 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or out or f"workspace {action} failed ({rc})"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "action": action, "output": out})
                return

            if len(parts) == 4 and parts[3] == "service":
                action = str(body.get("action", "")).strip()
                status_code, payload = control_service(proj, action)
                self._send_json(status_code, payload)
                return

            if len(parts) == 4 and parts[3] == "upgrade":
                status_code, payload = upgrade_project(proj)
                self._send_json(status_code, payload)
                return

            if len(parts) == 4 and parts[3] == "doctor":
                rc, out, err = run_loop_cli(loop_dir, "doctor", timeout=90)
                combined = (out + ("\n" + err if err else "")).strip()
                self._send_json(
                    HTTPStatus.OK if rc == 0 else HTTPStatus.BAD_REQUEST,
                    {"ok": rc == 0, "output": combined, "error": None if rc == 0 else (combined or f"doctor failed ({rc})")},
                )
                return

            if len(parts) == 4 and parts[3] == "items":
                kind = str(body.get("kind", "")).strip()
                if kind not in {"problem", "idea"}:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "kind must be problem or idea"})
                    return
                title = str(body.get("title", "")).strip()
                area = str(body.get("area", "")).strip()
                evidence = str(body.get("evidence", "")).strip()
                acceptance = str(body.get("acceptance", "")).strip()
                priority = str(body.get("priority", "p1")).strip()
                impact = str(body.get("impact", "medium")).strip()
                effort = str(body.get("effort", "medium")).strip()
                if not all((title, area, evidence, acceptance)):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "title, area, evidence, and acceptance are required"})
                    return
                cli_args = [
                    "add", kind,
                    "--title", title,
                    "--area", area,
                    "--evidence", evidence,
                    "--acceptance", acceptance,
                    "--priority", priority,
                ]
                # Older copies (pre-3.0) do not accept impact/effort; probe the installed CLI once.
                if _cli_supports_flag(loop_dir, "add", "--impact"):
                    cli_args += ["--impact", impact]
                if _cli_supports_flag(loop_dir, "add", "--effort"):
                    cli_args += ["--effort", effort]
                if body.get("key"):
                    cli_args += ["--key", str(body["key"]).strip()]
                rc, out, err = run_loop_cli(loop_dir, *cli_args, timeout=20)
                if rc != 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or out})
                    return
                self._send_json(HTTPStatus.CREATED, {"ok": True, "label": out.strip()})
                return

            if len(parts) == 6 and parts[3] == "items" and parts[5] == "action":
                label = parts[4]
                if not ITEM_LABEL_RE.match(label):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid item label"})
                    return
                action = str(body.get("action", "")).strip()
                if action == "reopen":
                    rc, out, err = run_loop_cli(loop_dir, "reopen", label, timeout=20)
                elif action in {"dismiss", "defer"}:
                    reason = str(body.get("reason", "")).strip()
                    if not reason:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"{action} requires a reason"})
                        return
                    rc, out, err = run_loop_cli(loop_dir, action, label, "--reason", reason, timeout=20)
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"unsupported item action: {action}"})
                    return
                if rc != 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or out})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "action": action, "output": out})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return SteadyLoopWebHandler


def main():
    parser = argparse.ArgumentParser(description="SteadyLoop Web Cockpit")
    parser.add_argument("--host", default=os.environ.get("STEADYLOOP_WEB_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("STEADYLOOP_WEB_PORT", str(DEFAULT_PORT))))
    args = parser.parse_args()
    server = CockpitHTTPServer((args.host, args.port), make_handler())
    reconcile_update_job()
    start_deepseek_guard_thread()
    stamp = compute_build_stamp()
    print(f"SteadyLoop Web Cockpit {master_version()} (build {stamp}) listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
