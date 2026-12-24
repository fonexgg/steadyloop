"""Optional Playwright browser regression tests for the Cockpit frontend (web/app.js).

The real index.html + app.js run in headless Chromium against a stub HTTP
server that serves the static assets and programmable /api routes (mocked,
delayed, or failed responses). Only synthetic payloads are used; no real
SteadyLoop project, database, or runtime state is touched.

The module skips cleanly when Playwright or a Chromium browser is unavailable,
because SteadyLoop itself remains standard-library-only. Run with:

    python3 -B -m unittest -v web/test_frontend.py
"""

import json
from pathlib import Path
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

WEB_DIR = Path(__file__).resolve().parent

try:
    from playwright.async_api import async_playwright
except ImportError as exc:  # pragma: no cover - depends on environment
    async_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc
else:
    _PLAYWRIGHT_IMPORT_ERROR = None

NOW_MS = 1735689600000  # integer epoch milliseconds; never an ISO 8601 string

STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "icon.svg": "image/svg+xml",
}


# Synthetic API payloads (shapes mirror what web/server.py sends).

def project_entry(pid, name):
    return {
        "id": pid, "name": name, "run_state": "idle", "version": "3.1.7",
        "master_version": "3.1.7", "outdated": False, "problems_done": 2, "ideas_done": 1,
    }


def project_payload(pid, name):
    return {
        "id": pid, "name": name, "project_root": f"/tmp/{pid}", "loop_dir": f"/tmp/{pid}/loop",
        "version": "3.1.7", "master_version": "3.1.7", "outdated": False,
        "installation_state": "ok", "goal": "",
    }


def runtime_payload(**over):
    payload = {
        "run_state": "idle", "pid": None, "run_id": "", "started_ms": None,
        "stop_requested": False, "stop_immediate": False, "halted": "", "stage": "idle",
        "active_item": None, "inflight": None, "restart_job": None, "last_run": None,
        "last_error": None, "last_audit": None, "pause_owner": "", "pause_error": None,
    }
    payload.update(over)
    return payload


def counts_payload(**over):
    payload = {
        "problems_open": 1, "ideas_open": 0, "problems_done": 2, "ideas_done": 1,
        "blocked": 0, "dismissed": 0, "duplicate": 0, "deferred": 0,
        "slices_total": 0, "events_total": 0, "verified_commits": 0,
        "total_items": 4, "commits_total": 1,
    }
    payload.update(over)
    return payload


def config_payload(**over):
    payload = {
        "agents": {
            phase: {
                "profile": "", "provider": "test-provider", "model": "test-model",
                "reasoning": "", "max_turns": 0, "timeout_seconds": 0,
                "inactivity_timeout_seconds": 0,
            }
            for phase in ("discover", "assess", "implement", "verify")
        },
        "escalation_agent": None, "discovery_round": None, "ideation": {},
        "checks": ["unit tests"], "fast_checks": ["lint"], "scope": ["src"],
        "commit_on_pass": True, "quarantine_policy": "auto",
        "timeout_seconds": 600, "inactivity_timeout_seconds": 120,
    }
    payload.update(over)
    return payload


def commit_summary(sha="b" * 40, **over):
    payload = {
        "sha": sha, "short_sha": sha[:7], "subject": "add feature", "author": "Dev",
        "timestamp_ms": NOW_MS, "unintegrated": False,
    }
    payload.update(over)
    return payload


def git_payload(**over):
    payload = {
        "workspace_mode": "shared", "branch": "main", "head": "a" * 40, "head_short": "aaaaaaa",
        "target_branch": "main", "origin_head": "a" * 40, "origin_head_short": "aaaaaaa",
        "origin_root": "/tmp/alpha", "active_root": "/tmp/alpha", "base": "a" * 40,
        "ahead_of_origin": 0, "behind_origin": 0, "verified_ready": False,
        "dirty_files": [], "origin_blocking_files": [], "origin_benign_untracked": [],
        "build_drift": {}, "recent_commits": [commit_summary()], "commits_total": 1,
    }
    payload.update(over)
    return payload


def deploy_summary_payload(**over):
    payload = {
        "configured": False, "config_error": "", "name": "", "can_ship_now": False,
        "commits_to_ship": 0, "target_short": "", "migrations_count": 0, "will_backup": False,
        "needs_build_or_restart": False, "ship_modes": [], "blockers": [],
        "active_job": None, "last_deploy": None,
    }
    payload.update(over)
    return payload


def state_payload(pid, name, **sections):
    payload = {
        "project": project_payload(pid, name),
        "runtime": runtime_payload(),
        "counts": counts_payload(),
        "config": config_payload(),
        "git": git_payload(),
        "deploy": deploy_summary_payload(),
        "metrics": {"phases": [], "hotspots": []},
        "server_now": NOW_MS,
    }
    payload.update(sections)
    return payload


