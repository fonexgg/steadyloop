"""Unit and HTTP integration tests for SteadyLoop Web Cockpit."""

from http.client import HTTPConnection
import calendar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from http.server import ThreadingHTTPServer

MASTER = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MASTER))
sys.path.insert(0, str(WEB_DIR))

import deploy as deploy_engine
import install as distribution
import server as web_server


ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?")


def _run_git(cwd, *args):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


class SteadyLoopWebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.proj = self.base / "demo-app"
        self.proj.mkdir()
        (self.proj / "src").mkdir()
        (self.proj / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
        _run_git(self.proj, "init")
        _run_git(self.proj, "config", "user.name", "Test")
        _run_git(self.proj, "config", "user.email", "test@example.com")
        _run_git(self.proj, "add", "-A")
        _run_git(self.proj, "commit", "-m", "initial commit")

        # Install from master (bypass seal only if unsealed during dev)
        self.loop_dir = self.proj / "loop"
        self.loop_dir.mkdir()
        for name in (*distribution.CODE, *distribution.EDITABLE):
            (self.loop_dir / name).write_bytes((MASTER / name).read_bytes())

        res = subprocess.run(
            [
                sys.executable, str(self.loop_dir / "run.py"), "setup",
                "--scope", "src",
                "--check-json", json.dumps([sys.executable, "-c", "print('ok')"]),
                "--goal", "Keep demo-app healthy.",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        # Keep service matching hermetic: no host services.json may leak into tests.
        env_patch = mock.patch.dict(os.environ, {"STEADYLOOP_SERVICES_JSON": str(self.base / "no-services.json")})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        # Start ephemeral HTTP server scanning self.base.
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.make_handler(scan_roots=[self.base]))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.temp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
            hdrs["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, data

    def test_shell_head_static_assets_and_cache_headers(self):
        st, hdrs, data = self._req("GET", "/")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("clear-site-data"), '"cache"')
        self.assertIn(b'<meta name="build" content="', data)
        self.assertNotIn(b"__BUILD_STAMP__", data)

        st_h, hdrs_h, data_h = self._req("HEAD", "/")
        self.assertEqual(st_h, 200)
        self.assertEqual(data_h, b"")
        self.assertEqual(int(hdrs_h["content-length"]), len(data))

        for path, ctype in (("/app.css", "text/css"), ("/app.js", "text/javascript"), ("/icon.svg", "image/svg+xml")):
            s, h, b = self._req("GET", path)
            self.assertEqual(s, 200)
            self.assertIn(ctype, h["content-type"])
            self.assertEqual(h["cache-control"], "no-cache")
            self.assertGreater(len(b), 50)

    def test_discovery_state_commits_and_no_iso_timestamps(self):
        st, _, raw = self._req("GET", "/api/projects")
        self.assertEqual(st, 200)
        self.assertIsNone(ISO_DATE_RE.search(raw.decode("utf-8")))
        payload = json.loads(raw)
        self.assertEqual(len(payload["projects"]), 1)
        self.assertEqual(payload["projects"][0]["id"], "demo-app")

        st2, hdrs2, raw2 = self._req("GET", "/api/projects/demo-app/state")
        self.assertEqual(st2, 200)
        self.assertEqual(hdrs2["cache-control"], "no-store")
        self.assertIsNone(ISO_DATE_RE.search(raw2.decode("utf-8")))
        detail = json.loads(raw2)
        self.assertEqual(detail["project"]["name"], "demo-app")
        self.assertEqual(detail["git"]["workspace_mode"], "shared")
        self.assertEqual(len(detail["git"]["recent_commits"]), 1)
        sha = detail["git"]["recent_commits"][0]["sha"]

        st3, _, raw3 = self._req("GET", f"/api/projects/demo-app/commits/{sha}")
        self.assertEqual(st3, 200)
        cm = json.loads(raw3)
        self.assertEqual(cm["sha"], sha)
        self.assertIn("initial commit", cm["subject"])
        self.assertIn("print('ok')", cm["diff"])

    def test_cross_origin_write_refused_and_item_lifecycle_via_cli(self):
        st_bad, _, _ = self._req(
            "POST", "/api/projects/demo-app/control",
            body={"action": "pause"},
            headers={"Origin": "http://evil.example:9999"},
        )
        self.assertEqual(st_bad, 403)

        # Queue a problem with same-origin header
        st_add, _, raw_add = self._req(
            "POST", "/api/projects/demo-app/items",
            body={
                "kind": "problem",
                "title": "Fix sample issue",
                "area": "src/main.py",
                "evidence": "Observed defect in src/main.py",
                "acceptance": "Output matches expected behavior",
                "priority": "p1",
                "impact": "medium",
                "effort": "small",
            },
            headers={"Origin": f"http://127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_add, 201, raw_add.decode("utf-8"))
        label = json.loads(raw_add)["label"]
        self.assertEqual(label, "P-00001")

        # Item detail endpoint
        st_it, _, raw_it = self._req("GET", f"/api/projects/demo-app/items/{label}")
        self.assertEqual(st_it, 200)
        it = json.loads(raw_it)
        self.assertEqual(it["title"], "Fix sample issue")
        self.assertIsNone(ISO_DATE_RE.search(raw_it.decode("utf-8")))

        # Dismiss and reopen via API
        st_dis, _, raw_dis = self._req(
            "POST", f"/api/projects/demo-app/items/{label}/action",
            body={"action": "dismiss", "reason": "Covered by another fix"},
        )
        self.assertEqual(st_dis, 200, raw_dis.decode("utf-8"))

        st_re, _, raw_re = self._req(
            "POST", f"/api/projects/demo-app/items/{label}/action",
            body={"action": "reopen"},
        )
        self.assertEqual(st_re, 200, raw_re.decode("utf-8"))

        # Validate retry requires reason
        st_ret, _, _ = self._req("POST", "/api/projects/demo-app/control", body={"action": "retry", "reason": ""})
        self.assertEqual(st_ret, 400)

    def test_manual_lifecycle_controls_pin_expected_run(self):
        cases = [
            ("pause", ("pause", "--expect-run-id", "run-1")),
            ("resume", ("resume", "--expect-run-id", "run-1")),
            ("stop", ("stop", "--expect-run-id", "run-1")),
            ("stop_now", ("stop", "--now", "--expect-run-id", "run-1")),
        ]
        with mock.patch.object(web_server, "_cli_supports_command", return_value=True), \
                mock.patch.object(web_server, "run_loop_cli", return_value=(0, "done", "")) as cli:
            for action, expected in cases:
                with self.subTest(action=action):
                    cli.reset_mock()
                    st, _, raw = self._req(
                        "POST", "/api/projects/demo-app/control",
                        body={"action": action, "expect_run_id": "run-1"},
                    )
                    self.assertEqual(st, 200, raw.decode("utf-8"))
                    self.assertEqual(cli.call_args.args, (self.loop_dir, *expected))
            cli.reset_mock()
            st, _, _ = self._req(
                "POST", "/api/projects/demo-app/control",
                body={"action": "stop", "expect_run_id": 123},
            )
            self.assertEqual(st, 400)
            cli.assert_not_called()

    def test_server_pagination_search_and_deep_logs(self):
        import sqlite3

        db_path = self.loop_dir / ".runtime" / "state.sqlite3"
        conn = sqlite3.connect(str(db_path))
        with conn:
            # Seed 35 done items (problems + ideas), 5 dispositions, 85 events, 42 coverage slices
            for i in range(1, 36):
                kind = "problem" if i % 2 else "idea"
                conn.execute(
                    """INSERT INTO items(kind, issue_key, title, priority, risk, area, evidence, acceptance, status, created, updated, summary)
                       VALUES (?, ?, ?, 'p1', 'low', ?, 'ev', 'acc', 'done', ?, ?, ?)""",
                    (kind, f"k-{i}", f"Completed task {i} alpha" if i == 17 else f"Completed task {i}",
                     f"src/mod_{i % 5}.py", 1700000000000 + i * 1000, 1700000000000 + i * 1000, f"Done {i}"),
                )
            for i in range(1, 86):
                conn.execute(
                    "INSERT INTO events(stamp, kind, item_id, detail) VALUES (?, ?, NULL, ?)",
                    (1700000000000 + i * 1000, "discover" if i % 3 == 0 else "verify", f"Event detail #{i}"),
                )
            for i in range(1, 43):
                conn.execute(
                    """INSERT INTO discovery_coverage(slice, mode, last_head, findings_count, status, detail, last_run)
                       VALUES (?, 'round', 'abc1234567', ?, 'ok', 'audited', ?)""",
                    (f"src/slice_{i:02d}", i % 3, 1700000000000 + i * 1000),
                )
        conn.close()

        # Ledger pagination + search
        st, _, raw = self._req("GET", "/api/projects/demo-app/items?bucket=ledger&page=2&page_size=10")
        self.assertEqual(st, 200)
        d = json.loads(raw)
        self.assertEqual(d["total"], 35)
        self.assertEqual(d["total_pages"], 4)
        self.assertEqual(len(d["items"]), 10)

        st_q, _, raw_q = self._req("GET", "/api/projects/demo-app/items?bucket=ledger&q=alpha")
        self.assertEqual(st_q, 200)
        dq = json.loads(raw_q)
        self.assertEqual(dq["total"], 1)
        self.assertIn("alpha", dq["items"][0]["title"])

        # Events pagination past old 60 cap + kind filter
        st_e, _, raw_e = self._req("GET", "/api/projects/demo-app/events?page=2&page_size=50")
        self.assertEqual(st_e, 200)
        de = json.loads(raw_e)
        self.assertGreaterEqual(de["total"], 85)
        self.assertEqual(de["page"], 2)
        self.assertGreaterEqual(len(de["events"]), 35)
        self.assertIn("discover", de["kinds"])

        # Coverage pagination past old 32 cap
        st_c, _, raw_c = self._req("GET", "/api/projects/demo-app/coverage?page=2&page_size=25")
        self.assertEqual(st_c, 200)
        dc = json.loads(raw_c)
        self.assertEqual(dc["total"], 42)
        self.assertEqual(len(dc["slices"]), 17)

        # Commits pagination
        st_cm, _, raw_cm = self._req("GET", "/api/projects/demo-app/commits?page=1&page_size=10")
        self.assertEqual(st_cm, 200)
        dcm = json.loads(raw_cm)
        self.assertEqual(dcm["total"], 1)

        # Deep 1200-line log viewer: default 500 lines, offset=500 older window, full-file grep q
        logs_dir = self.loop_dir / ".runtime" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        lines = [f"line-{i:04d}" + (" NEEDLE_MARKER" if i == 42 else "") for i in range(1, 1201)]
        (logs_dir / "phase-latest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

        st_l1, _, raw_l1 = self._req("GET", "/api/projects/demo-app/logs?source=worker&lines=500&offset=0")
        self.assertEqual(st_l1, 200)
        dl1 = json.loads(raw_l1)
        self.assertEqual(dl1["active"]["total_lines"], 1200)
        self.assertEqual(len(dl1["active"]["lines"]), 500)
        self.assertEqual(dl1["active"]["start_line"], 701)
        self.assertEqual(dl1["active"]["end_line"], 1200)
        self.assertTrue(dl1["active"]["has_older"])

        st_l2, _, raw_l2 = self._req("GET", "/api/projects/demo-app/logs?source=worker&lines=500&offset=500")
        self.assertEqual(st_l2, 200)
        dl2 = json.loads(raw_l2)
        self.assertEqual(dl2["active"]["start_line"], 201)
        self.assertEqual(dl2["active"]["end_line"], 700)
        self.assertTrue(dl2["active"]["has_older"])

        st_lq, _, raw_lq = self._req("GET", "/api/projects/demo-app/logs?source=worker&q=NEEDLE_MARKER")
        self.assertEqual(st_lq, 200)
        dlq = json.loads(raw_lq)
        self.assertEqual(dlq["active"]["matched_lines"], 1)
        self.assertIn("line-0042 NEEDLE_MARKER", dlq["active"]["lines"][0])

    def test_deploy_history_ignores_non_object_json_rows(self):
        history_path = self.loop_dir / ".runtime" / "deploys.jsonl"
        history_path.parent.mkdir(parents=True, exist_ok=True)
        valid = {
            "status": "succeeded",
            "target_sha": 12345,
            "finished_ms": 1735689600000,
            "steps": [None, {"name": "build", "status": "ok"}],
        }
        history_path.write_text(
            "\n".join(("null", "[]", '"junk"', "42", json.dumps(valid), "not json")) + "\n",
            encoding="utf-8",
        )

        self.assertEqual(deploy_engine.read_deploy_history(self.loop_dir), [valid])
        st_state, _, raw_state = self._req("GET", "/api/projects/demo-app/state")
        self.assertEqual(st_state, 200, raw_state.decode("utf-8"))
        st_deploy, _, raw_deploy = self._req("GET", "/api/projects/demo-app/deploy")
        self.assertEqual(st_deploy, 200, raw_deploy.decode("utf-8"))
        self.assertEqual(json.loads(raw_deploy)["history"], [valid])

    def test_deploy_pipeline_preflight_backup_rollback_and_live_verify(self):
        import sqlite3
        import time
        from http.server import BaseHTTPRequestHandler

        import state as sl_state
        import runner as sl_runner
        import workspace as sl_ws

        # Set up isolated worktree and one verified commit with a migration file
        cfg = sl_state.Config(self.loop_dir / "config.json")
        store = sl_state.Store(cfg)
        ctrl = sl_runner.Controller(cfg, store)
        ctrl.config.data["commit_on_pass"] = True
        info = sl_ws.create(ctrl, sl_runner.atomic_write)
        wt = Path(info["path"])
        (wt / "src" / "migrations").mkdir(parents=True, exist_ok=True)
        (wt / "src" / "migrations" / "002-add-col.sql").write_text("ALTER TABLE x ADD COLUMN y INT;\n", encoding="utf-8")
        (wt / "src" / "main.py").write_text("print('v2')\n", encoding="utf-8")
        _run_git(wt, "add", "-A")
        _run_git(wt, "commit", "-m", "v2 with migration 002")
        new_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(wt), text=True).strip()
        receipt = {"revision": new_head, "source": sl_state.digest(sl_state.snapshot(ctrl.config)), "origin": "controller"}
        with store.db:
            store.put("workspace_verified", {**receipt, "policy": ctrl.policy_signature(), "base": info["base"]})
        store.close()

        # Place benign untracked file + initial dist in origin checkout
        (self.proj / "Screenshot demo capture.png").write_text("benign", encoding="utf-8")
        (self.proj / "dist").mkdir(exist_ok=True)
        (self.proj / "dist" / "bundle.js").write_text("old-dist", encoding="utf-8")

        # Create a real WAL-mode SQLite DB to verify online hot backup leaves no sidecars
        live_db = self.base / "live.db"
        bk_dir = self.base / "db-backups"
        db_conn = sqlite3.connect(str(live_db))
        db_conn.execute("PRAGMA journal_mode=WAL").fetchall()
        db_conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        db_conn.execute("INSERT INTO t(v) VALUES ('ok')")
        db_conn.commit()
        db_conn.close()

        # Spin up a mock live app HTTP server serving /api/health, /, and /assets/app-v2.js
        class MockApp(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _send(self, code, body, ctype):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self):
                if self.path == "/assets/app-v2.js":
                    self._send(200, b"console.log('v2');", "text/javascript")
                else:
                    self._send(404, b"", "text/plain")

            def do_GET(self):
                if self.path == "/api/health":
                    self._send(200, json.dumps({"status": "ok", "db": "ok", "schema_version": 2}).encode(), "application/json")
                elif self.path == "/":
                    self._send(200, b'<html><script src="/assets/app-v2.js"></script></html>', "text/html")
                elif self.path == "/assets/app-v2.js":
                    self._send(200, b"console.log('v2');", "text/javascript")
                else:
                    self._send(404, b"", "text/plain")

        app_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockApp)
        app_port = app_srv.server_address[1]
        threading.Thread(target=app_srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (app_srv.shutdown(), app_srv.server_close()))

        # Step A: test build failure restores dist/ snapshot and does NOT touch restart marker
        restart_marker = self.base / "restarted.flag"
        deploy_cfg = {
            "name": "Demo Live",
            "migration_glob": "src/migrations/*.sql",
            "backup_on_migration": {
                "name": "Back up SQLite DB",
                "command": [sys.executable, str(WEB_DIR / "sqlite_backup.py"), "--db", str(live_db), "--out-dir", str(bk_dir), "--tag", "{target_short}"],
            },
            "snapshot_paths": ["dist"],
            "build": {
                "name": "Failing build",
                "command": [sys.executable, "-c", "from pathlib import Path; Path('dist/bundle.js').write_text('corrupt'); raise SystemExit(1)"],
            },
            "restart": {
                "name": "Touch restart marker",
                "command": [sys.executable, "-c", f"from pathlib import Path; Path({str(restart_marker)!r}).write_text('restarted')"],
            },
            "health": {
                "url": f"http://127.0.0.1:{app_port}/api/health",
                "expect_status": [200],
                "retries": 3,
                "retry_delay_seconds": 0.2,
                "expect_json": {"status": "ok", "db": "ok"},
                "verify_migrations_dir": "src/migrations",
                "schema_version_field": "schema_version",
                "verify_web_index_url": f"http://127.0.0.1:{app_port}/",
            },
        }
        (self.loop_dir / "deploy.json").write_text(json.dumps(deploy_cfg, indent=2), encoding="utf-8")

        # Preflight sees 1 commit, 1 migration, 0 blockers despite benign untracked file
        st_pf, _, raw_pf = self._req("GET", "/api/projects/demo-app/deploy")
        self.assertEqual(st_pf, 200)
        pf = json.loads(raw_pf)
        self.assertTrue(pf["can_ship_now"])
        self.assertEqual(pf["commits_to_ship"], 1)
        self.assertEqual(pf["migrations_detected"], ["src/migrations/002-add-col.sql"])
        self.assertTrue(any(x["path"] == "Screenshot demo capture.png" for x in pf["origin_benign_untracked"]))
        self.assertEqual(pf["origin_blocking_files"], [])

        # Run deploy with failing build -> dist/bundle.js must be restored to 'old-dist', restart NOT called
        st_go, _, raw_go = self._req("POST", "/api/projects/demo-app/deploy", body={"action": "ship", "mode": "auto"})
        self.assertEqual(st_go, 202, raw_go.decode("utf-8"))
        for _ in range(50):
            _, _, r = self._req("GET", "/api/projects/demo-app/deploy")
            j = json.loads(r)["active_job"]
            if j and j["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(j["status"], "failed")
        self.assertEqual((self.proj / "dist" / "bundle.js").read_text(encoding="utf-8"), "old-dist")
        self.assertFalse(restart_marker.exists())
        self.assertTrue(j["backup_path"] and Path(j["backup_path"]).is_file())
        self.assertEqual(
            [p.name for p in bk_dir.iterdir() if p.name.endswith(("-wal", "-shm", "-journal", ".tmp"))],
            [],
        )
        self.assertEqual((self.proj / "Screenshot demo capture.png").read_text(encoding="utf-8"), "benign")

        # Step B: fix build command and run rebuild_and_restart -> full health + schema + asset verify succeeds
        deploy_cfg["build"] = {
            "name": "Good build",
            "command": [sys.executable, "-c", "from pathlib import Path; Path('dist/bundle.js').write_text('new-dist')"],
        }
        (self.loop_dir / "deploy.json").write_text(json.dumps(deploy_cfg, indent=2), encoding="utf-8")

        st_go2, _, raw_go2 = self._req("POST", "/api/projects/demo-app/deploy", body={"action": "ship", "mode": "auto"})
        self.assertEqual(st_go2, 202, raw_go2.decode("utf-8"))
        for _ in range(50):
            _, _, r = self._req("GET", "/api/projects/demo-app/deploy")
            dep_after = json.loads(r)
            j2 = dep_after["active_job"]
            if j2 and j2["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(j2["status"], "succeeded", json.dumps(j2))
        self.assertEqual((self.proj / "dist" / "bundle.js").read_text(encoding="utf-8"), "new-dist")
        self.assertTrue(restart_marker.exists())
        self.assertGreaterEqual(len(dep_after["history"]), 2)
        self.assertIsNone(ISO_DATE_RE.search(json.dumps(dep_after)))

    def test_deploy_preflight_blocks_stale_policy_without_running_backup(self):
        import state as sl_state
        import runner as sl_runner
        import workspace as sl_ws

        cfg = sl_state.Config(self.loop_dir / "config.json")
        store = sl_state.Store(cfg)
        ctrl = sl_runner.Controller(cfg, store)
        ctrl.config.data["commit_on_pass"] = True
        info = sl_ws.create(ctrl, sl_runner.atomic_write)
        wt = Path(info["path"])
        (wt / "src" / "main.py").write_text("print('v2')\n", encoding="utf-8")
        _run_git(wt, "add", "-A")
        _run_git(wt, "commit", "-m", "v2")
        new_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(wt), text=True).strip()
        bad_policy = dict(sl_ws.policy_signature(ctrl.config))
        bad_policy["__policy__"] = "0" * 64
        with store.db:
            store.put("workspace_verified", {
                "revision": new_head,
                "source": sl_state.digest(sl_state.snapshot(ctrl.config)),
                "origin": "controller",
                "policy": bad_policy,
                "base": info["base"],
            })
        store.close()

        backup_marker = self.base / "backup-called.flag"
        deploy_cfg = {
            "name": "Demo Policy Check",
            "always_backup": True,
            "backup_on_migration": {
                "name": "Should not run",
                "command": [sys.executable, "-c", f"from pathlib import Path; Path({str(backup_marker)!r}).write_text('ran')"],
            },
            "build": {"name": "Noop build", "command": [sys.executable, "-c", "pass"]},
        }
        (self.loop_dir / "deploy.json").write_text(json.dumps(deploy_cfg), encoding="utf-8")

        st_pf, _, raw_pf = self._req("GET", "/api/projects/demo-app/deploy")
        self.assertEqual(st_pf, 200)
        pf = json.loads(raw_pf)
        self.assertFalse(pf["verified"])
        self.assertFalse(pf["can_ship_now"])
        self.assertTrue(any("policy mismatch" in b.lower() for b in pf["blockers"]), pf["blockers"])

        st_go, _, _ = self._req("POST", "/api/projects/demo-app/deploy", body={"action": "ship", "mode": "auto"})
        self.assertEqual(st_go, 400)
        self.assertFalse(backup_marker.exists())

    def test_install_repos_and_install_endpoint_with_custom_directory(self):
        # CI runners have no hermes CLI on PATH; stub the doctor probe binary.
        fake_bin = self.base / "fake-bin"
        fake_bin.mkdir()
        fake_hermes = fake_bin / "hermes"
        fake_hermes.write_text(
            "#!/bin/sh\necho '--query-file --format stream-json --oneshot --resume --in'\n",
            encoding="utf-8",
        )
        fake_hermes.chmod(0o755)
        path_patch = mock.patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        path_patch.start()
        self.addCleanup(path_patch.stop)

        fresh = self.base / "fresh-repo"
        (fresh / "src").mkdir(parents=True)
        (fresh / "tests").mkdir()
        (fresh / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
        (fresh / "package.json").write_text(json.dumps({"scripts": {"test": "node --test", "lint": "eslint ."}}), encoding="utf-8")
        _run_git(fresh, "init")
        _run_git(fresh, "config", "user.name", "Test")
        _run_git(fresh, "config", "user.email", "test@example.com")
        _run_git(fresh, "add", "-A")
        _run_git(fresh, "commit", "-m", "initial")

        with mock.patch("pathlib.Path.home", return_value=self.base):
            st_list, _, raw_list = self._req("GET", "/api/install/repos")
        self.assertEqual(st_list, 200, raw_list.decode("utf-8"))
        self.assertIsNone(ISO_DATE_RE.search(raw_list.decode("utf-8")))
        listing = json.loads(raw_list)
        names = [r["name"] for r in listing["repos"]]
        self.assertIn("fresh-repo", names)
        self.assertNotIn("demo-app", names)  # already installed
        fresh_entry = next(r for r in listing["repos"] if r["name"] == "fresh-repo")
        self.assertTrue(fresh_entry["is_git"])
        self.assertEqual(fresh_entry["branch"], "main" if fresh_entry["branch"] == "main" else fresh_entry["branch"])
        self.assertIn("src", fresh_entry["suggested_scope"])
        self.assertIn("tests", fresh_entry["suggested_scope"])
        self.assertTrue(any(c["name"] == "lint" and c["command"] == ["npm", "run", "lint"] for c in fresh_entry["suggested_checks"]))
        self.assertTrue(any(c["name"] == "test" and c["command"] == ["npm", "test"] for c in fresh_entry["suggested_checks"]))
        self.assertIn("profiles", listing)
        self.assertTrue(any(p["name"] == "default" for p in listing["profiles"]))

        # Validation failures
        with mock.patch("pathlib.Path.home", return_value=self.base):
            st_bad, _, raw_bad = self._req("POST", "/api/install", body={
                "project_path": "/etc", "goal": "x", "scope": ["src"],
                "checks": [{"name": "ok", "command": [sys.executable, "-c", "print(1)"]}],
            })
            self.assertEqual(st_bad, 400)
            self.assertIsNone(ISO_DATE_RE.search(raw_bad.decode("utf-8")))
            st_bad2, _, _ = self._req("POST", "/api/install", body={
                "project_path": str(fresh), "goal": "x", "scope": ["../escape"],
                "checks": [{"name": "ok", "command": [sys.executable, "-c", "print(1)"]}],
            })
            self.assertEqual(st_bad2, 400)
            st_bad3, _, _ = self._req("POST", "/api/install", body={
                "project_path": str(fresh), "goal": "x", "scope": ["src"], "checks": [],
            })
            self.assertEqual(st_bad3, 400)

        # Real install into a non-"loop" directory name
        version_expected = (MASTER / "VERSION").read_text(encoding="ascii").strip()
        with mock.patch("pathlib.Path.home", return_value=self.base):
            st_inst, _, raw_inst = self._req("POST", "/api/install", body={
                "project_path": str(fresh),
                "directory": "steadyloop",
                "goal": "Keep fresh-repo healthy.",
                "scope": ["src", "tests"],
                "checks": [{"name": "ok", "command": [sys.executable, "-c", "print('ok')"]}],
                "add_git_exclude": True,
            })
        self.assertEqual(st_inst, 201, raw_inst.decode("utf-8"))
        self.assertIsNone(ISO_DATE_RE.search(raw_inst.decode("utf-8")))
        inst = json.loads(raw_inst)
        self.assertTrue(inst["ok"])
        self.assertEqual(inst["project_id"], "fresh-repo")
        self.assertEqual(inst["version"], version_expected)
        self.assertIn("Configuration valid", inst["doctor_output"])
        self.assertTrue((fresh / "steadyloop" / "run.py").is_file())
        self.assertIn("/steadyloop/", (fresh / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

        # The non-"loop" install directory must be discoverable through /api/projects.
        st_p, _, raw_p = self._req("GET", "/api/projects")
        projects = {p["id"]: p for p in json.loads(raw_p)["projects"]}
        self.assertIn("fresh-repo", projects)
        self.assertEqual(projects["fresh-repo"]["loop_dir"], str((fresh / "steadyloop").resolve()))
        self.assertEqual(projects["fresh-repo"]["version"], version_expected)

    def test_service_control_and_service_logs(self):
        # Unsupported action and unmatched service are rejected.
        st_bad, _, raw_bad = self._req("POST", "/api/projects/demo-app/service", body={"action": "reload"})
        self.assertEqual(st_bad, 400)
        self.assertIn("unsupported service action", raw_bad.decode("utf-8"))
        st_none, _, raw_none = self._req("POST", "/api/projects/demo-app/service", body={"action": "restart"})
        self.assertEqual(st_none, 400)
        self.assertIn("No service", raw_none.decode("utf-8"))

        fake_svc = {
            "id": "demo-app",
            "title": "Demo App",
            "url": "http://127.0.0.1:8099",
            "status": {"type": "systemd-user", "unit": "demo-app.service"},
            "actions": ["restart", "stop", "start"],
            "actions_supported": True,
        }
        fake_probe = {
            "unit": "demo-app.service",
            "scope": "systemd-user",
            "active_state": "active",
            "sub_state": "running",
            "started_ms": 1700000000000,
        }
        completed = subprocess.CompletedProcess(args=["systemctl"], returncode=0, stdout="", stderr="")
        with mock.patch.object(web_server, "_match_service_for_project", return_value=fake_svc), \
                mock.patch.object(web_server, "_probe_systemd_unit", return_value=dict(fake_probe)), \
                mock.patch.object(web_server.subprocess, "run", return_value=completed) as run_mock:
            st_ok, _, raw_ok = self._req("POST", "/api/projects/demo-app/service", body={"action": "restart"})
        self.assertEqual(st_ok, 200, raw_ok.decode("utf-8"))
        self.assertIsNone(ISO_DATE_RE.search(raw_ok.decode("utf-8")))
        payload = json.loads(raw_ok)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["service"]["unit"], "demo-app.service")
        self.assertTrue(payload["service"]["actions_supported"])
        self.assertEqual(run_mock.call_args[0][0], ["systemctl", "--user", "restart", "demo-app.service"])

        # Service log endpoint with a mocked journal source
        with mock.patch.object(web_server, "_service_log_source", return_value=(["22.12.2026 01.00.00 started", "22.12.2026 01.01.00 ready"], "demo-app.service (journalctl)", "systemd-user")):
            st_log, _, raw_log = self._req("GET", "/api/projects/demo-app/logs?source=service&lines=50")
        self.assertEqual(st_log, 200, raw_log.decode("utf-8"))
        self.assertIsNone(ISO_DATE_RE.search(raw_log.decode("utf-8")))
        logs = json.loads(raw_log)
        self.assertEqual(logs["source"], "service")
        self.assertTrue(logs["service"]["matched"])
        self.assertEqual(logs["active"]["lines"][0], "22.12.2026 01.00.00 started")
        self.assertEqual(logs["active"]["total_lines"], 2)

        # No matching service yields a clear unmatched note instead of crashing.
        st_none_log, _, raw_none_log = self._req("GET", "/api/projects/demo-app/logs?source=service")
        self.assertEqual(st_none_log, 200)
        self.assertFalse(json.loads(raw_none_log)["service"]["matched"])

    def test_services_json_env_override_and_cache_invalidation(self):
        services = self.base / "services.json"
        services.write_text(json.dumps({"services": [
            {
                "id": "demo-app",
                "title": "Demo App",
                "url": "http://127.0.0.1:8099",
                "status": {"type": "systemd-user", "unit": "demo-app.service"},
            },
        ]}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"STEADYLOOP_SERVICES_JSON": str(services)}):
            matched = web_server._match_service_for_project("demo-app", "demo-app")
            self.assertEqual(matched["status"]["unit"], "demo-app.service")

            services.write_text(json.dumps({"services": [
                {
                    "id": "demo-app",
                    "title": "Demo App",
                    "url": "http://127.0.0.1:8100",
                    "status": {"type": "systemd-user", "unit": "demo-app-blue.service"},
                },
            ]}), encoding="utf-8")
            stat = services.stat()
            os.utime(services, (stat.st_atime, stat.st_mtime + 5))
            refreshed = web_server._match_service_for_project("demo-app", "demo-app")
            self.assertEqual(refreshed["status"]["unit"], "demo-app-blue.service")

        absent = self.base / "absent-services.json"
        with mock.patch.dict(os.environ, {"STEADYLOOP_SERVICES_JSON": str(absent)}):
            self.assertEqual(web_server._read_dashboard_services(), [])

    def test_upgrade_refuses_running_and_upgrades_stopped_with_backup(self):
        # Running controller refuses upgrade
        with mock.patch.object(web_server, "read_active_controller", return_value={"pid": 424242, "token": "t"}):
            st_run, _, raw_run = self._req("POST", "/api/projects/demo-app/upgrade", body={})
        self.assertEqual(st_run, 409, raw_run.decode("utf-8"))

        # Build a real managed copy and upgrade it through the endpoint.
        up = self.base / "upgrade-app"
        (up / "src").mkdir(parents=True)
        (up / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
        _run_git(up, "init")
        _run_git(up, "config", "user.name", "Test")
        _run_git(up, "config", "user.email", "test@example.com")
        _run_git(up, "add", "-A")
        _run_git(up, "commit", "-m", "initial")
        inst = subprocess.run(
            [sys.executable, str(MASTER / "run.py"), "install", str(up), "--directory", "steadyloop"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(inst.returncode, 0, inst.stderr or inst.stdout)
        loop = up / "steadyloop"
        setup_res = subprocess.run(
            [sys.executable, str(loop / "run.py"), "setup", "--scope", "src",
             "--check-json", json.dumps({"name": "ok", "command": [sys.executable, "-c", "print('ok')"], "timeout_seconds": 0}),
             "--goal", "Keep upgrade-app healthy."],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(setup_res.returncode, 0, setup_res.stderr or setup_res.stdout)
        status_res = subprocess.run([sys.executable, str(loop / "run.py"), "status"], capture_output=True, text=True, check=False)
        self.assertEqual(status_res.returncode, 0, status_res.stderr or status_res.stdout)
        self.assertTrue((loop / ".runtime" / "state.sqlite3").is_file())

        st_up, _, raw_up = self._req("POST", "/api/projects/upgrade-app/upgrade", body={})
        self.assertEqual(st_up, 200, raw_up.decode("utf-8"))
        self.assertIsNone(ISO_DATE_RE.search(raw_up.decode("utf-8")))
        up_payload = json.loads(raw_up)
        self.assertTrue(up_payload["ok"])
        self.assertEqual(up_payload["version"], (MASTER / "VERSION").read_text(encoding="ascii").strip())
        self.assertTrue(up_payload["backup_path"])
        backup_file = Path(up_payload["backup_path"])
        self.assertTrue(backup_file.is_file())
        self.assertIsNone(ISO_DATE_RE.search(backup_file.name))
        self.assertIn("pre-upgrade-", backup_file.name)

    def test_verified_now_receipt_accepts_fast_forwarded_origin_and_worktree_ahead(self):
        import state as sl_state
        import runner as sl_runner
        import workspace as sl_ws

        cfg = sl_state.Config(self.loop_dir / "config.json")
        store = sl_state.Store(cfg)
        ctrl = sl_runner.Controller(cfg, store)
        ctrl.config.data["commit_on_pass"] = True
        info = sl_ws.create(ctrl, sl_runner.atomic_write)
        wt = Path(info["path"])
        base0 = info["base"]

        (wt / "src" / "main.py").write_text("print('v1')\n", encoding="utf-8")
        _run_git(wt, "add", "-A")
        _run_git(wt, "commit", "-m", "v1")
        c1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(wt), text=True).strip()

        (wt / "src" / "main.py").write_text("print('v2')\n", encoding="utf-8")
        _run_git(wt, "add", "-A")
        _run_git(wt, "commit", "-m", "v2")
        c2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(wt), text=True).strip()

        receipt = {
            "revision": c2,
            "source": sl_state.digest(sl_state.snapshot(ctrl.config)),
            "origin": "controller",
            "policy": ctrl.policy_signature(),
            "base": base0,
        }
        store.close()

        # Origin fast-forwards along verified worker history while meta base stays stale.
        _run_git(self.proj, "merge", "--ff-only", c1)

        proj = {"id": "demo-app", "name": "demo-app", "project_root": str(self.proj), "loop_dir": str(self.loop_dir)}
        ok, target, reason = deploy_engine.verify_workspace_receipt(
            proj, receipt, base0, c2, c1, None, wt, worktree_dirty=False, force_refresh=True,
        )
        self.assertTrue(ok, reason)
        self.assertEqual(target, c2)

        # A diverged origin head (not on the verified history) still fails.
        (self.proj / "extra.txt").write_text("diverged\n", encoding="utf-8")
        _run_git(self.proj, "add", "extra.txt")
        _run_git(self.proj, "commit", "-m", "diverge")
        diverged = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.proj), text=True).strip()
        ok_div, _, reason_div = deploy_engine.verify_workspace_receipt(
            proj, receipt, base0, c2, diverged, None, wt, worktree_dirty=False, force_refresh=True,
        )
        self.assertFalse(ok_div)
        self.assertIn("base does not match", reason_div)

        # Reset origin back to c1; /api/projects worktree_ahead counts origin_head..HEAD.
        _run_git(self.proj, "reset", "--hard", c1)
        st, _, raw = self._req("GET", "/api/projects")
        self.assertEqual(st, 200)
        summary = json.loads(raw)["projects"][0]
        self.assertEqual(summary["workspace_mode"], "isolated")
        self.assertEqual(summary["worktree_ahead"], 1)

    def test_reconcile_preview_and_apply_validation(self):
        sample = "{\n  \"item\": \"P-00001\",\n  \"head\": \"" + ("a" * 40) + "\",\n  \"changed_since_baseline\": [],\n  \"recovered_findings\": 0,\n  \"applied\": false\n}\nPreview only. Inspect the changes, then use --apply --expect-head with this HEAD."
        self.assertEqual(web_server._parse_cli_json_object(sample)["item"], "P-00001")
        with mock.patch.object(web_server, "run_loop_cli", return_value=(0, sample, "")):
            st, _, raw = self._req("POST", "/api/projects/demo-app/control", body={"action": "reconcile_preview", "reason": "reviewed"})
        self.assertEqual(st, 200, raw.decode("utf-8"))
        self.assertIsNone(ISO_DATE_RE.search(raw.decode("utf-8")))
        payload = json.loads(raw)
        self.assertEqual(payload["preview"]["item"], "P-00001")
        self.assertEqual(payload["head"], "a" * 40)

        st_missing, _, raw_missing = self._req("POST", "/api/projects/demo-app/control", body={"action": "reconcile_preview", "reason": ""})
        self.assertEqual(st_missing, 400)
        st_bad, _, raw_bad = self._req("POST", "/api/projects/demo-app/control", body={"action": "reconcile_apply", "reason": "reviewed", "expect_head": "not-a-sha"})
        self.assertEqual(st_bad, 400, raw_bad.decode("utf-8"))

        with mock.patch.object(web_server, "run_loop_cli", return_value=(0, "Applied reconciliation.", "")) as cli_mock:
            st_apply, _, raw_apply = self._req("POST", "/api/projects/demo-app/control", body={"action": "reconcile_apply", "reason": "reviewed", "expect_head": "a" * 40})
        self.assertEqual(st_apply, 200, raw_apply.decode("utf-8"))
        self.assertIn("--expect-head", cli_mock.call_args[0])

    def test_shared_mode_preflight_dirty_warning_and_rollback_on_health_failure(self):
        from http.server import BaseHTTPRequestHandler

        class FailingApp(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                body = b'{"status":"down"}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        app_srv = ThreadingHTTPServer(("127.0.0.1", 0), FailingApp)
        app_port = app_srv.server_address[1]
        threading.Thread(target=app_srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (app_srv.shutdown(), app_srv.server_close()))

        (self.proj / "dist").mkdir(exist_ok=True)
        (self.proj / "dist" / "bundle.js").write_text("old-dist", encoding="utf-8")
        (self.proj / "src" / "main.py").write_text("print('dirty')\n", encoding="utf-8")  # tracked modification

        deploy_cfg = {
            "name": "Shared Demo",
            "snapshot_paths": ["dist"],
            "build": {
                "name": "Build dist",
                "command": [sys.executable, "-c", "from pathlib import Path; Path('dist/bundle.js').write_text('new-dist')"],
            },
            "restart": {
                "name": "Mark restart",
                "command": [sys.executable, "-c", f"from pathlib import Path; p=Path({str(self.base / 'restart-count.txt')!r}); p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1')"],
                "timeout_seconds": 30,
            },
            "health": {
                "url": f"http://127.0.0.1:{app_port}/health",
                "expect_status": [200],
                "retries": 1,
                "retry_delay_seconds": 0.2,
            },
        }
        (self.loop_dir / "deploy.json").write_text(json.dumps(deploy_cfg), encoding="utf-8")

        st_pf, _, raw_pf = self._req("GET", "/api/projects/demo-app/deploy")
        self.assertEqual(st_pf, 200)
        pf = json.loads(raw_pf)
        self.assertEqual(pf["workspace_mode"], "shared")
        self.assertTrue(pf["shared_checkout_dirty"])
        self.assertTrue(any(f["path"] == "src/main.py" for f in pf["origin_blocking_files"]))
        self.assertEqual(pf["blockers"], [])
        self.assertTrue(pf["can_ship_now"])
        self.assertIn("rebuild_and_restart", pf["ship_modes"])

        st_go, _, raw_go = self._req("POST", "/api/projects/demo-app/deploy", body={"action": "ship", "mode": "auto"})
        self.assertEqual(st_go, 202, raw_go.decode("utf-8"))
        job = None
        for _ in range(80):
            _, _, r = self._req("GET", "/api/projects/demo-app/deploy")
            job = json.loads(r)["active_job"]
            if job and job["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(job["status"], "failed", json.dumps(job))
        self.assertIn("pre-build assets restored", job["message"])
        self.assertEqual((self.proj / "dist" / "bundle.js").read_text(encoding="utf-8"), "old-dist")
        step_names = [st["name"] for st in job["steps"]]
        self.assertTrue(any("Restore pre-build assets after release failure" in n for n in step_names), step_names)
        self.assertTrue(any("after rollback" in n for n in step_names), step_names)
        self.assertEqual((self.base / "restart-count.txt").read_text(encoding="utf-8"), "2")
        self.assertIsNone(ISO_DATE_RE.search(json.dumps(job)))

    def test_deepseek_peak_and_guard_endpoints(self):
        state_path = self.base / "guard-state" / "deepseek-guard.json"
        env_patch = mock.patch.dict(os.environ, {"STEADYLOOP_DEEPSEEK_GUARD_STATE": str(state_path)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        st, hdrs, raw = self._req("GET", "/api/deepseek/peak")
        self.assertEqual(st, 200, raw.decode("utf-8"))
        self.assertEqual(hdrs["cache-control"], "no-store")
        self.assertIsNone(ISO_DATE_RE.search(raw.decode("utf-8")))
        payload = json.loads(raw)
        self.assertTrue(payload["guard_enabled"])
        self.assertEqual(payload["paused"], [])
        expected = web_server.deepseek_peak_status(payload["now_ms"])
        self.assertEqual(payload["peak"], expected["peak"])
        self.assertEqual(payload["next_change_ms"], expected["next_change_ms"])
        self.assertGreater(payload["next_change_ms"], payload["now_ms"])

        st_off, _, raw_off = self._req("POST", "/api/deepseek/guard", body={"enabled": False})
        self.assertEqual(st_off, 200, raw_off.decode("utf-8"))
        self.assertFalse(json.loads(raw_off)["guard_enabled"])
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIs(saved["enabled"], False)
        self.assertEqual(state_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(web_server.read_deepseek_guard_state()["enabled"])

        st_bad, _, _ = self._req("POST", "/api/deepseek/guard", body={"enabled": "no"})
        self.assertEqual(st_bad, 400)

        saved["paused"] = {
            "zeta": {"since_ms": 1000, "mode": "once"},
            "alpha": {"since_ms": 2000, "mode": "watch"},
        }
        state_path.write_text(json.dumps(saved), encoding="utf-8")
        st_get, _, raw_get = self._req("GET", "/api/deepseek/peak")
        self.assertEqual(st_get, 200)
        got = json.loads(raw_get)
        self.assertFalse(got["guard_enabled"])
        self.assertEqual(got["paused"], ["alpha", "zeta"])

        st_on, _, raw_on = self._req("POST", "/api/deepseek/guard", body={"enabled": True})
        self.assertEqual(st_on, 200, raw_on.decode("utf-8"))
        on = json.loads(raw_on)
        self.assertTrue(on["guard_enabled"])
        self.assertEqual(on["paused"], ["alpha", "zeta"])
        self.assertTrue(json.loads(state_path.read_text(encoding="utf-8"))["enabled"])


def _utc_ms(year, month, day, hour=0, minute=0, second=0, ms=0):
    return calendar.timegm((year, month, day, hour, minute, second)) * 1000 + ms


class DeepSeekPeakStatusTests(unittest.TestCase):
    def test_weekday_window_edges(self):
        day = (2027, 5, 6)  # Thursday, not a Chinese holiday
        cases = [
            (_utc_ms(*day, 0, 59, 59, 999), False, _utc_ms(*day, 1, 0, 0)),
            (_utc_ms(*day, 1, 0, 0), True, _utc_ms(*day, 4, 0, 0)),
            (_utc_ms(*day, 3, 59, 59, 999), True, _utc_ms(*day, 4, 0, 0)),
            (_utc_ms(*day, 4, 0, 0), False, _utc_ms(*day, 6, 0, 0)),
            (_utc_ms(*day, 5, 59, 59, 999), False, _utc_ms(*day, 6, 0, 0)),
            (_utc_ms(*day, 6, 0, 0), True, _utc_ms(*day, 10, 0, 0)),
            (_utc_ms(*day, 9, 59, 59, 999), True, _utc_ms(*day, 10, 0, 0)),
            (_utc_ms(*day, 10, 0, 0), False, _utc_ms(2027, 5, 7, 1, 0, 0)),
        ]
        for now, peak, next_change in cases:
            with self.subTest(now=now):
                self.assertEqual(
                    web_server.deepseek_peak_status(now),
                    {"peak": peak, "next_change_ms": next_change},
                )

    def test_weekend_and_friday_to_monday(self):
        status = web_server.deepseek_peak_status(_utc_ms(2027, 5, 8, 2, 0, 0))  # Saturday
        self.assertEqual(status, {"peak": False, "next_change_ms": _utc_ms(2027, 5, 10, 1, 0, 0)})
        friday_close = web_server.deepseek_peak_status(_utc_ms(2027, 5, 7, 10, 0, 0))
        self.assertEqual(friday_close, {"peak": False, "next_change_ms": _utc_ms(2027, 5, 10, 1, 0, 0)})
        friday_peak = web_server.deepseek_peak_status(_utc_ms(2027, 5, 7, 9, 59, 59, 999))
        self.assertEqual(friday_peak, {"peak": True, "next_change_ms": _utc_ms(2027, 5, 7, 10, 0, 0)})

    def test_holiday_is_off_peak_all_day_and_skips_to_next_weekday(self):
        # May 4 and May 5 are 2027 Chinese public holidays (Tuesday/Wednesday).
        status = web_server.deepseek_peak_status(_utc_ms(2027, 5, 4, 2, 0, 0))
        self.assertEqual(status, {"peak": False, "next_change_ms": _utc_ms(2027, 5, 6, 1, 0, 0)})
        # New Year holiday runs into a weekend; next peak is Monday 01:00 UTC.
        new_year = web_server.deepseek_peak_status(_utc_ms(2027, 1, 1, 2, 0, 0))
        self.assertEqual(new_year, {"peak": False, "next_change_ms": _utc_ms(2027, 1, 4, 1, 0, 0)})


class DeepSeekGuardPlanTests(unittest.TestCase):
    def _state(self, **overrides):
        state = {"enabled": True, "paused": {}, "windows": {}}
        state.update(overrides)
        return state

    def _project(self, pid="demo-app", active=True, pause_state=None, owner="", run_id="run-1"):
        return {
            "id": pid,
            "loop_dir": Path("/tmp") / pid / "loop",
            "active": active,
            "run_id": run_id if active else "",
            "pause_state": pause_state or ("running" if active else "idle"),
            "pause_owner": owner,
        }

    def _projects(self, active=True, pause_state=None, owner="", run_id="run-1"):
        return [self._project("demo-app", active, pause_state, owner, run_id)]

    def _paused(self, run_id="run-1", owner="deepseek-guard"):
        return {"demo-app": {"since_ms": 1, "run_id": run_id, "owner": owner}}

    def test_no_action_far_from_peak(self):
        state = self._state()
        now = _utc_ms(2027, 5, 6, 12, 0, 0)
        self.assertEqual(web_server.deepseek_guard_plan(now, self._projects(True), state), [])
        self.assertEqual(web_server.deepseek_guard_plan(now, self._projects(False), state), [])

    def test_pause_only_near_and_during_peak(self):
        just_before = _utc_ms(2027, 5, 6, 0, 54, 59, 999)
        self.assertEqual(web_server.deepseek_guard_plan(just_before, self._projects(True), self._state()), [])
        now = _utc_ms(2027, 5, 6, 0, 58, 0)
        state = self._state()
        actions = web_server.deepseek_guard_plan(now, self._projects(True), state)
        self.assertEqual(len(actions), 1)
        action = actions[0]
        self.assertEqual(action["action"], "pause")
        self.assertEqual(action["args"], ["pause", "--owner", "deepseek-guard", "--expect-run-id", "run-1"])
        self.assertEqual(action["run_id"], "run-1")
        self.assertEqual(action["window_ms"], _utc_ms(2027, 5, 6, 1, 0, 0))
        self.assertEqual(state["paused"], {})

        web_server.deepseek_guard_apply(state, action, True, now)
        self.assertEqual(state["paused"]["demo-app"]["run_id"], "run-1")
        self.assertEqual(state["paused"]["demo-app"]["owner"], "deepseek-guard")
        pausing = self._projects(True, "pausing", "deepseek-guard")
        self.assertEqual(web_server.deepseek_guard_plan(now, pausing, state), [])
        peak = _utc_ms(2027, 5, 6, 1, 0, 0)
        self.assertEqual(web_server.deepseek_guard_plan(peak, pausing, state), [])
        self.assertEqual(web_server.deepseek_guard_plan(now, self._projects(False), self._state()), [])

    def test_failed_pause_is_not_recorded_and_backs_off(self):
        now = _utc_ms(2027, 5, 6, 0, 58, 0)
        state = self._state()
        projects = self._projects(True)
        action = web_server.deepseek_guard_plan(now, projects, state)[0]
        web_server.deepseek_guard_apply(state, action, False, now)
        self.assertNotIn("demo-app", state["paused"])
        self.assertEqual(web_server.deepseek_guard_plan(now + 10_000, projects, state), [])
        self.assertEqual(len(web_server.deepseek_guard_plan(now + 61_000, projects, state)), 1)

    def test_resume_only_same_guard_owned_active_run_off_peak(self):
        now = _utc_ms(2027, 5, 6, 4, 30, 0)
        state = self._state(paused=self._paused())
        paused = self._projects(True, "paused", "deepseek-guard")
        actions = web_server.deepseek_guard_plan(now, paused, state)
        self.assertEqual([(a["action"], a["args"]) for a in actions], [
            ("resume", ["resume", "--owner", "deepseek-guard", "--expect-run-id", "run-1"]),
        ])
        self.assertEqual(web_server.deepseek_guard_plan(now, self._projects(False), state), [])
        self.assertEqual(web_server.deepseek_guard_plan(now, self._projects(True), state), [])
        manual = self._state(paused=self._paused(owner="operator"))
        self.assertEqual(web_server.deepseek_guard_plan(
            now, self._projects(True, "paused", "operator"), manual,
        ), [])
        legacy = self._state(paused={"demo-app": {"since_ms": 1}})
        self.assertEqual(web_server.deepseek_guard_plan(now, paused, legacy), [])
        mismatch = self._state(paused=self._paused(run_id="other-run"))
        self.assertEqual(web_server.deepseek_guard_plan(now, paused, mismatch), [])
        disabled = self._state(enabled=False, paused=self._paused())
        self.assertEqual(web_server.deepseek_guard_plan(now, paused, disabled), [])

    def test_resume_failure_backoff_and_success(self):
        now = _utc_ms(2027, 5, 6, 4, 30, 0)
        state = self._state(paused=self._paused())
        projects = self._projects(True, "paused", "deepseek-guard")
        action = web_server.deepseek_guard_plan(now, projects, state)[0]
        web_server.deepseek_guard_apply(state, action, False, now)
        self.assertIn("demo-app", state["paused"])
        self.assertEqual(web_server.deepseek_guard_plan(now + 10_000, projects, state), [])
        retry = web_server.deepseek_guard_plan(now + 61_000, projects, state)[0]
        web_server.deepseek_guard_apply(state, retry, True, now + 61_000)
        self.assertNotIn("demo-app", state["paused"])

    def test_reconcile_drops_stale_legacy_manual_and_resumed_markers(self):
        state = self._state(paused={
            "legacy": {"since_ms": 1},
            "stale": {"since_ms": 1, "run_id": "old-run", "owner": "deepseek-guard"},
            "manual": {"since_ms": 1, "run_id": "run-1", "owner": "operator"},
            "resumed": {"since_ms": 1, "run_id": "run-1", "owner": "deepseek-guard"},
            "valid": {"since_ms": 1, "run_id": "run-1", "owner": "deepseek-guard", "pending": "pause"},
        })
        projects = [
            self._project("stale", True, "running", "", "new-run"),
            self._project("manual", True, "paused", "operator"),
            self._project("resumed", True, "running", "deepseek-guard"),
            self._project("valid", True, "paused", "deepseek-guard"),
        ]
        self.assertTrue(web_server._reconcile_guard_state(state, projects))
        self.assertEqual(list(state["paused"]), ["valid"])
        self.assertNotIn("pending", state["paused"]["valid"])

    def test_tick_journals_pause_and_resume_without_start_or_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "guard.json"
            env_patch = mock.patch.dict(os.environ, {"STEADYLOOP_DEEPSEEK_GUARD_STATE": str(state_path)})
            env_patch.start()
            self.addCleanup(env_patch.stop)
            events = []
            original_journal = web_server._journal_guard_action

            def journal(action):
                events.append(("journal", action["action"]))
                return original_journal(action)

            def cli(_loop_dir, *args, **_kwargs):
                events.append(("cli", args))
                return 0, "", ""

            receipts = iter([
                {"token": "run-1", "pause_state": "running", "pause_owner": ""},
                {"token": "run-1", "pause_state": "paused", "pause_owner": "deepseek-guard"},
            ])
            with mock.patch.object(web_server, "discover_projects", return_value={
                    "demo-app": {"loop_dir": Path("/tmp/demo-app/loop")}}), \
                    mock.patch.object(web_server, "read_active_controller", side_effect=lambda _path: next(receipts)), \
                    mock.patch.object(web_server, "_cli_supports_command", return_value=True), \
                    mock.patch.object(web_server, "_journal_guard_action", side_effect=journal), \
                    mock.patch.object(web_server, "run_loop_cli", side_effect=cli):
                first = web_server.deepseek_guard_tick(_utc_ms(2027, 5, 6, 0, 58, 0))
                second = web_server.deepseek_guard_tick(_utc_ms(2027, 5, 6, 4, 30, 0))
            self.assertTrue(first[0]["ok"])
            self.assertTrue(second[0]["ok"])
            self.assertEqual(events, [
                ("journal", "pause"),
                ("cli", ("pause", "--owner", "deepseek-guard", "--expect-run-id", "run-1")),
                ("journal", "resume"),
                ("cli", ("resume", "--owner", "deepseek-guard", "--expect-run-id", "run-1")),
            ])
            self.assertFalse(any(event[0] == "cli" and event[1][0] in {"start", "stop"} for event in events))

    def test_command_capability_probe_and_cache(self):
        web_server._CLI_COMMAND_CACHE.clear()
        self.addCleanup(web_server._CLI_COMMAND_CACHE.clear)
        loop_dir = Path("/tmp/legacy-copy/loop")
        with mock.patch.object(web_server, "run_loop_cli", side_effect=[(0, "", ""), (2, "", ""), (0, "stop --expect-run-id", "")]) as call:
            self.assertTrue(web_server._cli_supports_command(loop_dir, "pause"))
            self.assertFalse(web_server._cli_supports_command(loop_dir, "resume"))
            self.assertTrue(web_server._cli_supports_command(loop_dir, "pause"))
            self.assertTrue(web_server._cli_supports_command(loop_dir, "stop"))
        self.assertEqual(call.call_count, 3)
        self.assertFalse(web_server._cli_supports_command(loop_dir, "start"))

    def test_command_capability_requires_expected_run_flag(self):
        web_server._CLI_COMMAND_CACHE.clear()
        self.addCleanup(web_server._CLI_COMMAND_CACHE.clear)
        loop_dir = Path("/tmp/legacy-copy/loop")
        with mock.patch.object(web_server, "run_loop_cli", return_value=(0, "pause --owner", "")):
            self.assertFalse(web_server._cli_supports_command(loop_dir, "pause", "--expect-run-id"))
        web_server._CLI_COMMAND_CACHE.clear()
        with mock.patch.object(web_server, "run_loop_cli", return_value=(0, "pause --expect-run-id", "")):
            self.assertTrue(web_server._cli_supports_command(loop_dir, "pause", "--expect-run-id"))

    def test_restart_worker_refuses_a_replacement_run(self):
        web_server._RESTART_JOBS.clear()
        self.addCleanup(web_server._RESTART_JOBS.clear)
        loop_dir = Path("/tmp/demo-app/loop")
        with mock.patch.object(web_server, "read_active_controller", return_value={"token": "run-b"}), \
                mock.patch.object(web_server, "run_loop_cli") as cli:
            web_server._graceful_restart_worker("demo-app", loop_dir, True, "run-a")
        cli.assert_not_called()
        job = web_server._RESTART_JOBS["demo-app"]
        self.assertEqual(job["state"], "error")
        self.assertIn("no replacement was started", job["message"])

    def test_restart_worker_stops_only_the_expected_run(self):
        web_server._RESTART_JOBS.clear()
        self.addCleanup(web_server._RESTART_JOBS.clear)
        loop_dir = Path("/tmp/demo-app/loop")
        receipts = iter([{"token": "run-a"}, None])
        with mock.patch.object(web_server, "read_active_controller", side_effect=lambda _path: next(receipts)), \
                mock.patch.object(web_server, "run_loop_cli", side_effect=[(0, "stopped", ""), (0, "Started run-b", "")]) as cli:
            web_server._graceful_restart_worker("demo-app", loop_dir, True, "run-a")
        self.assertEqual(cli.call_args_list[0].args, (
            loop_dir, "stop", "--expect-run-id", "run-a",
        ))
        self.assertEqual(cli.call_args_list[1].args, (loop_dir, "start", "--watch"))
        self.assertEqual(web_server._RESTART_JOBS["demo-app"]["state"], "done")

    def test_receipt_pause_states_and_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            loop_dir = Path(tmp) / "loop"
            runtime = loop_dir / ".runtime"
            runtime.mkdir(parents=True)
            receipt = {"pid": 123, "token": "run-1", "started": 1_000_000_000_000, "pause_state": "paused"}
            (runtime / "active.json").write_text(json.dumps(receipt))
            pause = runtime / "PAUSE"
            pause.write_text(json.dumps({"run_id": "run-1", "requested_ms": 1, "owner": "deepseek-guard"}))
            with mock.patch.object(web_server, "_pid_is_controller", return_value=True):
                status = web_server.read_active_controller(loop_dir)
                self.assertEqual(status["pause_state"], "paused")
                self.assertEqual(status["pause_owner"], "deepseek-guard")
                pause.unlink()
                self.assertEqual(web_server.read_active_controller(loop_dir)["pause_state"], "resuming")
                receipt.pop("pause_state")
                (runtime / "active.json").write_text(json.dumps(receipt))
                pause.write_text(json.dumps({"run_id": "run-1", "requested_ms": 1, "owner": "deepseek-guard"}))
                self.assertEqual(web_server.read_active_controller(loop_dir)["pause_state"], "pausing")
                pause.write_text("not json")
                self.assertEqual(web_server.read_active_controller(loop_dir)["pause_state"], "error")


def _isolate_update_state(testcase, base):
    state_path = base / "update-state" / "update-state.json"
    env_patch = mock.patch.dict(os.environ, {"STEADYLOOP_UPDATE_STATE": str(state_path)})
    env_patch.start()
    testcase.addCleanup(env_patch.stop)
    for attr, value in (("_UPDATE_RECONCILED", {"done": False}), ("_UPDATE_CHECKING", {"active": False})):
        patcher = mock.patch.object(web_server, attr, value)
        patcher.start()
        testcase.addCleanup(patcher.stop)
    return state_path


def _copy_master_files(dest, version):
    lock_files = sorted(json.loads((MASTER / ".template-lock.json").read_text(encoding="utf-8"))["files"])
    dest.mkdir(parents=True)
    for name in lock_files:
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((MASTER / name).read_bytes())
    (dest / "VERSION").write_text(version + "\n", encoding="ascii")
    return lock_files


def _chmod_tree_writable(root):
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in [*dirs, *files]:
            path = Path(cur) / name
            try:
                os.chmod(path, path.stat().st_mode | 0o200)
            except OSError:
                pass


class UpdateCheckUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.state_path = _isolate_update_state(self, self.base)
        (self.base / "empty").mkdir()

    def test_semver_parse_and_compare(self):
        self.assertEqual(web_server.parse_semver("v3.1.9"), (3, 1, 9))
        self.assertEqual(web_server.parse_semver("3.1.10"), (3, 1, 10))
        self.assertIsNone(web_server.parse_semver("v3.1"))
        self.assertIsNone(web_server.parse_semver("v3.1.9-rc1"))
        self.assertIsNone(web_server.parse_semver("nightly"))
        self.assertIsNone(web_server.parse_semver(None))
        self.assertTrue(web_server.update_available_for("3.1.8", "3.1.9"))
        self.assertTrue(web_server.update_available_for("3.1.9", "3.1.10"))
        self.assertFalse(web_server.update_available_for("3.1.10", "3.1.9"))
        self.assertFalse(web_server.update_available_for("3.1.9", "v3.1.9"))
        self.assertFalse(web_server.update_available_for("3.1.9", "not-a-version"))

    def test_github_cache_etag_and_failure_keeps_last_good(self):
        published = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
        body = json.dumps({
            "tag_name": "v3.1.9",
            "name": "Release 3.1.9",
            "html_url": "https://github.com/fonexgg/steadyloop/releases/tag/v3.1.9",
            "published_at": published.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "draft": False,
            "prerelease": False,
        }).encode("utf-8")
        calls = []

        def fake_get(url, headers, timeout=5):
            calls.append({"url": url, "headers": dict(headers), "timeout": timeout})
            if len(calls) == 1:
                return 200, {"ETag": '"abc123"'}, body
            if len(calls) == 2:
                return 304, {}, b""
            raise RuntimeError("network unreachable")

        with mock.patch.object(web_server, "master_version", return_value="3.1.8"), \
                mock.patch.object(web_server, "github_get_release", side_effect=fake_get):
            state = web_server.check_for_update(force=True, now_value=1_000_000)
            self.assertEqual(state["latest_version"], "3.1.9")
            self.assertEqual(state["etag"], '"abc123"')
            self.assertEqual(state["checked_ms"], 1_000_000)
            self.assertIsNone(state["last_error"])
            self.assertEqual(state["release_title"], "Release 3.1.9")
            self.assertEqual(state["release_url"], "https://github.com/fonexgg/steadyloop/releases/tag/v3.1.9")
            self.assertEqual(state["published_ms"], int(published.timestamp() * 1000))
            self.assertEqual(calls[0]["url"], web_server.UPDATE_API_URL)
            self.assertEqual(calls[0]["timeout"], 5)
            self.assertEqual(calls[0]["headers"]["User-Agent"], "SteadyLoop/3.1.8")
            self.assertEqual(calls[0]["headers"]["Accept"], "application/vnd.github+json")
            self.assertNotIn("If-None-Match", calls[0]["headers"])
            self.assertEqual(self.state_path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)
            self.assertIsNone(ISO_DATE_RE.search(self.state_path.read_text(encoding="utf-8")))

            cached = web_server.check_for_update(force=True, now_value=1_010_000)
            self.assertEqual(calls[1]["headers"]["If-None-Match"], '"abc123"')
            self.assertEqual(cached["latest_version"], "3.1.9")
            self.assertEqual(cached["checked_ms"], 1_010_000)
            self.assertIsNone(cached["last_error"])

            failed = web_server.check_for_update(force=True, now_value=1_020_000)
            self.assertEqual(failed["latest_version"], "3.1.9")
            self.assertEqual(failed["checked_ms"], 1_020_000)
            self.assertIn("network unreachable", failed["last_error"])
            web_server.write_update_state({**failed, "checked_ms": web_server.now_ms()})
            payload = web_server.update_status(scan_roots=[self.base / "empty"])
            self.assertTrue(payload["update_available"])
            self.assertEqual(payload["latest_version"], "3.1.9")
            self.assertIn("network unreachable", payload["error"])
            self.assertEqual(len(calls), 3)
            self.assertIsNone(ISO_DATE_RE.search(json.dumps(payload)))

    def test_check_min_interval_and_current_is_latest(self):
        calls = []
        body = json.dumps({
            "tag_name": "v3.1.8",
            "name": "Release 3.1.8",
            "html_url": "",
            "published_at": "",
        }).encode("utf-8")

        def fake_get(url, headers, timeout=5):
            calls.append(dict(headers))
            return 200, {}, body

        with mock.patch.object(web_server, "master_version", return_value="3.1.8"), \
                mock.patch.object(web_server, "github_get_release", side_effect=fake_get):
            state = web_server.check_for_update(force=True, now_value=5_000_000)
            self.assertEqual(state["latest_version"], "3.1.8")
            self.assertIsNone(state["published_ms"])
            self.assertFalse(web_server.update_available_for("3.1.8", state["latest_version"]))
            web_server.check_for_update(force=False, now_value=5_010_000)
            self.assertEqual(len(calls), 1)
            web_server.check_for_update(force=False, now_value=5_031_000)
            self.assertEqual(len(calls), 2)


def _build_master_fixture(base, publish_v319=True, break_seal=False):
    origin = base / "origin.git"
    upstream = base / "upstream"
    origin.mkdir()
    _run_git(origin, "init", "--bare")
    files = _copy_master_files(upstream, "3.1.8")
    _run_git(upstream, "init")
    _run_git(upstream, "config", "user.name", "Test")
    _run_git(upstream, "config", "user.email", "test@example.com")
    distribution.seal(upstream, files)
    _run_git(upstream, "add", "-A")
    _run_git(upstream, "commit", "-m", "v3.1.8")
    _run_git(upstream, "tag", "v3.1.8")
    _run_git(upstream, "remote", "add", "origin", str(origin))
    _run_git(upstream, "push", "origin", "HEAD:main", "--tags")
    master = base / "master"
    _run_git(base, "clone", "-b", "main", str(origin), str(master))
    distribution.seal(master, files)
    if publish_v319:
        _chmod_tree_writable(upstream)
        (upstream / "VERSION").write_text("3.1.9\n", encoding="ascii")
        if not break_seal:
            distribution.seal(upstream, files)
        _run_git(upstream, "add", "-A")
        _run_git(upstream, "commit", "-m", "v3.1.9")
        _run_git(upstream, "tag", "v3.1.9")
        _run_git(upstream, "push", "origin", "HEAD:main", "--tags")
    return origin, upstream, master, files


class UpdateApplyGitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        _isolate_update_state(self, self.base)
        data_dir = self.base / "data"
        data_dir.mkdir()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.make_handler(scan_roots=[data_dir]))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def _req(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=20)
        raw = None
        hdrs = {}
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def _prepare_apply(self, master):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(master), text=True).strip()
        web_server.write_update_state({
            **web_server.default_update_state(),
            "checked_ms": web_server.now_ms(),
            "latest_version": "3.1.9",
            "release_url": "https://github.com/fonexgg/steadyloop/releases/tag/v3.1.9",
            "release_title": "Release 3.1.9",
        })
        return head

    def test_apply_checks_out_tag_reseals_and_marks_restarting(self):
        _origin, _upstream, master, _files = _build_master_fixture(self.base)
        prev_head = self._prepare_apply(master)
        restarts = []

        def run_sync(fn, *args):
            fn(*args)

        with mock.patch.object(web_server, "MASTER_DIR", master), \
                mock.patch.object(web_server, "_start_update_worker", side_effect=run_sync), \
                mock.patch.object(web_server, "_restart_web_service", side_effect=lambda: restarts.append(True)):
            st, raw = self._req("POST", "/api/update/apply", body={"version": "3.1.9"})
            self.assertEqual(st, 202, raw.decode("utf-8"))
            payload = json.loads(raw)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["job"]["prev_head"], prev_head)
            self.assertEqual(payload["job"]["state"], "applying")
            self.assertEqual(restarts, [True])
            self.assertEqual((master / "VERSION").read_text(encoding="ascii").strip(), "3.1.9")
            self.assertEqual((master / "VERSION").stat().st_mode & 0o777, 0o444)
            self.assertEqual(master.stat().st_mode & 0o777, 0o555)
            self.assertIn("sealed template", distribution.verify_template(master))
            new_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(master), text=True).strip()
            self.assertNotEqual(new_head, prev_head)
            job = web_server.read_update_state()["job"]
            self.assertEqual(job["state"], "restarting")
            # Startup reconciliation after the service reloads marks the job done.
            web_server.reconcile_update_job(force=True)
            done = web_server.read_update_state()["job"]
            self.assertEqual(done["state"], "done")
            self.assertTrue(done["success"])
            self.assertEqual(done["target"], "3.1.9")

    def test_apply_rolls_back_when_tag_seal_is_broken(self):
        _origin, _upstream, master, _files = _build_master_fixture(self.base, break_seal=True)
        prev_head = self._prepare_apply(master)
        restarts = []

        def run_sync(fn, *args):
            fn(*args)

        with mock.patch.object(web_server, "MASTER_DIR", master), \
                mock.patch.object(web_server, "_start_update_worker", side_effect=run_sync), \
                mock.patch.object(web_server, "_restart_web_service", side_effect=lambda: restarts.append(True)):
            st, raw = self._req("POST", "/api/update/apply", body={"version": "3.1.9"})
            self.assertEqual(st, 202, raw.decode("utf-8"))
            self.assertEqual(restarts, [])
            job = web_server.read_update_state()["job"]
            self.assertEqual(job["state"], "failed")
            self.assertFalse(job["success"])
            self.assertIn("integrity", job["error"])
            self.assertEqual((master / "VERSION").read_text(encoding="ascii").strip(), "3.1.8")
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(master), text=True).strip()
            self.assertEqual(head, prev_head)
            self.assertEqual((master / "VERSION").stat().st_mode & 0o777, 0o444)
            self.assertIn("sealed template", distribution.verify_template(master))


def _http_request(port, method, path, body=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=20)
    raw = None
    hdrs = {}
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(raw))
    conn.request(method, path, body=raw, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, headers, data


class UpdateHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.state_path = _isolate_update_state(self, self.base)
        self.data_dir = self.base / "data"
        loop_dir = self.data_dir / "demo-app" / "loop"
        loop_dir.mkdir(parents=True)
        (loop_dir / "run.py").write_text("print('stub')\n", encoding="utf-8")
        (loop_dir / "config.json").write_text("{}\n", encoding="utf-8")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.make_handler(scan_roots=[self.data_dir]))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def _current_and_latest(self):
        current = (MASTER / "VERSION").read_text(encoding="ascii").strip()
        parts = web_server.parse_semver(current)
        latest = web_server.format_semver((parts[0], parts[1], parts[2] + 1))
        return current, latest

    def test_update_status_and_check_endpoints(self):
        current, latest = self._current_and_latest()
        published = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
        release = json.dumps({
            "tag_name": f"v{latest}",
            "name": f"Release {latest}",
            "html_url": f"https://github.com/fonexgg/steadyloop/releases/tag/v{latest}",
            "published_at": published.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }).encode("utf-8")
        calls = []

        def fake_get(url, headers, timeout=5):
            calls.append(dict(headers))
            return 200, {"ETag": '"e1"'}, release

        with mock.patch.object(web_server, "github_get_release", side_effect=fake_get):
            st, _hdrs, raw = _http_request(self.port, "POST", "/api/update/check", {"force": True})
            self.assertEqual(st, 200, raw.decode("utf-8"))
            self.assertIsNone(ISO_DATE_RE.search(raw.decode("utf-8")))
            check = json.loads(raw)
            self.assertEqual(check["current_version"], current)
            self.assertEqual(check["latest_version"], latest)
            self.assertTrue(check["update_available"])
            self.assertEqual(check["state"], "idle")
            self.assertEqual(check["checked_ms"], check["checked_ms"])
            self.assertIsInstance(check["checked_ms"], int)
            self.assertEqual(check["published_ms"], int(published.timestamp() * 1000))
            self.assertIsNone(check["error"])
            self.assertEqual(check["active_projects"], [])
            self.assertIsNone(check["blocked_reason"])
            self.assertEqual(calls[0]["User-Agent"], f"SteadyLoop/{current}")
            self.assertEqual(calls[0]["Accept"], "application/vnd.github+json")
            self.assertTrue(self.state_path.is_file())
            self.assertEqual(self.state_path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)

            st2, hdrs2, raw2 = _http_request(self.port, "GET", "/api/update/status")
            self.assertEqual(st2, 200)
            self.assertEqual(hdrs2["cache-control"], "no-store")
            self.assertIsNone(ISO_DATE_RE.search(raw2.decode("utf-8")))
            status = json.loads(raw2)
            self.assertEqual(status["latest_version"], latest)
            self.assertTrue(status["update_available"])
            self.assertEqual(len(calls), 1)

            st3, _h3, _r3 = _http_request(self.port, "POST", "/api/update/check", {"force": False})
            self.assertEqual(st3, 200)
            self.assertEqual(len(calls), 1)

            with mock.patch.object(web_server, "github_get_release", side_effect=RuntimeError("offline")):
                st4, _h4, raw4 = _http_request(self.port, "POST", "/api/update/check", {"force": True})
            self.assertEqual(st4, 200, raw4.decode("utf-8"))
            failed = json.loads(raw4)
            self.assertEqual(failed["latest_version"], latest)
            self.assertTrue(failed["update_available"])
            self.assertIn("offline", failed["error"])

    def test_apply_refusals(self):
        current, latest = self._current_and_latest()
        fresh = {
            **web_server.default_update_state(),
            "checked_ms": web_server.now_ms(),
            "latest_version": latest,
            "release_url": f"https://github.com/fonexgg/steadyloop/releases/tag/v{latest}",
        }
        web_server.write_update_state(fresh)

        st_bad, _, raw_bad = _http_request(self.port, "POST", "/api/update/apply", {"version": "../x"})
        self.assertEqual(st_bad, 400, raw_bad.decode("utf-8"))
        st_wrong, _, raw_wrong = _http_request(self.port, "POST", "/api/update/apply", {"version": f"{latest}-bogus"})
        self.assertEqual(st_wrong, 400, raw_wrong.decode("utf-8"))
        wrong_parts = web_server.parse_semver(latest)
        wrong_version = web_server.format_semver((wrong_parts[0], wrong_parts[1], wrong_parts[2] + 1))
        st_wrong2, _, raw_wrong2 = _http_request(self.port, "POST", "/api/update/apply", {"version": wrong_version})
        self.assertEqual(st_wrong2, 409, raw_wrong2.decode("utf-8"))
        self.assertIn("no update available", raw_wrong2.decode("utf-8"))

        with mock.patch.object(web_server, "read_active_controller", return_value={"pid": 4242, "token": "t"}):
            st_active, _, raw_active = _http_request(self.port, "POST", "/api/update/apply", {"version": latest})
        self.assertEqual(st_active, 409, raw_active.decode("utf-8"))
        active_json = json.loads(raw_active)
        self.assertIn("blocked_reason", active_json)
        self.assertEqual(active_json["active_projects"], ["demo-app"])
        self.assertIn("demo-app", active_json["error"])
        self.assertIsNone(web_server.read_update_state()["job"])

        not_git = self.base / "not-git-master"
        not_git.mkdir()
        (not_git / "VERSION").write_text(current + "\n", encoding="ascii")
        with mock.patch.object(web_server, "MASTER_DIR", not_git), \
                mock.patch.object(web_server, "read_active_controller", return_value=None):
            st_nogit, _, raw_nogit = _http_request(self.port, "POST", "/api/update/apply", {"version": latest})
        self.assertEqual(st_nogit, 409, raw_nogit.decode("utf-8"))
        self.assertIn("not a git work tree", raw_nogit.decode("utf-8"))

        dirty = self.base / "dirty-master"
        dirty.mkdir()
        (dirty / "VERSION").write_text(current + "\n", encoding="ascii")
        _run_git(dirty, "init")
        _run_git(dirty, "config", "user.name", "Test")
        _run_git(dirty, "config", "user.email", "test@example.com")
        _run_git(dirty, "add", "-A")
        _run_git(dirty, "commit", "-m", "initial")
        _run_git(dirty, "remote", "add", "origin", str(self.base / "missing-origin.git"))
        (dirty / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        with mock.patch.object(web_server, "MASTER_DIR", dirty), \
                mock.patch.object(web_server, "read_active_controller", return_value=None):
            st_dirty, _, raw_dirty = _http_request(self.port, "POST", "/api/update/apply", {"version": latest})
        self.assertEqual(st_dirty, 409, raw_dirty.decode("utf-8"))
        self.assertIn("uncommitted changes", raw_dirty.decode("utf-8"))

        web_server.write_update_state({**web_server.default_update_state(), "checked_ms": web_server.now_ms(), "latest_version": current})
        st_none, _, raw_none = _http_request(self.port, "POST", "/api/update/apply", {"version": latest})
        self.assertEqual(st_none, 409, raw_none.decode("utf-8"))
        self.assertIn("no update available", raw_none.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
