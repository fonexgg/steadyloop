#!/usr/bin/env python3
"""Declarative, verified Ship-to-live deploy pipeline for SteadyLoop Cockpit."""

import fcntl
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
from urllib.parse import urljoin, urlparse
import urllib.request
import uuid


MASTER_DIR = Path(__file__).resolve().parent.parent
if str(MASTER_DIR) not in sys.path:
    sys.path.insert(0, str(MASTER_DIR))

import workspace as sl_workspace  # noqa: E402


HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
MIGRATION_NUM_RE = re.compile(r"^(\d+)[_-]")
ASSET_REF_RE = re.compile(
    r"""(?:src|href)=["']((?:\./|/)(?:assets|_app|_next|static)/[^"'?#\s]+)["']"""
)

_DEPLOY_LOCK = threading.Lock()
_DEPLOY_JOBS = {}
_DEPLOY_CANCEL = {}
_RECEIPT_CACHE_LOCK = threading.Lock()
_RECEIPT_CACHE = {}

_RECEIPT_PROBE_CODE = r"""
import json, sys
from pathlib import Path
loop_dir = Path(sys.argv[1]).resolve()
recorded_policy = json.loads(sys.argv[2])
expected_source = sys.argv[3]
check_source = sys.argv[4] == "1"
sys.path.insert(0, str(loop_dir))
import state, workspace
cfg = state.Config(str(loop_dir / "config.json"))
if hasattr(workspace, "policy_signature"):
    cur_pol = workspace.policy_signature(cfg)
else:
    import runner
    store = state.Store(cfg)
    try:
        cur_pol = runner.Controller(cfg, store).policy_signature()
    finally:
        store.close()
mismatches = []
if cur_pol:
    if not isinstance(recorded_policy, dict):
        mismatches = ["policy missing"]
    else:
        for k, v in cur_pol.items():
            if recorded_policy.get(k) != v:
                mismatches.append("config policy" if k == "__policy__" else Path(k).name)
source_ok = True
if check_source:
    cur_src = state.digest(state.snapshot(cfg))
    source_ok = (expected_source == cur_src)
print(json.dumps({"ok": (not mismatches and source_ok), "policy_mismatches": sorted(mismatches), "source_ok": source_ok}))
"""


def _loop_fingerprint(loop_dir):
    parts = []
    for name in ("config.json", "goal.md", "prompts.md", "runner.py", "state.py", "protocol.py", "agents.py", "workspace.py", "VERSION"):
        p = Path(loop_dir) / name
        try:
            st = p.stat()
            parts.append((name, st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append((name, None, None))
    return tuple(parts)


def verify_workspace_receipt(proj, ws_verified, base_sha, head, origin_head, pending_review_id, active_root, worktree_dirty=False, force_refresh=False):
    """Verify isolated worktree receipt against HEAD, origin base, policy signature, and source digest."""
    if not isinstance(ws_verified, dict):
        return False, head, "No verified checks-and-review receipt for unintegrated commits yet."
    receipt_rev = str(ws_verified.get("revision") or "")
    receipt_base = str(ws_verified.get("base") or "")
    if not HEX_SHA_RE.match(receipt_rev):
        return False, head, "Verification receipt has an invalid revision SHA."
    if receipt_base != base_sha:
        return False, head, "Verification receipt base does not match current target branch HEAD."
    if origin_head != base_sha:
        # Origin may fast-forward along verified worker history; accept the receipt when the old
        # base is an ancestor of the new origin HEAD and origin HEAD sits on the verified history.
        rc_b1, _, _ = _run_git(active_root, "merge-base", "--is-ancestor", base_sha, origin_head)
        rc_b2, _, _ = _run_git(active_root, "merge-base", "--is-ancestor", origin_head, receipt_rev)
        if rc_b1 != 0 or rc_b2 != 0:
            return False, head, "Verification receipt base does not match current target branch HEAD."
    if pending_review_id:
        return False, head, "Combined operator + worker tree has a pending verification review."
    rc_anc1, _, _ = _run_git(active_root, "merge-base", "--is-ancestor", origin_head, receipt_rev)
    rc_anc2, _, _ = _run_git(active_root, "merge-base", "--is-ancestor", receipt_rev, head)
    if rc_anc1 != 0 or rc_anc2 != 0:
        return False, head, "Verification receipt revision is not between target HEAD and worktree HEAD."

    check_source = (receipt_rev == head)
    if check_source and worktree_dirty:
        return False, head, "Worktree has uncommitted changes; commit or discard them before integrating."

    rec_policy = ws_verified.get("policy")
    rec_source = str(ws_verified.get("source") or "")
    loop_dir = Path(proj["loop_dir"])
    cache_key = (
        proj["id"],
        receipt_rev,
        rec_source,
        json.dumps(rec_policy, sort_keys=True) if isinstance(rec_policy, dict) else "",
        head,
        check_source,
        _loop_fingerprint(loop_dir),
    )

    cached = None
    if not force_refresh:
        with _RECEIPT_CACHE_LOCK:
            cached = _RECEIPT_CACHE.get(cache_key)
    if cached is not None:
        ok, reason = cached
        return ok, (receipt_rev if ok else head), reason

    try:
        res = subprocess.run(
            [
                sys.executable, "-B", "-c", _RECEIPT_PROBE_CODE,
                str(loop_dir),
                json.dumps(rec_policy if isinstance(rec_policy, dict) else {}),
                rec_source,
                "1" if check_source else "0",
            ],
            capture_output=True,
            text=True,
            timeout=25,
            env=_subproc_env(),
        )
        if res.returncode != 0:
            reason = f"Could not verify receipt against installed loop: {(res.stderr or res.stdout).strip()[:240]}"
            return False, head, reason
        payload = json.loads(res.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return False, head, f"Could not verify receipt: {exc}"

    if payload.get("ok"):
        result = (True, "")
    elif payload.get("policy_mismatches"):
        changed = ", ".join(payload["policy_mismatches"][:5])
        result = (False, f"Verification receipt policy mismatch (changed: {changed}); run verification first.")
    elif not payload.get("source_ok", True):
        result = (False, "Verification receipt source hash does not match worktree; run verification first.")
    else:
        result = (False, "Verification receipt is stale; run verification first.")

    with _RECEIPT_CACHE_LOCK:
        if len(_RECEIPT_CACHE) > 64:
            _RECEIPT_CACHE.clear()
        _RECEIPT_CACHE[cache_key] = result
    return result[0], (receipt_rev if result[0] else head), result[1]


def _now_ms():
    return int(time.time() * 1000)


def _subproc_env():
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


def _run_git(cwd, *args, timeout=20):
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_subproc_env(),
        )
        return res.returncode, res.stdout, res.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _validate_command_spec(spec, field_name):
    if not isinstance(spec, dict):
        raise ValueError(f"deploy.json: '{field_name}' must be an object")
    cmd = spec.get("command")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) and x for x in cmd):
        raise ValueError(f"deploy.json: '{field_name}.command' must be a non-empty list of strings")
    timeout = spec.get("timeout_seconds", 120)
    if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > 1800:
        raise ValueError(f"deploy.json: '{field_name}.timeout_seconds' must be between 1 and 1800")
    return {
        "name": str(spec.get("name") or field_name),
        "command": list(cmd),
        "cwd": str(spec["cwd"]) if spec.get("cwd") else None,
        "timeout_seconds": float(timeout),
    }


