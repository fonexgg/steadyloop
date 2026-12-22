"""Regression tests for SteadyLoop 3.1.0 fixes (Hermes reliability, paired discovery rounds, persistent ledger)."""

import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agents
import install as distribution
import protocol
import runner as engine
import state as storage
import test_loop as base


def _base_finding(key="bug-1", kind="problem", priority="p1", impact="medium", effort="small",
                  area="src/value.txt", title="Fix value invariant", blocks_current=False):
    return {
        "kind": kind,
        "key": key,
        "title": title,
        "priority": priority,
        "risk": "low",
        "area": area,
        "evidence": f"Evidence for {key}",
        "acceptance": f"Acceptance for {key}",
        "blocks_current": blocks_current,
        "reopen": False,
        "impact": impact,
        "effort": effort,
    }


def _discover_report(run_id, findings, coverage=None):
    rep = {
        "run_id": run_id,
        "phase": "discover",
        "item_id": "",
        "verdict": "complete",
        "summary": "Audited slice.",
        "evidence": ["Inspected src/value.txt."],
        "next_hypothesis": "",
        "findings": findings,
        "areas_inspected": ["src/value.txt"],
        "remaining_blindspots": [],
    }
    if coverage is not None:
        rep["coverage"] = coverage
    return rep


class SteadyLoopV31Tests(base.LoopFixture):
    def test_discover_failed_current_coverage_no_longer_deadlocks(self):
        expected = protocol.schema("discover", "run-1", "")
        raw = json.dumps(_discover_report(
            "run-1",
            findings=[_base_finding(key="slice-bug", blocks_current=True)],
            coverage=[{
                "area": "src/value.txt",
                "outcome": "slice defect",
                "scope": "current",
                "result": "fail",
                "detail": "Observed defect in audited slice.",
                "finding_key": "slice-bug",
            }],
        )).encode("utf-8")
        parsed = protocol.parse_report(raw, expected)
        self.assertEqual(parsed["findings"][0]["blocks_current"], False)
        self.assertEqual(parsed["coverage"][0]["scope"], "current")
        self.assertEqual(parsed["coverage"][0]["result"], "fail")

    def test_title_length_cap_allows_up_to_300_chars(self):
        expected = protocol.schema("discover", "run-2", "")
        raw_250 = json.dumps(_discover_report("run-2", [_base_finding(title="x" * 250)])).encode("utf-8")
        parsed = protocol.parse_report(raw_250, expected)
        self.assertEqual(len(parsed["findings"][0]["title"]), 250)

        raw_301 = json.dumps(_discover_report("run-2", [_base_finding(title="x" * 301)])).encode("utf-8")
        with self.assertRaises(ValueError) as ctx:
            protocol.parse_report(raw_301, expected)
        self.assertIn("outside 1..300", str(ctx.exception))

    def test_run_id_minor_typo_is_repairable_while_foreign_id_remains_conflict(self):
        expected = protocol.schema("discover", "05786ad5b2fd498fa674735a392d0567", "")
        # Single-char insertion typo with matching phase and item_id -> repairable ValueError, NOT ReportConflict.
        typo_raw = json.dumps(_discover_report("05786ad5b2fd498fa674735a392d05687", [])).encode("utf-8")
        with self.assertRaises(ValueError) as ctx:
            protocol.parse_report(typo_raw, expected)
        self.assertNotIsInstance(ctx.exception, protocol.ReportConflict)
        self.assertIn("run_id typo", str(ctx.exception))

        # Foreign run_id remains an unrecoverable ReportConflict.
        foreign_raw = json.dumps(_discover_report("another-worker", [])).encode("utf-8")
        with self.assertRaises(protocol.ReportConflict):
            protocol.parse_report(foreign_raw, expected)

    def test_assess_repeated_resolved_on_failing_checks_escalates_to_implement(self):
        self.data["quarantine_policy"] = "never"
        self.write_config()
        self.config = engine.Config(self.config_path)
        self.store.close()
        self.store = engine.Store(self.config)
        self.controller = engine.Controller(self.config, self.store)

        with self.store.db:
            item_id, _ = self.store.add(_base_finding(key="broken-val", area="src/value.txt"), approved=True)
        item = self.store.item(item_id)

        seen_phases = []
        seen_contexts = []

        def fake_worker(state, phase):
            seen_phases.append(phase)
            cur = self.store.item(state["item_id"])
            ctx = self.controller._build_context(
                state, phase, "tok", cur, cur["label"], self.controller.guard(), self.config.agent(phase), False,
            )
            seen_contexts.append((phase, ctx))
            if phase == "assess":
                return {
                    "run_id": "r", "phase": "assess", "item_id": item["label"],
                    "verdict": "resolved", "summary": "Claims already resolved.",
                    "root_cause": "", "changes_made": [], "evidence": ["checked"],
                    "next_hypothesis": "", "findings": [],
                    "assessment": {
                        "requirement_source": "spec",
                        "practical_impact": "high",
                        "reproduction": "claimed ok",
                        "risk": "low",
                        "decision": "resolved",
                    },
                    "coverage": [{
                        "area": "src/value.txt", "outcome": "value check",
                        "scope": "current", "result": "pass", "detail": "ok",
                    }],
                }
            if phase == "implement":
                (self.root / "src" / "value.txt").write_text("fixed", encoding="utf-8")
                state["source"] = storage.snapshot(self.config)
                return {
                    "run_id": "r", "phase": "implement", "item_id": item["label"],
                    "verdict": "ready", "summary": "Fixed value.",
                    "root_cause": "broken value", "changes_made": ["set fixed"],
                    "evidence": ["checked"], "next_hypothesis": "", "findings": [],
                }
            return {
                "run_id": "r", "phase": "verify", "item_id": item["label"],
                "verdict": "pass", "summary": "Verified fix.",
                "root_cause": "", "changes_made": [], "evidence": ["verified"],
                "next_hypothesis": "", "findings": [],
                "coverage": [{
                    "area": "src/value.txt", "outcome": "value check",
                    "scope": "current", "result": "pass", "detail": "passes",
                }],
            }

        self.controller.worker = fake_worker
        self.controller.run(watch=False, max_items=1)
        self.assertEqual(self.store.item(item_id)["status"], "done")
        # 1st assess(resolved) -> checks fail -> 2nd assess(resolved) escalates straight to implement -> done.
        self.assertEqual(seen_phases, ["assess", "assess", "implement", "verify"])
        self.assertIn("resolved_already_failed_head", seen_contexts[1][1])

    def test_consecutive_discover_failures_halt_cleanly_at_three(self):
        def fail_discover(state, phase):
            raise engine.ItemFailure("synthetic discover rejection", blocker_kind="report_format")

        self.controller.worker = fail_discover
        self.assertEqual(self.controller.advance(), "discover_failed")
        self.assertEqual(self.controller.advance(), "discover_failed")
        with self.assertRaises(storage.Blocked) as ctx:
            self.controller.advance()
        self.assertIn("discover failed 3 consecutive times", str(ctx.exception))
        self.assertIsNone(self.store.get("current"))
        self.assertEqual(self.store.get("consecutive_discover_failures"), 3)

    def test_discovery_round_finds_one_problem_and_one_idea_then_drains_both_before_next_round(self):
        self.data["discovery_round"] = {"problems": 1, "ideas": 1}
        self.data["ideation"] = {"enabled": True, "max_open_ideas": 8, "min_impact": "medium"}
        self.data["auto_qol"] = True
        self.write_config()
        self.config = engine.Config(self.config_path)
        self.store.close()
        self.store = engine.Store(self.config)
        self.controller = engine.Controller(self.config, self.store)

        events_log = []
        discover_calls = 0

        def fake_worker(state, phase):
            nonlocal discover_calls
            if phase == "discover":
                discover_calls += 1
                ctx = self.controller._build_context(
                    state, phase, "tok", None, "", self.controller.guard(), self.config.agent(phase), False,
                )
                events_log.append(("discover", state["discovery_mode"], ctx.get("discovery_round")))
                if discover_calls == 1:
                    return _discover_report("r", [
                        _base_finding(key="p-low", kind="problem", priority="p3", title="Minor bug"),
                        _base_finding(key="p-high", kind="problem", priority="p0", title="Critical bug"),
                        _base_finding(key="i-low-impact", kind="idea", impact="low", effort="small", title="Tiny idea"),
                        _base_finding(key="i-best", kind="idea", impact="high", effort="small", title="Great QOL"),
                        _base_finding(key="i-second", kind="idea", impact="medium", effort="large", title="Other QOL"),
                    ])
                return _discover_report("r", [])
            item = self.store.item(state["item_id"])
            events_log.append((phase, item["issue_key"]))
            if phase == "assess":
                return {
                    "run_id": "r", "phase": "assess", "item_id": item["label"],
                    "verdict": "implement", "summary": "Implement item.",
                    "root_cause": "root", "changes_made": [], "evidence": ["ev"],
                    "next_hypothesis": "", "findings": [],
                    "assessment": {
                        "requirement_source": "goal", "practical_impact": "high",
                        "reproduction": "repro", "risk": "low", "decision": "implement",
                    },
                    "coverage": [{
                        "area": "src/value.txt", "outcome": "defect",
                        "scope": "current", "result": "fail", "detail": "d", "finding_key": item["label"],
                    }],
                }
            if phase == "implement":
                (self.root / "src" / "value.txt").write_text("fixed", encoding="utf-8")
                (self.root / "src" / f"{item['issue_key']}.txt").write_text("done\n", encoding="utf-8")
                state["source"] = storage.snapshot(self.config)
                return {
                    "run_id": "r", "phase": "implement", "item_id": item["label"],
                    "verdict": "ready", "summary": f"Implemented {item['issue_key']}.",
                    "root_cause": "root", "changes_made": [item["issue_key"]],
                    "evidence": ["ev"], "next_hypothesis": "", "findings": [],
                }
            return {
                "run_id": "r", "phase": "verify", "item_id": item["label"],
                "verdict": "pass", "summary": "Passed.",
                "root_cause": "", "changes_made": [], "evidence": ["ev"],
                "next_hypothesis": "", "findings": [],
                "coverage": [{
                    "area": "src/value.txt", "outcome": "check",
                    "scope": "current", "result": "pass", "detail": "ok",
                }],
            }

        self.controller.worker = fake_worker
        self.controller.run(watch=False, max_items=2)

        self.assertEqual(discover_calls, 1)
        self.assertEqual(events_log[0], ("discover", "round", {"problems": 1, "ideas": 1}))
        done_keys = {x["issue_key"] for x in self.store.items() if x["status"] == "done"}
        self.assertEqual(done_keys, {"p-high", "i-best"})
        all_keys = {x["issue_key"] for x in self.store.items()}
        self.assertEqual(all_keys, {"p-high", "i-best"})

    def test_persistent_ledger_records_all_items_and_prevents_cross_kind_refile(self):
        with self.store.db:
            for idx in range(12):
                item_id, _ = self.store.add(
                    _base_finding(key=f"done-item-{idx}", title=f"Completed item {idx}"), approved=True,
                )
                self.store.status(item_id, "done", f"Finished {idx}")
            dismissed_id, _ = self.store.add(
                _base_finding(key="already-dismissed", kind="idea", title="Rejected QOL"), approved=True,
            )
            self.store.disposition(dismissed_id, "dismissed", "Out of product scope")
            blocked_id, _ = self.store.add(
                _base_finding(key="stuck-bug", kind="problem", title="Blocked bug"), approved=True,
            )
            self.store.status(blocked_id, "blocked", "Timed out", blocker_kind="timeout")
        self.store.render()

        ledger_text = (self.home / "ledger.md").read_text(encoding="utf-8")
        # All 12 done items appear in ledger.md even though recent_completed=3.
        for idx in range(12):
            self.assertIn(f"done-item-{idx}", ledger_text)
        self.assertIn("already-dismissed", ledger_text)
        self.assertIn("stuck-bug", ledger_text)

        # Cross-kind worker re-file of exact done/dismissed key is blocked.
        _, added_done = self.store.add(_base_finding(key="done-item-0", kind="idea"), approved=False)
        self.assertFalse(added_done)
        _, added_dismissed = self.store.add(_base_finding(key="already-dismissed", kind="problem"), approved=False)
        self.assertFalse(added_dismissed)

        # Context packet for discover contains full completed_ledger.
        state = self.controller.new_state(None)
        ctx = self.controller._build_context(
            state, "discover", "tok", None, "", self.controller.guard(), self.config.agent("discover"), False,
        )
        self.assertEqual(ctx["completed_ledger_total"], 14)
        self.assertEqual(len(ctx["completed_ledger"]), 14)

    def test_cli_ledger_and_agent_max_turns_in_installed_copy(self):
        proj = self.base / "installed-proj"
        proj.mkdir()
        (proj / "src").mkdir()
        (proj / "src" / "a.txt").write_text("ok\n", encoding="utf-8")
        subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=proj, check=True)
        subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=proj, check=True, capture_output=True)

        home = distribution.install(SOURCE, proj)
        run_py = str(home / "run.py")
        setup = subprocess.run(
            [
                sys.executable, run_py, "setup",
                "--scope", "src",
                "--check-json", json.dumps([sys.executable, "-c", "print('ok')"]),
                "--goal", "Keep src healthy.",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(setup.returncode, 0, setup.stderr)
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["discovery_round"], {"problems": 1, "ideas": 1})
        self.assertEqual(cfg["agent"]["inactivity_timeout_seconds"], 900)

        pin = subprocess.run(
            [
                sys.executable, run_py, "agent",
                "--phase", "implement", "--profile", "coder",
                "--provider", "opencode-go", "--model", "deepseek-v4.1-flash",
                "--reasoning", "max", "--max-turns", "80",
                "--timeout", "1800", "--inactivity-timeout", "900",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(pin.returncode, 0, pin.stderr)
        esc = subprocess.run(
            [
                sys.executable, run_py, "agent",
                "--phase", "escalation", "--profile", "reviewer",
                "--model", "gemini-4-neon", "--reasoning", "high",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(esc.returncode, 0, esc.stderr)
        cfg2 = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg2["phase_agents"]["implement"]["max_turns"], 80)
        self.assertEqual(cfg2["escalation_agent"]["timeout_seconds"], 1800)
        self.assertEqual(cfg2["escalation_agent"]["inactivity_timeout_seconds"], 900)

        add_res = subprocess.run(
            [
                sys.executable, run_py, "add", "problem",
                "--title", "Sample defect", "--area", "src/a.txt",
                "--evidence", "ev", "--acceptance", "acc",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(add_res.returncode, 0, add_res.stderr)
        label = add_res.stdout.strip()
        dis_res = subprocess.run(
            [sys.executable, run_py, "dismiss", label, "--reason", "Already covered elsewhere"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(dis_res.returncode, 0, dis_res.stderr)
        led_res = subprocess.run(
            [sys.executable, run_py, "ledger", "--status", "dismissed"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(led_res.returncode, 0, led_res.stderr)
        payload = json.loads(led_res.stdout)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["label"], label)
        self.assertIn(label, (home / "ledger.md").read_text(encoding="utf-8"))

    def test_agents_max_turns_streaming_heartbeats_and_gateway_interrupt(self):
        cmd = agents.cli_command(model="deepseek-v4.1-flash", provider="opencode-go", reasoning="max", profile="coder", max_turns=60)
        self.assertIn("--max-turns", cmd)
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "60")

        events = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "sess-xyz"}),
            json.dumps({"type": "tool_use", "name": "read_file", "arguments": {"path": "src/a.ts"}}),
            json.dumps({"type": "tool_result", "name": "read_file", "duration_ms": 120, "is_error": False}),
            json.dumps({"type": "result", "session_id": "sess-xyz", "exit_code": 0, "text": "{}"}),
        ]
        live = {"id": None}
        buf = io.StringIO()
        with mock.patch("sys.stderr", buf):
            res = agents.hermes_result(io.BytesIO(("\n".join(events) + "\n").encode()), live_session=live)
        self.assertEqual(live["id"], "sess-xyz")
        self.assertEqual(res["exit_code"], 0)
        self.assertIn("hermes tool_done #1: read_file (120ms)", buf.getvalue())

        script = (
            "import sys, time\n"
            "print('Session: local-test-session-123', flush=True)\n"
            "time.sleep(30)\n"
        )
        with mock.patch.object(agents, "interrupt_hermes_session", return_value=True) as mock_int:
            with self.assertRaises(engine.ItemFailure):
                self.controller.execute(
                    [sys.executable, "-c", script],
                    "implement P-00001",
                    timeout=0.5,
                    hermes_profile="coder",
                )
            mock_int.assert_called_once()
            self.assertEqual(mock_int.call_args[0][0], "local-test-session-123")
            self.assertEqual(mock_int.call_args[1]["profile"], "coder")

    def test_workspace_integrate_allows_benign_untracked_and_blocks_collisions(self):
        import workspace as ws

        self.init_git()
        self.config.data["commit_on_pass"] = True
        info = ws.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        # Benign untracked files (with spaces & nested dir) must NOT block fast-forward
        (self.root / "Screenshot 15.12.2026.png").write_text("img", encoding="utf-8")
        (self.root / ".hermes").mkdir(exist_ok=True)
        (self.root / ".hermes" / "note.md").write_text("plan", encoding="utf-8")
        res = ws.integrate(self.controller, info["base"])
        self.assertEqual(res["integrated"], self.git("rev-parse", "HEAD"))
        self.assertEqual((self.root / "Screenshot 15.12.2026.png").read_text(encoding="utf-8"), "img")
        self.assertEqual((self.root / ".hermes" / "note.md").read_text(encoding="utf-8"), "plan")

        # Now add a second commit creating a brand-new file that collides with an untracked origin file
        new_base = res["integrated"]
        (self.config.root / "src" / "collide.txt").write_text("from worker", encoding="utf-8")
        ws.git(self.config.root, "add", "src/collide.txt")
        ws.git(self.config.root, "commit", "-qm", "Add collide file")
        new_head = ws.git(self.config.root, "rev-parse", "HEAD")
        (self.root / "src" / "collide.txt").write_text("untracked local", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "colliding"):
            ws.clean_for_fast_forward(self.root, new_base, new_head)
        self.assertEqual((self.root / "src" / "collide.txt").read_text(encoding="utf-8"), "untracked local")

    def test_workspace_sync_advances_base_when_origin_fast_forwarded_along_worker_history(self):
        import workspace as ws

        self.init_git()
        self.config.data["commit_on_pass"] = True
        info = ws.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        verified_first = self.store.get("workspace_verified")
        first_head = verified_first["revision"]

        # Simulate a second worker commit on top of first_head
        (self.config.root / "src" / "second.txt").write_text("second", encoding="utf-8")
        ws.git(self.config.root, "add", "src/second.txt")
        ws.git(self.config.root, "commit", "-qm", "Second worker commit")
        second_head = ws.git(self.config.root, "rev-parse", "HEAD")
        self.store.put("workspace_verified", {**verified_first, "revision": second_head, "source": storage.digest(storage.snapshot(self.config))})

        # Origin fast-forwards to first_head (e.g. mid-run verified deploy)
        ws.git(self.root, "merge", "--ff-only", first_head)
        synced = ws.sync(self.controller)
        self.assertEqual(synced["base"], first_head)
        self.assertIsNotNone(synced["verified"])
        self.assertEqual(synced["verified"]["base"], first_head)
        self.assertFalse(any("Verify combined worker" in item["title"] for item in self.store.items()))

    def test_workspace_integrate_allowed_when_only_clean_discover_checkpoint_is_present(self):
        import workspace as ws

        self.init_git()
        self.config.data["commit_on_pass"] = True
        info = ws.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        head = self.controller.head()
        # Simulate a halted discover pass (no active item, clean tree, valid receipt)
        self.store.put("current", {"item_id": None, "stage": "discover", "head": head})
        res = ws.integrate(self.controller, info["base"])
        self.assertEqual(res["integrated"], head)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_workspace_policy_matches_ignores_non_policy_upgrade_but_rejects_policy_change(self):
        import workspace as ws

        self.init_git()
        self.config.data["commit_on_pass"] = True
        info = ws.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        head = self.controller.head()

        # Simulate an older receipt that also recorded VERSION and workspace.py hashes
        receipt = self.store.get("workspace_verified")
        stale_non_policy = dict(receipt["policy"])
        stale_non_policy[str(self.config.home / "VERSION")] = "0" * 64
        stale_non_policy[str(self.config.home / "workspace.py")] = "1" * 64
        self.store.put("workspace_verified", {**receipt, "policy": stale_non_policy})

        res = ws.integrate(self.controller, info["base"])
        self.assertEqual(res["integrated"], head)

        # Now verify changing a policy entry (__policy__ or runner.py) still rejects integration
        self.store.put("workspace_verified", {**self.store.get("workspace_verified"), "policy": {**stale_non_policy, "__policy__": "2" * 64}})
        (self.config.root / "src" / "extra.txt").write_text("x", encoding="utf-8")
        ws.git(self.config.root, "add", "src/extra.txt")
        ws.git(self.config.root, "commit", "-qm", "Extra")
        extra_head = ws.git(self.config.root, "rev-parse", "HEAD")
        self.store.put("workspace_verified", {
            **self.store.get("workspace_verified"),
            "revision": extra_head,
            "source": storage.digest(storage.snapshot(self.config)),
        })
        with self.assertRaisesRegex(ValueError, "no current checks-and-review receipt"):
            ws.integrate(self.controller, head)


if __name__ == "__main__":
    unittest.main()