def item_summary(**over):
    payload = {
        "label": "P-00001", "kind": "problem", "status": "open", "priority": "p1",
        "title": "Fix the flux capacitor", "area": "src/main.py", "updated_ms": NOW_MS,
        "revision": "", "blocker_kind": "", "attempts": 0,
    }
    payload.update(over)
    return payload


def item_detail(label="P-00001", **over):
    payload = {
        "label": label, "kind": "problem", "status": "open", "key": "issue-1",
        "priority": "p1", "risk": "low", "impact": "medium", "effort": "medium",
        "area": "src/main.py", "title": "Fix the flux capacitor", "evidence": "it breaks",
        "acceptance": "it works", "summary": "", "last_failure": "",
        "disposition_reason": "", "blocker_kind": "", "revision": "", "attempts": 0,
        "stalls": 0, "created_ms": NOW_MS, "updated_ms": NOW_MS, "quarantine_patch": "",
    }
    payload.update(over)
    return payload


def items_payload(items, **over):
    payload = {
        "items": items, "page": 1, "total_pages": 1, "total": len(items),
        "page_size": 25, "server_now": NOW_MS,
    }
    payload.update(over)
    return payload


def commit_detail(sha="b" * 40, **over):
    payload = {
        "sha": sha, "short_sha": str(sha)[:7], "subject": "add feature", "author": "Dev",
        "timestamp_ms": NOW_MS, "body": "", "diff": "diff --git a/x b/x\n+change",
        "truncated": False,
    }
    payload.update(over)
    return payload


def commits_payload(commits, **over):
    payload = {
        "commits": commits, "page": 1, "total_pages": 1, "total": len(commits),
        "page_size": 15, "server_now": NOW_MS,
    }
    payload.update(over)
    return payload


def deploy_payload(**over):
    payload = {
        "name": "Alpha live", "workspace_mode": "shared", "target_branch": "main",
        "origin_head_short": "aaaaaaa", "target_short": "bbbbbbb", "verified": False,
        "ahead_of_main": 0, "migrations_detected": [], "will_backup": False,
        "origin_blocking_files": [], "origin_benign_untracked": [], "blockers": [],
        "active_job": None, "can_ship_now": False, "ship_modes": [], "commits_to_ship": 0,
        "ship_commits": [], "history": [], "server_now": NOW_MS,
    }
    payload.update(over)
    return payload


def json_response(obj, status=200, delay=0.0):
    return {"status": status, "json": obj, "delay": delay}


# Stub server: static assets from web/ plus a programmable /api router.