def load_deploy_config(loop_dir):
    cfg_path = Path(loop_dir) / "deploy.json"
    if not cfg_path.is_file():
        return None, None
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"Failed to parse deploy.json: {exc}"
    if not isinstance(raw, dict):
        return None, "deploy.json root must be a JSON object"
    try:
        pre_checks = [_validate_command_spec(c, f"pre_checks[{i}]") for i, c in enumerate(raw.get("pre_checks") or [])]
        post_checks = [_validate_command_spec(c, f"post_checks[{i}]") for i, c in enumerate(raw.get("post_checks") or [])]
        backup = _validate_command_spec(raw["backup_on_migration"], "backup_on_migration") if raw.get("backup_on_migration") else None
        build = _validate_command_spec(raw["build"], "build") if raw.get("build") else None
        restart = _validate_command_spec(raw["restart"], "restart") if raw.get("restart") else None

        mig_raw = raw.get("migration_glob")
        if mig_raw is None:
            migration_globs = []
        elif isinstance(mig_raw, str) and mig_raw.strip():
            migration_globs = [mig_raw.strip()]
        elif isinstance(mig_raw, list) and all(isinstance(x, str) and x.strip() for x in mig_raw):
            migration_globs = [x.strip() for x in mig_raw]
        else:
            raise ValueError("deploy.json: 'migration_glob' must be a string or list of strings")

        snap_raw = raw.get("snapshot_paths") or []
        if not isinstance(snap_raw, list) or not all(isinstance(x, str) and x.strip() and not Path(x).is_absolute() and ".." not in Path(x).parts for x in snap_raw):
            raise ValueError("deploy.json: 'snapshot_paths' must be relative paths without '..'")

        artifact_raw = raw.get("build_artifact_paths") or []
        if not isinstance(artifact_raw, list) or not all(
            isinstance(x, str) and x.strip() and ".." not in Path(x).parts for x in artifact_raw
        ):
            raise ValueError("deploy.json: 'build_artifact_paths' must be a list of paths without '..'")

        health = None
        if raw.get("health"):
            h = raw["health"]
            if not isinstance(h, dict) or not isinstance(h.get("url"), str) or not h["url"].startswith(("http://", "https://")):
                raise ValueError("deploy.json: 'health.url' must be an http(s) URL")
            health = {
                "url": h["url"],
                "expect_status": [int(x) for x in (h.get("expect_status") or [200])],
                "timeout_seconds": float(h.get("timeout_seconds", 10)),
                "retries": max(1, min(60, int(h.get("retries", 12)))),
                "retry_delay_seconds": max(0.2, min(15.0, float(h.get("retry_delay_seconds", 1.5)))),
                "expect_json": dict(h.get("expect_json") or {}),
                "verify_migrations_dir": str(h["verify_migrations_dir"]) if h.get("verify_migrations_dir") else None,
                "schema_version_field": str(h.get("schema_version_field") or "schema_version"),
                "verify_web_index_url": str(h["verify_web_index_url"]) if h.get("verify_web_index_url") else None,
                "insecure_tls": bool(h.get("insecure_tls", False)),
            }

        return {
            "name": str(raw.get("name") or Path(loop_dir).parent.name),
            "pre_checks": pre_checks,
            "migration_globs": migration_globs,
            "always_backup": bool(raw.get("always_backup", False)),
            "backup_on_migration": backup,
            "snapshot_paths": [x.strip() for x in snap_raw],
            "build_artifact_paths": [x.strip() for x in artifact_raw],
            "build": build,
            "restart": restart,
            "health": health,
            "post_checks": post_checks,
        }, None
    except ValueError as exc:
        return None, str(exc)


def _classify_origin_dirt(origin_root, from_head, to_head):
    rc, raw, _ = _run_git(origin_root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if rc != 0:
        return [{"xy": "!!", "path": "git status failed"}], []
    if not raw:
        return [], []
    tracked, untracked = sl_workspace._parse_porcelain_z(raw)
    blocking = [{"xy": "M", "path": p, "reason": "tracked modification"} for p in tracked]
    benign = []
    if untracked:
        incoming = []
        if from_head and to_head and from_head != to_head:
            rc_d, diff_raw, _ = _run_git(origin_root, "diff", "--name-only", "-z", from_head, to_head)
            if rc_d == 0:
                incoming = [p for p in diff_raw.split("\0") if p]
        for u in untracked:
            if any(sl_workspace._paths_collide(u, inc) for inc in incoming):
                blocking.append({"xy": "??", "path": u, "reason": "collides with incoming commit"})
            else:
                benign.append({"xy": "??", "path": u})
    return blocking, benign


def _detect_migrations(repo_root, from_head, to_head, globs):
    if not globs or not from_head or not to_head or from_head == to_head:
        return []
    rc, diff_raw, _ = _run_git(repo_root, "diff", "--name-only", "-z", from_head, to_head)
    if rc != 0:
        return []
    matched = []
    for p in (x for x in diff_raw.split("\0") if x):
        if any(fnmatch.fnmatch(p, g) for g in globs):
            matched.append(p)
    return sorted(matched)


def _list_commits_between(repo_root, from_head, to_head, limit=40):
    if not from_head or not to_head or from_head == to_head:
        return 0, []
    rc_c, out_c, _ = _run_git(repo_root, "rev-list", "--count", f"{from_head}..{to_head}")
    total = int(out_c.strip()) if rc_c == 0 and out_c.strip().isdigit() else 0
    if total == 0:
        return 0, []
    rc_l, out_l, _ = _run_git(
        repo_root, "log", f"-n{limit}", "--format=%H%x1f%h%x1f%ct%x1f%s", f"{from_head}..{to_head}",
    )
    items = []
    if rc_l == 0:
        for line in out_l.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                items.append({
                    "sha": parts[0],
                    "short_sha": parts[1],
                    "timestamp_ms": int(parts[2]) * 1000 if parts[2].isdigit() else None,
                    "subject": parts[3],
                })
    return total, items


def read_deploy_history(loop_dir, limit=20):
    hist_path = Path(loop_dir) / ".runtime" / "deploys.jsonl"
    if not hist_path.is_file():
        return []
    records = []
    try:
        for line in hist_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            # History is a JSONL sequence of objects. Valid JSON scalars/arrays
            # are corrupt rows too, and must not reach rec.get() callers.
            if isinstance(record, dict):
                records.append(record)
    except OSError:
        return []
    records.reverse()
    return records[:limit]


def _append_deploy_history(loop_dir, record):
    runtime = Path(loop_dir) / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    hist_path = runtime / "deploys.jsonl"
    with open(hist_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def get_active_job(project_id):
    with _DEPLOY_LOCK:
        job = _DEPLOY_JOBS.get(project_id)
        if not job:
            return None
        return json.loads(json.dumps(job))


def preflight(proj, git_info, meta, active_controller, force_refresh=False):
    loop_dir = proj["loop_dir"]
    cfg, cfg_err = load_deploy_config(loop_dir)
    active_job = get_active_job(proj["id"])
    history = read_deploy_history(loop_dir, limit=20)

    ws_mode = git_info.get("workspace_mode", "shared")
    origin_root = Path(git_info["origin_root"])
    active_root = Path(git_info["active_root"])
    origin_head = git_info.get("origin_head", "")
    head = git_info.get("head", "")
    base_sha = git_info.get("base", "")
    target_branch = git_info.get("target_branch", "main")
    origin_branch = git_info.get("origin_branch", target_branch)
    behind_origin = int(git_info.get("behind_origin") or 0)
    ahead_of_origin = int(git_info.get("ahead_of_origin") or 0)
    pending_review_id = git_info.get("pending_review_id")
    worktree_dirty = bool(git_info.get("dirty_files"))
    loop_running = bool(active_controller)

    current = meta.get("current") if isinstance(meta.get("current"), dict) else None
    has_active_item = bool(current and current.get("item_id") is not None)
    ws_verified = meta.get("workspace_verified") if isinstance(meta.get("workspace_verified"), dict) else None

    target_sha = head
    verified = False
    receipt_reason = ""
    if ws_mode == "isolated":
        verified, target_sha, receipt_reason = verify_workspace_receipt(
            proj, ws_verified, base_sha, head, origin_head, pending_review_id, active_root,
            worktree_dirty=worktree_dirty, force_refresh=force_refresh,
        )
    else:
        verified = True

    commits_to_ship, ship_commits = _list_commits_between(active_root, origin_head, target_sha) if ws_mode == "isolated" else (0, [])
    origin_blocking = git_info.get("origin_blocking_files")
    origin_benign = git_info.get("origin_benign_untracked")
    if origin_blocking is None or origin_benign is None:
        origin_blocking, origin_benign = _classify_origin_dirt(origin_root, origin_head, target_sha)
    migrations = _detect_migrations(active_root, origin_head, target_sha, cfg["migration_globs"]) if cfg else []

    drift = git_info.get("build_drift") or {}
    commits_since_build = drift.get("commits_since_build") or 0
    commits_since_start = drift.get("commits_since_service_start") or 0
    svc = drift.get("service")
    svc_stopped = bool(svc and svc.get("active_state") != "active")
    needs_build_or_restart = bool(commits_to_ship > 0 or commits_since_build > 0 or commits_since_start > 0 or svc_stopped)

    blockers = []
    if not cfg:
        blockers.append(cfg_err or "No loop/deploy.json configured for this project.")
    if ws_mode == "isolated":
        if origin_branch != target_branch:
            blockers.append(f"Origin checkout is on '{origin_branch}' instead of '{target_branch}'.")
        if behind_origin > 0:
            blockers.append(f"{target_branch} is {behind_origin} commit(s) ahead of worktree; sync and verify first.")
        if pending_review_id:
            blockers.append("Combined operator + worker tree has a pending verification review.")
        if ahead_of_origin > 0 and not verified:
            blockers.append(receipt_reason or "No verified checks-and-review receipt for unintegrated commits yet.")
    if ws_mode == "isolated" and origin_blocking:
        sample = ", ".join(x["path"] for x in origin_blocking[:3])
        blockers.append(f"Origin checkout has blocking uncommitted changes: {sample}")
    shared_checkout_dirty = bool(ws_mode == "shared" and origin_blocking)

    can_clean_integrate = bool(
        ws_mode == "isolated"
        and not loop_running
        and not worktree_dirty
        and not has_active_item
        and verified
        and target_sha == head
        and commits_to_ship > 0
    )

    ship_modes = []
    if cfg and not blockers:
        if ws_mode == "isolated" and commits_to_ship > 0:
            if can_clean_integrate:
                ship_modes.append("integrate_and_deploy")
            else:
                if verified:
                    ship_modes.append("verified_now")
                if loop_running:
                    ship_modes.append("stop_and_ship")
        elif cfg and (needs_build_or_restart or ws_mode == "shared" or commits_to_ship == 0):
            ship_modes.append("rebuild_and_restart")

    job_running = bool(active_job and active_job.get("status") == "running")

    return {
        "configured": bool(cfg),
        "config_error": cfg_err,
        "name": cfg["name"] if cfg else proj["name"],
        "workspace_mode": ws_mode,
        "target_branch": target_branch,
        "origin_branch": origin_branch,
        "origin_head": origin_head,
        "origin_head_short": origin_head[:10],
        "target_sha": target_sha,
        "target_short": target_sha[:10],
        "ahead_of_main": ahead_of_origin,
        "behind_main": behind_origin,
        "commits_to_ship": commits_to_ship,
        "ship_commits": ship_commits,
        "verified": verified,
        "loop_running": loop_running,
        "worktree_dirty": worktree_dirty,
        "has_active_item": has_active_item,
        "can_clean_integrate": can_clean_integrate,
        "origin_blocking_files": origin_blocking,
        "origin_benign_untracked": origin_benign,
        "shared_checkout_dirty": shared_checkout_dirty,
        "migrations_detected": migrations,
        "backup_configured": bool(cfg and cfg.get("backup_on_migration")),
        "will_backup": bool(cfg and cfg.get("backup_on_migration") and (migrations or cfg.get("always_backup"))),
        "needs_build_or_restart": needs_build_or_restart,
        "can_ship_now": bool(cfg and not blockers and not job_running and ship_modes),
        "ship_modes": ship_modes,
        "blockers": blockers,
        "active_job": active_job,
        "history": history,
        "server_now": _now_ms(),
    }


def _subst_tokens(argv, tokens):
    out = []
    for arg in argv:
        val = arg
        for k, v in tokens.items():
            val = val.replace("{" + k + "}", v)
        out.append(val)
    return out


def _snapshot_paths(origin_root, rel_paths, tmp_dir):
    snaps = []
    if not rel_paths:
        return snaps
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for rel in rel_paths:
        src = origin_root / rel
        if not src.exists():
            continue
        dst = tmp_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)
        snaps.append((src, dst, src.is_dir()))
    return snaps


def _restore_snapshots(snaps):
    restored = []
    for src, dst, is_dir in snaps:
        if not dst.exists():
            continue
        if src.exists():
            if src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
        if is_dir:
            shutil.copytree(dst, src, symlinks=True)
        else:
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, src)
        restored.append(str(src))
    return restored