class StubApi:
    """Routes /api requests; tests override routes or state per scenario."""

    def __init__(self, projects):
        self.projects = projects
        self.routes = {}
        self.state_overrides = {}
        self.state_errors = {}
        self.state_delays = {}
        self.projects_requests = 0

    def route(self, method, path, handler):
        self.routes[(method, path)] = handler

    def __call__(self, method, path, query, body):
        handler = self.routes.get((method, path))
        if handler is not None:
            return handler(query, body)
        return self._default(method, path, query, body)

    def _default(self, method, path, query, body):
        if method == "GET" and path == "/api/projects":
            self.projects_requests += 1
            return json_response({"master_version": "3.1.7", "projects": self.projects})
        if method == "GET" and path == "/api/deepseek/peak":
            return json_response({"error": "deepseek not configured"}, status=500)
        if method == "GET" and path == "/api/update/status":
            return json_response({"error": "update check unavailable"}, status=500)
        parts = [unquote(p) for p in path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects":
            pid, rest = parts[2], parts[3:]
            if method == "GET" and rest == ["state"]:
                delay = self.state_delays.get(pid, 0.0)
                if pid in self.state_errors:
                    status, message = self.state_errors[pid]
                    return json_response({"error": message}, status=status, delay=delay)
                name = next((p["name"] for p in self.projects if p["id"] == pid), pid)
                return json_response(
                    state_payload(pid, name, **self.state_overrides.get(pid, {})), delay=delay,
                )
            if method == "GET" and rest == ["items"]:
                return json_response(items_payload([item_summary()]))
            if method == "GET" and len(rest) == 2 and rest[0] == "items":
                return json_response(item_detail(rest[1]))
            if method == "GET" and rest == ["commits"]:
                return json_response(commits_payload([commit_summary()]))
            if method == "GET" and len(rest) == 2 and rest[0] == "commits":
                return json_response(commit_detail(rest[1]))
            if method == "GET" and rest == ["deploy"]:
                return json_response(deploy_payload())
            if method == "POST" and rest == ["doctor"]:
                return json_response({"output": "doctor ok"})
            if method == "POST" and rest == ["control"]:
                return json_response({"message": "ok"})
        return json_response({"error": f"not mocked: {method} {path}"}, status=404)


class StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        split = urlsplit(self.path)
        if split.path.startswith("/api/"):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            response = self.server.api(method, split.path, parse_qs(split.query), body)
            delay = response.get("delay") or 0.0
            if delay:
                time.sleep(delay)
            if "json" in response:
                payload = json.dumps(response["json"]).encode("utf-8")
                content_type = "application/json"
            else:
                payload = response.get("body", b"")
                content_type = response.get("content_type", "text/plain")
            self.send_response(response.get("status", 200))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        name = "index.html" if split.path in ("/", "/index.html") else split.path.lstrip("/")
        if name not in STATIC_FILES:
            self.send_error(404)
            return
        payload = (WEB_DIR / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", STATIC_FILES[name])
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class CockpitStub:
    def __init__(self, api):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.httpd.api = api
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


def find_chromium_executable():
    cache = Path.home() / ".cache" / "ms-playwright"
    if not cache.is_dir():
        return None
    candidates = sorted(cache.glob("chromium-*/chrome-linux64/chrome"))
    candidates += sorted(cache.glob("chromium-*/chrome-linux/chrome"))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


# Browser tests.

@unittest.skipIf(async_playwright is None, f"Playwright not installed: {_PLAYWRIGHT_IMPORT_ERROR}")
class CockpitFrontendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.page_errors = []
        self._pw = None
        self.browser = None
        self.stub = None
        self._pw = await async_playwright().start()
        try:
            self.browser = await self._launch(self._pw)
        except Exception as exc:
            await self._pw.stop()
            self._pw = None
            self.skipTest(f"Chromium browser unavailable: {exc}")
        self.api = StubApi([project_entry("alpha", "Alpha"), project_entry("beta", "Beta")])
        self.stub = CockpitStub(self.api)
        self.context = await self.browser.new_context()
        self.page = await self.context.new_page()
        self.page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))

    async def asyncTearDown(self):
        if self.browser is not None:
            await self.browser.close()
        if self._pw is not None:
            await self._pw.stop()
        if self.stub is not None:
            self.stub.close()

    async def _launch(self, playwright):
        try:
            return await playwright.chromium.launch()
        except Exception:
            executable = find_chromium_executable()
            if executable is None:
                raise
            return await playwright.chromium.launch(executable_path=executable)

    async def open_cockpit(self):
        """Load the Cockpit and wait until a main view (cockpit/error/empty) shows."""
        await self.page.goto(self.stub.url, wait_until="domcontentloaded")
        await self.page.wait_for_function(
            """() => ['cockpit', 'error-view', 'empty-view'].some((id) => {
                 const el = document.getElementById(id);
                 return el && !el.hidden;
               })""",
            timeout=8000,
        )

    async def cockpit_hidden(self):
        return await self.page.eval_on_selector("#cockpit", "el => el.hidden")


    async def test_api_fetch_rejects_non_object_success_payloads(self):
        cases = [
            ("null payload", json_response(None), "expected a JSON object, got null"),
            (
                "non-JSON body",
                {"status": 200, "body": b"this is not json", "content_type": "text/plain"},
                "body is not valid JSON",
            ),
            ("string payload", json_response("just a string"), "expected a JSON object, got string"),
        ]
        for label, response, fragment in cases:
            self.api.route("GET", "/api/projects/alpha/state", lambda q, b, r=response: r)
            await self.open_cockpit()
            await self.page.wait_for_selector("#error-view", state="visible", timeout=5000)
            detail = await self.page.inner_text("#error-view-detail")
            self.assertIn(fragment, detail, label)
            self.assertTrue(await self.cockpit_hidden(), label)


    async def test_malformed_scope_shows_localized_invalid_config(self):
        self.api.state_overrides["alpha"] = {"config": config_payload(scope="src")}
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        summary = await self.page.inner_text("#config-summary")
        self.assertIn("Invalid config", summary)
        self.assertIn("scope", summary)
        self.assertEqual(await self.page.inner_text("#project-heading"), "Alpha")
        self.assertIn("Synced", await self.page.inner_text("#sync-meta"))
        self.assertEqual(self.page_errors, [])


    async def test_malformed_deploy_history_is_filtered(self):
        self.api.state_overrides["alpha"] = {"deploy": deploy_summary_payload(configured=True)}
        history = [
            None,
            {
                "id": 1, "status": "succeeded", "from_sha": "aaaa1111", "target_sha": "bbbb2222",
                "finished_ms": NOW_MS, "commits_to_ship": 2, "message": "shipped ok",
                "steps": [
                    None,
                    {"name": "build", "status": "ok", "started_ms": NOW_MS,
                     "finished_ms": NOW_MS + 5000, "exit_code": 0, "output": "built"},
                ],
            },
            {
                "id": 2, "status": "failed", "target_sha": 12345, "finished_ms": NOW_MS,
                "commits_to_ship": 1, "message": "numeric sha entry", "steps": [],
            },
            "junk entry",
            42,
        ]
        self.api.route(
            "GET", "/api/projects/alpha/deploy",
            lambda q, b: json_response(deploy_payload(history=history)),
        )
        await self.open_cockpit()
        await self.page.wait_for_selector("#btn-open-deploy", state="visible", timeout=5000)
        await self.page.click("#btn-open-deploy")
        await self.page.wait_for_selector("#drawer-body >> text=Release history", timeout=5000)
        # Raw DOM text includes collapsed details and ignores CSS text-transform.
        body = await self.page.text_content("#drawer-body")
        self.assertIn("Release history (2)", body)
        self.assertIn("shipped ok", body)
        self.assertIn("numeric sha entry", body)
        self.assertIn("12345", body)
        self.assertNotIn("TypeError", body)
        self.assertEqual(self.page_errors, [])

    async def test_last_deploy_numeric_sha_does_not_break_render(self):
        last_deploy = {"status": "failed", "finished_ms": NOW_MS, "target_sha": 12345}
        self.api.state_overrides["alpha"] = {
            "deploy": deploy_summary_payload(configured=True, last_deploy=last_deploy),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        actions = await self.page.inner_text("#worktree-actions")
        self.assertIn("Last release", actions)
        self.assertIn("12345", actions)
        self.assertIn("Synced", await self.page.inner_text("#sync-meta"))
        self.assertEqual(self.page_errors, [])

    async def test_reconcile_preview_tolerates_non_string_heads(self):
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="halted", halted="Git HEAD changed outside the controller"),
        }
        self.api.route(
            "POST", "/api/projects/alpha/control",
            lambda q, b: json_response({
                "preview": {
                    "item": "P-00001", "previous_head": 111, "head": 222,
                    "changed_since_baseline": [], "recovered_findings": 0, "reason": "test reason",
                },
            }),
        )
        await self.open_cockpit()
        await self.page.wait_for_selector("#btn-preview-reconcile", state="visible", timeout=5000)
        await self.page.click("#btn-preview-reconcile")
        await self.page.wait_for_selector("#drawer-body >> text=Head", timeout=5000)
        body = await self.page.inner_text("#drawer-body")
        self.assertIn("111", body)
        self.assertIn("222", body)
        self.assertTrue(await self.page.eval_on_selector("#drawer-alert", "el => el.hidden"))
        self.assertEqual(self.page_errors, [])

    async def test_item_revision_non_string_opens_commit_drawer(self):
        self.api.route(
            "GET", "/api/projects/alpha/items/P-00001",
            lambda q, b: json_response(item_detail(revision=999)),
        )
        await self.open_cockpit()
        await self.page.wait_for_selector(".item-row", state="visible", timeout=5000)
        await self.page.click(".item-row")
        await self.page.wait_for_selector("#btn-item-revision", state="visible", timeout=5000)
        await self.page.click("#btn-item-revision")
        await self.page.wait_for_function(
            "() => document.getElementById('drawer-title').textContent.includes('999')",
            timeout=5000,
        )
        self.assertEqual(self.page_errors, [])


    async def test_render_exception_shows_truthful_error(self):
        self.api.state_overrides["alpha"] = {"counts": None}
        await self.open_cockpit()
        await self.page.wait_for_selector("#error-view", state="visible", timeout=5000)
        detail = await self.page.inner_text("#error-view-detail")
        self.assertIn("render failed", detail.lower())
        self.assertNotIn("Reconnecting", await self.page.inner_text("#sync-meta"))
        self.assertTrue(await self.cockpit_hidden())
        self.assertEqual(self.page_errors, [])


    async def test_project_switch_clears_old_ui_while_loading(self):
        self.api.state_delays["beta"] = 0.8
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        self.assertEqual(await self.page.inner_text("#project-heading"), "Alpha")
        # Desktop shows project tabs; the mobile select is intentionally display:none.
        await self.page.locator(".proj-tab").filter(has_text="Beta").click()
        await self.page.wait_for_timeout(250)
        self.assertTrue(await self.cockpit_hidden())
        self.assertTrue(await self.page.eval_on_selector("#loading-view", "el => !el.hidden"))
        await self.page.wait_for_function(
            "() => document.getElementById('project-heading').textContent === 'Beta'",
            timeout=5000,
        )

    async def test_project_switch_failure_shows_error_not_previous_project(self):
        self.api.state_errors["beta"] = (500, "state exploded for beta")
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        self.assertEqual(await self.page.inner_text("#project-heading"), "Alpha")
        await self.page.locator(".proj-tab").filter(has_text="Beta").click()
        await self.page.wait_for_selector("#error-view", state="visible", timeout=5000)
        self.assertIn("state exploded for beta", await self.page.inner_text("#error-view-detail"))
        self.assertTrue(await self.cockpit_hidden())

    async def test_project_disappearance_clears_selected_state(self):
        self.api.state_delays["beta"] = 1.0
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        self.assertEqual(await self.page.inner_text("#project-heading"), "Alpha")
        self.api.projects = [p for p in self.api.projects if p["id"] != "alpha"]
        mark = self.api.projects_requests
        await self.page.click("#btn-refresh")
        deadline = time.monotonic() + 6
        while self.api.projects_requests <= mark and time.monotonic() < deadline:
            await self.page.wait_for_timeout(50)
        self.assertGreater(self.api.projects_requests, mark)
        await self.page.wait_for_timeout(200)
        self.assertTrue(await self.cockpit_hidden())
        await self.page.wait_for_function(
            "() => document.getElementById('project-heading').textContent === 'Beta'",
            timeout=6000,
        )


    async def test_drawer_out_of_order_responses_are_discarded(self):
        self.api.route(
            "GET", "/api/projects/alpha/items/P-00001",
            lambda q, b: json_response(item_detail(title="Slow item title"), delay=0.9),
        )
        await self.open_cockpit()
        await self.page.wait_for_selector(".item-row", state="visible", timeout=5000)
        await self.page.wait_for_selector(".commit-row", state="visible", timeout=5000)
        await self.page.click(".item-row")
        await self.page.wait_for_timeout(150)
        await self.page.keyboard.press("Escape")
        await self.page.click(".commit-row")
        await self.page.wait_for_function(
            "() => document.getElementById('drawer-title').textContent.includes('add feature')",
            timeout=5000,
        )
        await self.page.wait_for_timeout(1200)
        self.assertIn("add feature", await self.page.inner_text("#drawer-title"))
        self.assertNotIn("Slow item title", await self.page.inner_text("#drawer-body"))
        self.assertEqual(self.page_errors, [])

    async def test_slow_item_action_cannot_close_newer_drawer(self):
        actions = []

        def action_route(query, body):
            actions.append(json.loads(body or b"{}"))
            return json_response({"ok": True}, delay=0.9)

        self.api.route("POST", "/api/projects/alpha/items/P-00001/action", action_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".item-row", state="visible", timeout=5000)
        await self.page.wait_for_selector(".commit-row", state="visible", timeout=5000)
        await self.page.click(".item-row")
        await self.page.wait_for_selector("#btn-item-dismiss", state="visible", timeout=5000)
        await self.page.fill("#drawer-reason", "Covered by a newer fix")
        await self.page.click("#btn-item-dismiss")
        await self.page.wait_for_timeout(150)
        await self.page.keyboard.press("Escape")
        await self.page.click(".commit-row")
        await self.page.wait_for_function(
            "() => document.getElementById('drawer-title').textContent.includes('add feature')",
            timeout=5000,
        )
        await self.page.wait_for_timeout(1200)
        self.assertEqual(actions[0]["action"], "dismiss")
        self.assertIn("add feature", await self.page.inner_text("#drawer-title"))
        self.assertTrue(await self.page.eval_on_selector("#drawer-backdrop", "el => !el.hidden"))
        self.assertEqual(self.page_errors, [])

    async def test_slow_reconcile_apply_cannot_close_newer_drawer(self):
        actions = []
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="halted", halted="Git HEAD changed outside the controller"),
        }

        def control_route(query, body):
            payload = json.loads(body or b"{}")
            if payload.get("action") == "reconcile_preview":
                return json_response({"preview": {
                    "item": "P-00001", "previous_head": "a" * 40, "head": "b" * 40,
                    "changed_since_baseline": [], "recovered_findings": 0, "reason": "test reason",
                }})
            if payload.get("action") == "reconcile_apply":
                actions.append(payload)
                return json_response({"ok": True}, delay=0.9)
            return json_response({"message": "ok"})

        self.api.route("POST", "/api/projects/alpha/control", control_route)
        await self.open_cockpit()
        await self.page.wait_for_selector("#btn-preview-reconcile", state="visible", timeout=5000)
        await self.page.wait_for_selector(".commit-row", state="visible", timeout=5000)
        await self.page.click("#btn-preview-reconcile")
        await self.page.wait_for_selector("#btn-apply-reconcile", state="visible", timeout=5000)
        await self.page.click("#btn-apply-reconcile")
        await self.page.wait_for_timeout(150)
        await self.page.keyboard.press("Escape")
        await self.page.click(".commit-row")
        await self.page.wait_for_function(
            "() => document.getElementById('drawer-title').textContent.includes('add feature')",
            timeout=5000,
        )
        await self.page.wait_for_timeout(1200)
        self.assertEqual(actions[0]["action"], "reconcile_apply")
        self.assertIn("add feature", await self.page.inner_text("#drawer-title"))
        self.assertTrue(await self.page.eval_on_selector("#drawer-backdrop", "el => !el.hidden"))
        self.assertEqual(self.page_errors, [])


    async def test_manual_tab_fetch_error_renders_inline(self):
        def items_route(query, body):
            if query.get("q", [""])[0] == "zzz":
                return json_response({"error": "queue exploded"}, status=500)
            return json_response(items_payload([item_summary()]))

        self.api.route("GET", "/api/projects/alpha/items", items_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".item-row", state="visible", timeout=5000)
        await self.page.fill("#queue-search", "zzz")
        await self.page.wait_for_selector("#tab-list-body >> text=Could not load this tab", timeout=5000)
        self.assertIn("queue exploded", await self.page.inner_text("#tab-list-body"))
        self.assertEqual(self.page_errors, [])

    async def test_manual_commits_fetch_error_renders_inline(self):
        def commits_route(query, body):
            if query.get("q", [""])[0] == "zzz":
                return json_response({"error": "commits exploded"}, status=500)
            return json_response(commits_payload([commit_summary()]))

        self.api.route("GET", "/api/projects/alpha/commits", commits_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".commit-row", state="visible", timeout=5000)
        await self.page.fill("#commits-search", "zzz")
        await self.page.wait_for_selector("#commits-list >> text=Could not load commits", timeout=5000)
        self.assertIn("commits exploded", await self.page.inner_text("#commits-list"))
        self.assertEqual(self.page_errors, [])

    async def test_malformed_nested_items_payload_renders_inline_error(self):
        def items_route(query, body):
            if query.get("q", [""])[0] == "zzz":
                return json_response({"items": None})
            return json_response(items_payload([item_summary()]))

        self.api.route("GET", "/api/projects/alpha/items", items_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".item-row", state="visible", timeout=5000)
        await self.page.fill("#queue-search", "zzz")
        await self.page.wait_for_selector("#tab-list-body >> text=Could not load this tab", timeout=5000)
        self.assertIn("expected items to be an array", await self.page.inner_text("#tab-list-body"))
        self.assertEqual(self.page_errors, [])

    async def test_malformed_nested_commits_payload_renders_inline_error(self):
        def commits_route(query, body):
            if query.get("q", [""])[0] == "zzz":
                return json_response({"commits": None})
            return json_response(commits_payload([commit_summary()]))

        self.api.route("GET", "/api/projects/alpha/commits", commits_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".commit-row", state="visible", timeout=5000)
        await self.page.fill("#commits-search", "zzz")
        await self.page.wait_for_selector("#commits-list >> text=Could not load commits", timeout=5000)
        self.assertIn("expected commits to be an array", await self.page.inner_text("#commits-list"))
        self.assertEqual(self.page_errors, [])

    async def test_null_item_row_renders_inline_error(self):
        def items_route(query, body):
            if query.get("q", [""])[0] == "zzz":
                return json_response(items_payload([None]))
            return json_response(items_payload([item_summary()]))

        self.api.route("GET", "/api/projects/alpha/items", items_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".item-row", state="visible", timeout=5000)
        await self.page.fill("#queue-search", "zzz")
        await self.page.wait_for_selector("#tab-list-body >> text=Could not load this tab", timeout=5000)
        self.assertIn("expected items rows to be objects", await self.page.inner_text("#tab-list-body"))
        self.assertEqual(self.page_errors, [])

    async def test_null_commit_row_renders_inline_error(self):
        def commits_route(query, body):
            if query.get("q", [""])[0] == "zzz":
                return json_response(commits_payload([None]))
            return json_response(commits_payload([commit_summary()]))

        self.api.route("GET", "/api/projects/alpha/commits", commits_route)
        await self.open_cockpit()
        await self.page.wait_for_selector(".commit-row", state="visible", timeout=5000)
        await self.page.fill("#commits-search", "zzz")
        await self.page.wait_for_selector("#commits-list >> text=Could not load commits", timeout=5000)
        self.assertIn("expected commits rows to be objects", await self.page.inner_text("#commits-list"))
        self.assertEqual(self.page_errors, [])

    async def test_slow_deploy_error_cannot_contaminate_new_project_drawer(self):
        self.api.state_overrides["alpha"] = {"deploy": deploy_summary_payload(configured=True)}
        self.api.state_overrides["beta"] = {"deploy": deploy_summary_payload(configured=True)}
        self.api.route(
            "GET", "/api/projects/alpha/deploy",
            lambda q, b: json_response(deploy_payload(
                name="Alpha live", can_ship_now=True, ship_modes=["rebuild_and_restart"],
            )),
        )
        self.api.route(
            "GET", "/api/projects/beta/deploy",
            lambda q, b: json_response(deploy_payload(
                name="Beta live", can_ship_now=True, ship_modes=["verified_now"],
            )),
        )
        self.api.route(
            "POST", "/api/projects/alpha/deploy",
            lambda q, b: json_response({"error": "alpha deploy exploded"}, status=500, delay=1.2),
        )
        await self.open_cockpit()
        await self.page.wait_for_selector("#btn-open-deploy", state="visible", timeout=5000)
        await self.page.click("#btn-open-deploy")
        await self.page.wait_for_selector('[data-deploy-mode="rebuild_and_restart"]', state="visible", timeout=5000)
        await self.page.click('[data-deploy-mode="rebuild_and_restart"]')
        await self.page.wait_for_timeout(150)
        await self.page.keyboard.press("Escape")
        await self.page.locator(".proj-tab").filter(has_text="Beta").click()
        await self.page.wait_for_function(
            "() => document.getElementById('project-heading').textContent === 'Beta'",
            timeout=5000,
        )
        await self.page.wait_for_selector("#btn-open-deploy", state="visible", timeout=5000)
        await self.page.click("#btn-open-deploy")
        await self.page.wait_for_function(
            "() => document.getElementById('drawer-title').textContent === 'Beta live'",
            timeout=5000,
        )
        await self.page.wait_for_timeout(1500)
        self.assertEqual(await self.page.inner_text("#drawer-title"), "Beta live")
        self.assertTrue(await self.page.eval_on_selector("#drawer-alert", "el => el.hidden"))
        self.assertNotIn("alpha deploy exploded", await self.page.inner_text("#drawer-body"))
        self.assertFalse(await self.page.eval_on_selector('[data-deploy-mode="verified_now"]', "el => el.disabled"))
        self.assertEqual(self.page_errors, [])

    async def test_automatic_poll_fetch_failure_surfaces_as_poll_error(self):
        flag = {"fail": False}

        def items_route(query, body):
            if flag["fail"]:
                return json_response({"error": "queue down"}, status=500)
            return json_response(items_payload([item_summary()]))

        self.api.route("GET", "/api/projects/alpha/items", items_route)
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        self.assertIn("Synced", await self.page.inner_text("#sync-meta"))
        flag["fail"] = True
        await self.page.wait_for_function(
            "() => document.getElementById('sync-meta').textContent.includes('Reconnecting')",
            timeout=6000,
        )



    def record_control_actions(self):
        actions = []

        def control_route(query, body):
            actions.append(json.loads(body or b"{}").get("action"))
            return json_response({"message": "ok"})

        self.api.route("POST", "/api/projects/alpha/control", control_route)
        return actions

    async def wait_for_action(self, actions, expected):
        deadline = time.monotonic() + 4
        while expected not in actions and time.monotonic() < deadline:
            await self.page.wait_for_timeout(50)
        self.assertIn(expected, actions)

    async def control_button_count(self, label):
        return await self.page.locator(f'#control-bar button:text-is("{label}")').count()

    async def test_manual_lifecycle_actions_send_displayed_run_identity(self):
        bodies = []

        def control_route(query, body):
            bodies.append(json.loads(body or b"{}"))
            return json_response({"message": "ok"})

        self.api.route("POST", "/api/projects/alpha/control", control_route)
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="running", pid=123, run_id="run-alpha-1"),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector('#control-bar button:text-is("Pause")', state="visible", timeout=5000)
        await self.page.click('#control-bar button:text-is("Pause")')
        await self.page.wait_for_function("() => document.getElementById('global-alert').textContent.includes('ok')")
        self.assertEqual(bodies[0]["action"], "pause")
        self.assertEqual(bodies[0]["expect_run_id"], "run-alpha-1")

    async def test_running_pause_waits_alive_and_stop_exits(self):
        actions = self.record_control_actions()
        self.api.state_overrides["alpha"] = {"runtime": runtime_payload(run_state="running")}
        await self.open_cockpit()
        await self.page.wait_for_selector('#control-bar button:text-is("Pause")', state="visible", timeout=5000)
        title = await self.page.eval_on_selector('#control-bar button:text-is("Pause")', "el => el.title")
        self.assertIn("wait without exiting", title)
        await self.page.click('#control-bar button:text-is("Pause")')
        await self.wait_for_action(actions, "pause")
        await self.page.click('#control-bar button:text-is("Stop")')
        await self.wait_for_action(actions, "stop")

    async def test_pausing_state_offers_resume_stop_and_stop_now(self):
        actions = self.record_control_actions()
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="pausing", pause_owner="deepseek-guard"),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        banner = await self.page.inner_text("#transition-banner")
        self.assertIn("Pause requested", banner)
        self.assertIn("deepseek-guard", banner)
        self.assertIn("waiting without exiting", banner)
        self.assertIn("Pausing", await self.page.inner_text("#project-submeta"))
        self.assertNotIn("No active run", await self.page.inner_text("#now-card"))
        self.assertEqual(await self.control_button_count("Resume"), 1)
        self.assertEqual(await self.control_button_count("Stop"), 1)
        self.assertEqual(await self.control_button_count("Stop now"), 1)
        await self.page.click('#control-bar button:text-is("Resume")')
        await self.wait_for_action(actions, "resume")

    async def test_paused_state_shows_owner_and_resumes_same_run(self):
        actions = self.record_control_actions()
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="paused", pause_owner="operator"),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        banner = await self.page.inner_text("#transition-banner")
        self.assertIn("Paused", banner)
        self.assertIn("operator", banner)
        self.assertIn("Paused", await self.page.inner_text("#project-submeta"))
        self.assertNotIn("No active run", await self.page.inner_text("#now-card"))
        self.assertEqual(await self.control_button_count("Resume"), 1)
        await self.page.click('#control-bar button:text-is("Resume")')
        await self.wait_for_action(actions, "resume")

    async def test_resuming_state_shows_waiting_not_idle(self):
        self.api.state_overrides["alpha"] = {"runtime": runtime_payload(run_state="resuming")}
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        self.assertIn("Resuming", await self.page.inner_text("#transition-banner"))
        self.assertIn("Resuming", await self.page.inner_text("#project-submeta"))
        self.assertNotIn("No active run", await self.page.inner_text("#now-card"))
        self.assertEqual(await self.control_button_count("Resume"), 0)
        self.assertEqual(await self.control_button_count("Start watch"), 0)

    async def test_error_state_shows_pause_error_without_blind_resume(self):
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="error", pause_error="corrupt pause receipt"),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        self.assertIn("corrupt pause receipt", await self.page.inner_text("#transition-banner"))
        self.assertIn("corrupt pause receipt", await self.page.inner_text("#control-bar"))
        self.assertIn("corrupt pause receipt", await self.page.inner_text("#now-card"))
        self.assertNotIn("No active run", await self.page.inner_text("#now-card"))
        self.assertEqual(await self.control_button_count("Resume"), 0)

    async def test_stopping_state_says_stop_not_pause(self):
        self.api.state_overrides["alpha"] = {
            "runtime": runtime_payload(run_state="stopping", stop_requested=True),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector("#cockpit", state="visible", timeout=5000)
        banner = await self.page.inner_text("#transition-banner")
        self.assertIn("Stop requested", banner)
        self.assertIn("exit", banner)
        self.assertNotIn("pause", banner.lower())
        self.assertIn("Stopping", await self.page.inner_text("#project-submeta"))
        self.assertEqual(await self.control_button_count("Force stop now"), 1)

    async def test_paused_controller_not_upgradeable_and_controls_treated_active(self):
        project = project_payload("alpha", "Alpha")
        project.update({"version": "3.1.6", "outdated": True})
        self.api.state_overrides["alpha"] = {
            "project": project,
            "runtime": runtime_payload(run_state="paused", pause_owner="operator"),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector("#btn-upgrade-project", state="visible", timeout=5000)
        self.assertTrue(await self.page.eval_on_selector("#btn-upgrade-project", "el => el.disabled"))
        self.assertEqual(await self.page.locator('#worktree-actions button:text-is("Create isolated worktree")').count(), 0)
        self.assertIn("Stop the loop", await self.page.inner_text("#worktree-actions"))
        self.api.state_overrides["alpha"] = {
            "project": project,
            "runtime": runtime_payload(run_state="idle"),
        }
        await self.open_cockpit()
        await self.page.wait_for_selector('#worktree-actions button:text-is("Create isolated worktree")', state="visible", timeout=5000)
        self.assertFalse(await self.page.eval_on_selector("#btn-upgrade-project", "el => el.disabled"))


if __name__ == "__main__":
    unittest.main()