def _highest_migration_number(migrations_dir):
    best = None
    p = Path(migrations_dir)
    if not p.is_dir():
        return None
    for child in p.iterdir():
        if not child.is_file():
            continue
        m = MIGRATION_NUM_RE.match(child.name)
        if m:
            num = int(m.group(1))
            best = num if best is None else max(best, num)
    return best


def _tls_context(url, insecure):
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower()
    allow_self_signed = insecure or host.endswith(".lan") or host in {"127.0.0.1", "localhost", "::1"}
    ctx = ssl.create_default_context()
    if allow_self_signed:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _open_url(url, timeout, insecure, *, method=None, headers=None):
    req = urllib.request.Request(url, method=method) if method else urllib.request.Request(url)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    ctx = _tls_context(url, insecure)
    kwargs = {"timeout": timeout}
    if ctx is not None:
        kwargs["context"] = ctx
    return urllib.request.urlopen(req, **kwargs)


def _verify_health(health_cfg, origin_root):
    url = health_cfg["url"]
    expect_status = set(health_cfg["expect_status"])
    retries = health_cfg["retries"]
    delay = health_cfg["retry_delay_seconds"]
    timeout = health_cfg["timeout_seconds"]
    expect_json = health_cfg.get("expect_json") or {}
    insecure = bool(health_cfg.get("insecure_tls"))

    last_err = ""
    payload = None
    status_code = None

    for attempt in range(1, retries + 1):
        try:
            with _open_url(
                url, timeout, insecure,
                headers={"Accept": "application/json", "Cache-Control": "no-store"},
            ) as resp:
                status_code = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
            if status_code not in expect_status:
                last_err = f"HTTP {status_code} (expected {sorted(expect_status)})"
            else:
                if expect_json or health_cfg.get("verify_migrations_dir"):
                    payload = json.loads(raw)
                    mismatches = []
                    for k, expected_v in expect_json.items():
                        if payload.get(k) != expected_v:
                            mismatches.append(f"{k}={payload.get(k)!r} (expected {expected_v!r})")
                    if mismatches:
                        last_err = "Health JSON mismatch: " + ", ".join(mismatches)
                    else:
                        last_err = ""
                        break
                else:
                    last_err = ""
                    break
        except (urllib.error.URLError, ValueError, OSError) as exc:
            last_err = str(exc)
        if attempt < retries:
            time.sleep(delay)

    if last_err:
        return False, f"Health check failed after {retries} attempt(s) on {url}: {last_err}"

    notes = [f"GET {url} -> HTTP {status_code}"]
    if payload is not None:
        notes.append("body: " + json.dumps(payload, ensure_ascii=False)[:400])

    # Schema version check against migrations dir
    mig_dir_rel = health_cfg.get("verify_migrations_dir")
    if mig_dir_rel:
        expected_num = _highest_migration_number(origin_root / mig_dir_rel)
        if expected_num is not None:
            field = health_cfg.get("schema_version_field") or "schema_version"
            actual = payload.get(field) if isinstance(payload, dict) else None
            if not isinstance(actual, int) or actual < expected_num:
                return False, f"Schema check failed: {field}={actual!r}, expected >= {expected_num} ({mig_dir_rel})"
            notes.append(f"schema verified: {field}={actual} (matches migrations up to {expected_num:03d})")

    # Verify live index HTML hashed assets all return HTTP 200
    index_url = health_cfg.get("verify_web_index_url")
    if index_url:
        try:
            with _open_url(index_url, timeout, insecure) as resp:
                if resp.status != 200:
                    return False, f"Web shell {index_url} returned HTTP {resp.status}"
                html = resp.read().decode("utf-8", errors="replace")
            assets = sorted(set(ASSET_REF_RE.findall(html)))
            if not assets:
                return False, f"No /assets/..., /_app/..., /_next/..., /static/..., or ./assets/... references found in {index_url}"
            for asset_path in assets:
                asset_url = urljoin(index_url, asset_path)
                try:
                    with _open_url(asset_url, timeout, insecure, method="HEAD") as aresp:
                        if aresp.status != 200:
                            return False, f"Asset {asset_path} returned HTTP {aresp.status}"
                except urllib.error.HTTPError as he:
                    if he.code == 405:
                        with _open_url(asset_url, timeout, insecure) as aresp2:
                            if aresp2.status != 200:
                                return False, f"Asset {asset_path} returned HTTP {aresp2.status}"
                    else:
                        return False, f"Asset {asset_path} returned HTTP {he.code}"
            notes.append(f"web assets verified: {len(assets)} file(s) HTTP 200 ({', '.join(assets[:4])})")
        except (urllib.error.URLError, OSError) as exc:
            return False, f"Web asset verification failed on {index_url}: {exc}"

    return True, "\n".join(notes)


def cancel_deploy(project_id):
    with _DEPLOY_LOCK:
        job = _DEPLOY_JOBS.get(project_id)
        if not job or job.get("status") != "running":
            return False, "No running deploy to cancel."
        if not job.get("cancellable"):
            return False, "Deploy has already entered the release phase and cannot be cancelled mid-flight."
        _DEPLOY_CANCEL[project_id] = True
        job["message"] = "Cancellation requested."
        return True, "Cancellation requested."


def start_deploy(proj, preflight_fn, read_active_fn, run_loop_cli_fn, mode="auto"):
    project_id = proj["id"]
    loop_dir = proj["loop_dir"]
    cfg, cfg_err = load_deploy_config(loop_dir)
    if not cfg:
        return 400, {"error": cfg_err or "No loop/deploy.json configured for this project."}

    try:
        info = preflight_fn(proj, force_refresh=True)
    except TypeError:
        info = preflight_fn(proj)
    if info["blockers"]:
        return 400, {"error": "; ".join(info["blockers"]), "preflight": info}

    valid_modes = {"auto", "integrate_and_deploy", "verified_now", "stop_and_ship", "rebuild_and_restart"}
    if mode not in valid_modes:
        return 400, {"error": f"Unsupported deploy mode: {mode}"}

    chosen = mode
    if chosen == "auto":
        if not info["ship_modes"]:
            return 400, {"error": "Nothing eligible to ship right now.", "preflight": info}
        chosen = info["ship_modes"][0]
    elif chosen not in info["ship_modes"]:
        return 400, {"error": f"Mode '{chosen}' is not valid right now (available: {', '.join(info['ship_modes']) or 'none'})."}

    job_id = f"dep-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    job_init = {
        "id": job_id,
        "project_id": project_id,
        "name": cfg["name"],
        "mode": chosen,
        "status": "running",
        "cancellable": chosen == "stop_and_ship" and info["loop_running"],
        "started_ms": _now_ms(),
        "finished_ms": None,
        "from_sha": info["origin_head"],
        "target_sha": info["target_sha"],
        "commits_to_ship": info["commits_to_ship"],
        "migrations_detected": list(info["migrations_detected"]),
        "backup_path": None,
        "message": "Starting release pipeline.",
        "steps": [],
    }

    with _DEPLOY_LOCK:
        existing = _DEPLOY_JOBS.get(project_id)
        if existing and existing.get("status") == "running":
            return 409, {"error": "A deploy is already running for this project."}
        _DEPLOY_JOBS[project_id] = job_init
        _DEPLOY_CANCEL[project_id] = False

    t = threading.Thread(
        target=_run_deploy_worker,
        args=(proj, cfg, job_id, chosen, preflight_fn, read_active_fn, run_loop_cli_fn),
        daemon=True,
    )
    t.start()
    return 202, {"ok": True, "job": get_active_job(project_id)}


def _run_deploy_worker(proj, cfg, job_id, mode, preflight_fn, read_active_fn, run_loop_cli_fn):
    project_id = proj["id"]
    loop_dir = proj["loop_dir"]
    runtime = loop_dir / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    log_path = runtime / "deploy-latest.log"
    lock_path = runtime / "deploy.lock"
    tmp_dir = runtime / "deploy-tmp" / job_id

    def _log(line):
        stamp = time.strftime("%d.%m.%Y %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {line}\n")

    def _update_job(**kwargs):
        with _DEPLOY_LOCK:
            job = _DEPLOY_JOBS[project_id]
            job.update(kwargs)

    def _start_step(name):
        step = {
            "name": name,
            "status": "running",
            "started_ms": _now_ms(),
            "finished_ms": None,
            "exit_code": None,
            "output": "",
        }
        with _DEPLOY_LOCK:
            _DEPLOY_JOBS[project_id]["steps"].append(step)
            _DEPLOY_JOBS[project_id]["message"] = name
            idx = len(_DEPLOY_JOBS[project_id]["steps"]) - 1
        _log(f"==> {name}")
        return idx

    def _finish_step(idx, ok, output="", exit_code=0):
        with _DEPLOY_LOCK:
            step = _DEPLOY_JOBS[project_id]["steps"][idx]
            step["status"] = "ok" if ok else "failed"
            step["finished_ms"] = _now_ms()
            step["exit_code"] = exit_code
            step["output"] = (output or "")[-8000:]
        if output:
            for ln in output.splitlines()[-40:]:
                _log("  " + ln)
        _log(f"<== {'OK' if ok else 'FAILED'} (exit {exit_code})")

    def _run_cmd_step(name, argv, cwd, timeout_seconds):
        idx = _start_step(name)
        try:
            res = subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=_subproc_env(),
            )
            combined = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
            ok = res.returncode == 0
            _finish_step(idx, ok, combined, res.returncode)
            return ok, combined
        except subprocess.TimeoutExpired:
            msg = f"Timed out after {timeout_seconds:.0f}s"
            _finish_step(idx, False, msg, 124)
            return False, msg
        except OSError as exc:
            _finish_step(idx, False, str(exc), 1)
            return False, str(exc)

    def _finalize(status, message):
        finished = _now_ms()
        with _DEPLOY_LOCK:
            bp = _DEPLOY_JOBS[project_id].get("backup_path")
        if status == "failed" and bp and bp not in message:
            message = f"{message} (DB backup saved at {bp})"
        _update_job(status=status, message=message, finished_ms=finished, cancellable=False)
        _log(f"RESULT [{status.upper()}]: {message}")
        rec = get_active_job(project_id)
        if rec:
            _append_deploy_history(loop_dir, rec)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # Reset latest deploy log header
    try:
        log_path.write_text("", encoding="utf-8")
    except OSError:
        pass
    _log(f"Deploy {job_id} ({cfg['name']}) mode={mode}")

    lock_fh = None
    snaps = []
    try:
        lock_fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _finalize("failed", "Another deploy process already holds deploy.lock.")
            return

        # Step 1: Optional controller stop & wait
        if mode == "stop_and_ship" and read_active_fn(loop_dir):
            idx = _start_step("Stop SteadyLoop controller")
            rc, out, err = run_loop_cli_fn(loop_dir, "stop", timeout=20)
            if rc != 0:
                _finish_step(idx, False, err or out, rc)
                _finalize("failed", f"Could not request loop stop: {err or out}")
                return
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                with _DEPLOY_LOCK:
                    if _DEPLOY_CANCEL.get(project_id):
                        _finish_step(idx, False, "Cancelled by operator before release.", 130)
                        _finalize("aborted", "Cancelled before modifying main or live service.")
                        return
                if not read_active_fn(loop_dir):
                    break
                time.sleep(1.0)
            if read_active_fn(loop_dir):
                _finish_step(idx, False, "Controller did not exit within 300s.", 124)
                _finalize("failed", "Controller did not exit within 300s; live service untouched.")
                return
            _finish_step(idx, True, "Controller stopped cleanly.", 0)

        # Past the point of waiting — disable cancel
        _update_job(cancellable=False)

        # Re-read fresh preflight right before mutating anything
        try:
            fresh = preflight_fn(proj, force_refresh=True)
        except TypeError:
            fresh = preflight_fn(proj)
        if fresh["blockers"]:
            _finalize("failed", "Preflight blocked: " + "; ".join(fresh["blockers"]))
            return

        origin_root = Path(proj["project_root"]).resolve()
        ws_mode = fresh["workspace_mode"]
        origin_head = fresh["origin_head"]
        target_sha = fresh["target_sha"]
        commits_to_ship = fresh["commits_to_ship"]
        migrations = fresh["migrations_detected"]

        _update_job(
            from_sha=origin_head,
            target_sha=target_sha,
            commits_to_ship=commits_to_ship,
            migrations_detected=migrations,
        )

        tokens = {
            "target_short": target_sha[:10] if target_sha else "head",
            "from_short": origin_head[:10] if origin_head else "head",
            "origin_root": str(origin_root),
            "project_id": project_id,
        }

        # Step 2: Pre-flight checks (before touching main, dist, or service!)
        for chk in cfg["pre_checks"]:
            argv = _subst_tokens(chk["command"], tokens)
            cwd = Path(chk["cwd"]) if chk["cwd"] else origin_root
            ok, out = _run_cmd_step(chk["name"], argv, cwd, chk["timeout_seconds"])
            if not ok:
                _finalize("failed", f"Pre-check failed ({chk['name']}): {out.splitlines()[-1] if out else 'nonzero exit'}")
                return

        # Step 3: Database backup when migrations detected (or always_backup)
        if cfg["backup_on_migration"] and (migrations or cfg["always_backup"]):
            bk = cfg["backup_on_migration"]
            argv = _subst_tokens(bk["command"], tokens)
            cwd = Path(bk["cwd"]) if bk["cwd"] else origin_root
            ok, out = _run_cmd_step(bk["name"], argv, cwd, bk["timeout_seconds"])
            if not ok:
                _finalize("failed", f"Backup failed ({bk['name']}); aborted before touching main or live service.")
                return
            for line in reversed(out.splitlines()):
                line = line.strip()
                if line.startswith("{") and "backup_path" in line:
                    try:
                        parsed = json.loads(line)
                        if parsed.get("backup_path"):
                            _update_job(backup_path=parsed["backup_path"])
                            break
                    except ValueError:
                        pass

        # Step 4: Integrate verified commits into origin target branch
        if ws_mode == "isolated" and commits_to_ship > 0:
            if fresh["can_clean_integrate"]:
                idx = _start_step(f"Integrate {commits_to_ship} verified commit(s) into {fresh['target_branch']}")
                rc, out, err = run_loop_cli_fn(
                    loop_dir, "workspace", "integrate", "--expect-head", origin_head, timeout=60,
                )
                combined = (out + ("\n" + err if err else "")).strip()
                if rc != 0:
                    _finish_step(idx, False, combined, rc)
                    _finalize("failed", f"Workspace integrate failed: {combined}")
                    return
                _finish_step(idx, True, combined or f"Integrated at {target_sha[:10]}", 0)
            else:
                idx = _start_step(f"Fast-forward {fresh['target_branch']} to verified {target_sha[:10]}")
                try:
                    sl_workspace.clean_for_fast_forward(origin_root, origin_head, target_sha)
                except ValueError as exc:
                    _finish_step(idx, False, str(exc), 1)
                    _finalize("failed", str(exc))
                    return
                rc, out, err = _run_git(origin_root, "merge", "--ff-only", target_sha, timeout=30)
                combined = (out + ("\n" + err if err else "")).strip()
                if rc != 0:
                    _finish_step(idx, False, combined, rc)
                    _finalize("failed", f"Fast-forward failed: {combined}")
                    return
                rc_chk, new_head, _ = _run_git(origin_root, "rev-parse", "HEAD")
                if rc_chk != 0 or new_head.strip() != target_sha:
                    _finish_step(idx, False, f"HEAD mismatch after ff-only: {new_head.strip()}", 1)
                    _finalize("failed", "Origin HEAD did not match target SHA after fast-forward.")
                    return
                _finish_step(idx, True, f"Fast-forwarded {fresh['target_branch']} to {target_sha[:10]} ({commits_to_ship} commit(s)).", 0)

        # Step 5: Snapshot rollback paths & build
        if cfg["build"]:
            if cfg["snapshot_paths"]:
                idx_s = _start_step(f"Snapshot rollback assets ({', '.join(cfg['snapshot_paths'])})")
                try:
                    snaps = _snapshot_paths(origin_root, cfg["snapshot_paths"], tmp_dir)
                    _finish_step(idx_s, True, f"Snapshotted {len(snaps)} path(s).", 0)
                except OSError as exc:
                    _finish_step(idx_s, False, str(exc), 1)
                    _finalize("failed", f"Failed to snapshot paths before build: {exc}")
                    return

            b = cfg["build"]
            argv = _subst_tokens(b["command"], tokens)
            cwd = Path(b["cwd"]) if b["cwd"] else origin_root
            ok, out = _run_cmd_step(b["name"], argv, cwd, b["timeout_seconds"])
            if not ok:
                if snaps:
                    idx_r = _start_step("Restore pre-build assets after build failure")
                    try:
                        restored = _restore_snapshots(snaps)
                        _finish_step(idx_r, True, "Restored: " + ", ".join(restored), 0)
                    except OSError as exc:
                        _finish_step(idx_r, False, str(exc), 1)
                _finalize("failed", f"Build failed ({b['name']}); live service was NOT restarted.")
                return

        # Step 6: Restart live service
        def _rollback_after_failure(cause):
            if not snaps or migrations:
                return cause
            idx_r = _start_step("Restore pre-build assets after release failure")
            try:
                restored = _restore_snapshots(snaps)
                _finish_step(idx_r, True, "Restored: " + ", ".join(restored), 0)
            except OSError as exc:
                _finish_step(idx_r, False, str(exc), 1)
                return f"{cause} (snapshot restore also failed: {exc})"
            if cfg["restart"]:
                r = cfg["restart"]
                argv = _subst_tokens(r["command"], tokens)
                cwd = Path(r["cwd"]) if r["cwd"] else origin_root
                ok2, out2 = _run_cmd_step(f"Restart {r['name']} after rollback", argv, cwd, r["timeout_seconds"])
                if not ok2:
                    return f"{cause} (rolled back assets but restart after rollback failed: {out2})"
            _log("Rolled back pre-build assets and restarted the service on the previous build.")
            return f"{cause} (pre-build assets restored and service restarted with the previous build)"

        if cfg["restart"]:
            r = cfg["restart"]
            argv = _subst_tokens(r["command"], tokens)
            cwd = Path(r["cwd"]) if r["cwd"] else origin_root
            ok, out = _run_cmd_step(r["name"], argv, cwd, r["timeout_seconds"])
            if not ok:
                _finalize("failed", _rollback_after_failure(f"Service restart failed ({r['name']}): {out}"))
                return

        # Step 7: Live health + schema + asset verification
        if cfg["health"]:
            idx = _start_step("Verify live health, schema, and assets")
            ok, detail = _verify_health(cfg["health"], origin_root)
            _finish_step(idx, ok, detail, 0 if ok else 1)
            if not ok:
                _finalize("failed", _rollback_after_failure(detail))
                return

        # Step 8: Post-deploy checks
        for chk in cfg["post_checks"]:
            argv = _subst_tokens(chk["command"], tokens)
            cwd = Path(chk["cwd"]) if chk["cwd"] else origin_root
            ok, out = _run_cmd_step(chk["name"], argv, cwd, chk["timeout_seconds"])
            if not ok:
                _finalize("failed", f"Post-check failed ({chk['name']}): {out}")
                return

        summary_sha = target_sha[:10] if target_sha else "HEAD"
        if commits_to_ship > 0:
            _finalize("succeeded", f"Shipped {commits_to_ship} commit(s) to live at {summary_sha}.")
        else:
            _finalize("succeeded", f"Rebuilt and restarted live service at {summary_sha}.")
    except Exception as exc:
        _finalize("failed", f"Unexpected deploy error: {exc}")
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass
