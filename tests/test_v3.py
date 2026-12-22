"""Regressions and feature tests for SteadyLoop 3.0.0."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import agents
import protocol
import runner as engine
import state as state_mod
import test_loop as base
from test_redesign import assessment


def _must(value):
    assert value is not None
    return value


class ProtocolV3Tests(unittest.TestCase):
    def test_verify_deadlock_cleared_by_null_finding_key_and_pass_current_key(self):
        expected = protocol.schema("verify", "run", "P-00024", current_key="billing-money-bounds")
        report = base.report(phase="verify", item_id="P-00024", verdict="pass", findings=[])
        report["coverage"] = [
            {
                "area": "crates/billing/src/api.rs", "outcome": "import rejects negative values",
                "scope": "current", "result": "pass", "detail": "Verified via test",
                "finding_key": "billing-money-bounds",
            },
            {
                "area": "crates/billing/src/api.rs", "outcome": "adjacent sibling writer",
                "scope": "adjacent", "result": "pass", "detail": "Checked sibling",
                "finding_key": "billing-money-bounds",
            },
            {
                "area": "legacy-db", "outcome": "legacy install state",
                "scope": "adjacent", "result": "unknown", "detail": "Not probed",
                "finding_key": "billing-money-bounds",
            },
        ]
        with self.assertRaises(protocol.ReviewConflict):
            protocol.parse_report(json.dumps(report).encode(), expected)
        patch_payload = {
            "run_id": "run", "phase": "verify", "item_id": "P-00024",
            "coverage": [{"index": 2, "finding_key": None}],
        }
        accepted = protocol.parse_clarification(json.dumps(patch_payload).encode(), expected, report)
        self.assertEqual(accepted["verdict"], "pass")
        self.assertNotIn("finding_key", accepted["coverage"][2])
        self.assertEqual(accepted["coverage"][1]["result"], "pass")
        failed = base.report(phase="verify", item_id="P-00024", verdict="fail", next_hypothesis="Fix it")
        failed["coverage"][0].update(result="fail", finding_key="billing-money-bounds")
        clear_fail = {
            "run_id": "run", "phase": "verify", "item_id": "P-00024",
            "coverage": [{"index": 0, "finding_key": None}],
        }
        with self.assertRaisesRegex(protocol.ReviewConflict, "failed coverage"):
            protocol.parse_clarification(json.dumps(clear_fail).encode(), expected, failed)

    def test_empty_and_null_finding_key_normalized_on_non_failed_coverage(self):
        expected = protocol.schema("verify", "run", "P-00001")
        for bad_fk in ("", "   ", None):
            value = base.report()
            value["coverage"][0]["finding_key"] = bad_fk
            parsed = protocol.parse_report(json.dumps(value).encode(), expected)
            self.assertNotIn("finding_key", parsed["coverage"][0])
        failing = base.report(verdict="fail", next_hypothesis="Investigate")
        failing["coverage"][0].update(result="fail", finding_key="")
        with self.assertRaises(ValueError):
            protocol.parse_report(json.dumps(failing).encode(), expected)

    def test_implement_and_discover_allow_omitted_coverage_and_discover_normalizes_blocks_current(self):
        impl = base.report(phase="implement")
        impl.pop("coverage")
        impl["root_cause"] = "Off-by-one bound"
        impl["changes_made"] = ["src/value.txt: updated value"]
        impl["learnings"] = ["Tests expect fixed string in src/value.txt"]
        parsed_impl = protocol.parse_report(json.dumps(impl).encode(), protocol.schema("implement", "run", "P-00001"))
        self.assertEqual(parsed_impl["verdict"], "ready")

        disc = base.report(phase="discover", item_id="", findings=[base.finding(blocks_current=True)])
        disc.pop("coverage")
        disc["areas_inspected"] = ["src/"]
        disc["remaining_blindspots"] = []
        parsed_disc = protocol.parse_report(json.dumps(disc).encode(), protocol.schema("discover", "run", ""))
        self.assertFalse(parsed_disc["findings"][0]["blocks_current"])

        ver = base.report(phase="verify")
        ver.pop("coverage")
        with self.assertRaises(ValueError):
            protocol.parse_report(json.dumps(ver).encode(), protocol.schema("verify", "run", "P-00001"))

    def test_generous_summary_cap_accepts_4000_chars_and_rejects_over_8000(self):
        expected = protocol.schema("verify", "run", "P-00001")
        ok = base.report(summary="a" * 4000)
        self.assertEqual(len(protocol.parse_report(json.dumps(ok).encode(), expected)["summary"]), 4000)
        too_big = base.report(summary="a" * 8001)
        with self.assertRaisesRegex(ValueError, r"string length 8001 outside 1\.\.8000"):
            protocol.parse_report(json.dumps(too_big).encode(), expected)


class TransportV3Tests(unittest.TestCase):
    def test_final_json_extracts_prose_wrapped_fence_and_trailing_brace_but_rejects_ambiguous(self):
        payload = json.dumps({"run_id": "r1", "phase": "verify", "item_id": "P-00001", "ok": True})
        with contextlib.redirect_stderr(io.StringIO()):
            wrapped = f"All gates green and verified.\n\n```json\n{payload}\n```\nDone."
            self.assertEqual(json.loads(agents.final_json(wrapped))["run_id"], "r1")
            stray = payload + "\n}"
            self.assertEqual(json.loads(agents.final_json(stray))["run_id"], "r1")
            multi = '{"note": "not report"}\n' + payload
            extracted = agents.final_json(multi, expected_identity=("r1", "verify", "P-00001"))
            self.assertEqual(json.loads(extracted)["run_id"], "r1")
        with self.assertRaisesRegex(ValueError, "not JSON"):
            agents.final_json("Anti-slop review: PASS")
        with self.assertRaisesRegex(ValueError, "multiple JSON"):
            agents.final_json('{"a": 1} {"b": 2}')

    def test_transient_and_budget_detection_and_stream_telemetry(self):
        self.assertTrue(agents.is_transient_error("HTTP 429 Too Many Requests"))
        self.assertTrue(agents.is_transient_error("502 Bad Gateway"))
        self.assertFalse(agents.is_transient_error("HTTP 401 unauthorized"))
        self.assertFalse(agents.is_transient_error("Hermes failed: 1"))

        budget_stream = io.BytesIO((
            json.dumps({"type": "tool_use", "name": "read_file", "input": {"path": "src/app.py"}}) + "\n"
            + json.dumps({"type": "result", "exit_code": 0, "finish_reason": "max_iterations",
                          "session_id": "s-budget", "text": "Iteration budget exhausted (300/300)"}) + "\n"
        ).encode())
        telemetry = {}
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(agents.AgentFailure) as ctx:
                agents.hermes_result(budget_stream, telemetry=telemetry)
        self.assertTrue(ctx.exception.budget)
        self.assertEqual(telemetry["tool_calls"], 1)
        self.assertIn("read_file", telemetry["last_tool"])
        self.assertIn("src/app.py", telemetry["last_tool"])

    def test_mechanical_diff_guard_flags_skips_suppressions_and_deleted_assertions(self):
        diff = "\n".join([
            "+++ b/src/app.py",
            "+try:",
            "+    run()",
            "+except: pass",
            "+x = foo()  # noqa",
            "+++ b/tests/test_app.py",
            "+@unittest.skip('flaky')",
            "-assertEqual(1, 1)",
        ])
        guards = engine.scan_diff_guards(diff, ["src/app.py", "tests/test_app.py"])
        joined = "\n".join(guards["warnings"])
        self.assertIn("empty error handler", joined)
        self.assertIn("lint/type suppression", joined)
        self.assertIn("test skip/ignore", joined)
        self.assertEqual(guards["deleted_test_assertions"], 1)
        self.assertEqual(guards["prod_lines"]["added"], 4)
        self.assertEqual(guards["test_lines"]["removed"], 1)


class AutonomyV3Tests(base.LoopFixture):
    def test_verify_stall_triggers_when_linking_current_key_with_varying_summary(self):
        identifier = self.seed()
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "pass"]
        self.config.data["repeat_failure_limit"] = 3
        self.config.data["max_attempts"] = 10
        counter = {"n": 0}

        def worker(state, phase):
            if phase == "assess":
                return assessment("implement")
            if phase == "implement":
                return base.report(phase="implement")
            counter["n"] += 1
            rep = base.report(
                phase="verify", verdict="fail",
                summary=f"Different summary wording #{counter['n']}",
                next_hypothesis="Still broken",
                findings=[],
            )
            rep["coverage"][0].update(result="fail", finding_key="value-invariant")
            return rep

        with patch.object(self.controller, "worker", side_effect=worker):
            with self.assertRaisesRegex(engine.Blocked, "same failure repeated 3 times"):
                self.run_loop()
        item = _must(self.store.item(identifier))
        self.assertEqual(item["attempts"], 3)
        self.assertEqual(item["stalls"], 3)

    def test_verify_progress_with_reused_blocking_key_does_not_false_stall(self):
        identifier = self.seed()
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "pass"]
        self.config.data["repeat_failure_limit"] = 2
        self.config.data["max_attempts"] = 5
        attempt = {"n": 0}

        def worker(state, phase):
            if phase == "assess":
                return assessment("implement")
            if phase == "implement":
                attempt["n"] += 1
                (self.root / "src/value.txt").write_text(f"v{attempt['n']}")
                state["source"] = engine.snapshot(self.config)
                return base.report(phase="implement")
            if attempt["n"] < 3:
                rep = base.report(
                    phase="verify", verdict="fail", summary="Edge case still failing",
                    next_hypothesis="Try next variant",
                    findings=[base.finding(key="value-invariant", blocks_current=True)],
                )
                rep["coverage"][0].update(result="fail", finding_key="value-invariant")
                return rep
            return base.report(phase="verify", verdict="pass")

        with patch.object(self.controller, "worker", side_effect=worker):
            self.run_loop(max_items=1)
        item = _must(self.store.item(identifier))
        self.assertEqual(item["status"], "done")
        self.assertEqual(item["attempts"], 3)

    def test_oscillation_detection_and_max_attempts_cap(self):
        identifier = self.seed()
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "pass"]
        self.config.data["repeat_failure_limit"] = 10
        self.config.data["max_attempts"] = 3
        attempt = {"n": 0}

        def worker(state, phase):
            if phase == "assess":
                return assessment("implement")
            if phase == "implement":
                attempt["n"] += 1
                (self.root / "src/value.txt").write_text(f"attempt-{attempt['n']}")
                state["source"] = engine.snapshot(self.config)
                return base.report(phase="implement")
            rep = base.report(
                phase="verify", verdict="fail", summary=f"fail {attempt['n']}",
                next_hypothesis="Try again", findings=[],
            )
            rep["coverage"][0].update(result="fail", finding_key="value-invariant")
            return rep

        with patch.object(self.controller, "worker", side_effect=worker):
            with self.assertRaisesRegex(engine.Blocked, "max_attempts"):
                self.run_loop()
        self.assertEqual(_must(self.store.item(identifier))["attempts"], 3)

    def test_quarantine_isolates_failing_item_saves_patch_reverts_baseline_and_completes_next_item(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        self.config.data["repeat_failure_limit"] = 1
        self.config.data["quarantine_policy"] = "auto"
        self.config.data["checks"][0]["command"] = [
            sys.executable, "-c",
            "from pathlib import Path; assert Path('src/value.txt').read_text() == 'fixed'",
        ]
        first = self.seed(key="bad-item", title="Always breaks")
        second = self.seed(key="good-item", title="Fixes cleanly")

        def worker(state, phase):
            item_id = state["item_id"]
            if phase == "assess":
                return assessment("implement")
            if phase == "implement":
                if item_id == first:
                    (self.root / "src/value.txt").write_text("still-broken-edit")
                    (self.root / "src/extra_temp.txt").write_text("temp file")
                else:
                    (self.root / "src/value.txt").write_text("fixed")
                state["source"] = engine.snapshot(self.config)
                return base.report(phase="implement")
            return base.report(phase="verify", verdict="pass")

        with patch.object(self.controller, "worker", side_effect=worker):
            self.run_loop(max_items=1)
        bad = _must(self.store.item(first))
        good = _must(self.store.item(second))
        self.assertEqual(bad["status"], "blocked")
        self.assertEqual(bad["blocker_kind"], "stall")
        self.assertTrue(bad["quarantine_ref"])
        self.assertTrue(Path(bad["quarantine_ref"]).is_file())
        self.assertFalse((self.root / "src/extra_temp.txt").exists())
        self.assertEqual(good["status"], "done")
        self.assertEqual((self.root / "src/value.txt").read_text(), "fixed")
        with contextlib.redirect_stdout(io.StringIO()):
            engine.queue_action(argparse.Namespace(action="reopen", id=bad["label"]), self.store)
        reopened = _must(self.store.item(first))
        self.assertEqual(reopened["status"], "ready")
        self.assertEqual(reopened["blocker_kind"], "")
        self.assertEqual(reopened["quarantine_ref"], "")

    def test_stuck_discover_failure_clears_checkpoint_and_unblocks_ready_items(self):
        self.config.data["quarantine_policy"] = "auto"
        with patch.object(
            self.controller, "worker",
            side_effect=engine.ItemFailure("discover timed out", blocker_kind="timeout"),
        ):
            self.assertEqual(self.step(), "discover_failed")
        self.assertIsNone(self.store.get("current"))
        cov = self.store.discovery_status()
        self.assertEqual(len(cov), 1)
        self.assertEqual(cov[0]["status"], "failed")
        ready_id = self.seed()
        self.run_loop(max_items=1)
        self.assertEqual(_must(self.store.item(ready_id))["status"], "done")

    def test_abandon_clears_stopped_discover_checkpoint(self):
        self.controller.new_state(None)
        self.assertEqual(self.store.get("current")["stage"], "discover")
        result = self.controller.abandon("Abandoning wedged discover to run ready items")
        self.assertEqual(result["abandoned"], "discover")
        self.assertIsNone(self.store.get("current"))
        self.assertIsNone(self.store.get("halted"))

    def test_assess_blocked_does_not_silently_defer(self):
        identifier = self.seed()
        blocked_assess = base.report(phase="verify", verdict="blocked", next_hypothesis="Need staging credentials")
        blocked_assess["phase"] = "assess"
        blocked_assess["assessment"] = {
            "category": "uncertain", "risk": "low", "requirement": "Staging API",
            "impact": "Cannot verify", "reproduction": "No staging credentials", "duplicate_of": "",
        }
        protocol.parse_report(json.dumps(blocked_assess).encode(), protocol.schema("assess", "run", "P-00001"))
        with patch.object(self.controller, "worker", return_value=blocked_assess):
            with self.assertRaisesRegex(engine.Blocked, "Need staging credentials"):
                self.run_loop()
        item = _must(self.store.item(identifier))
        self.assertEqual(item["status"], "blocked")
        self.assertEqual(item["blocker_kind"], "worker_blocked")

    def test_operator_note_is_consumed_once_and_does_not_leak(self):
        first = self.seed(key="first-item", title="First item")
        second = self.seed(key="second-item", title="Second item")
        with self.store.db:
            self.store.put("operator_note", "Specific hint for first item only")
        seen_notes = {}
        orig_build = self.controller._build_context

        def spy_build(state, phase, token, item, item_id, before, selection, escalated):
            ctx = orig_build(state, phase, token, item, item_id, before, selection, escalated)
            seen_notes.setdefault(item_id, []).append(ctx["operator_note"])
            return ctx

        with patch.object(self.controller, "_build_context", side_effect=spy_build):
            self.run_loop(max_items=2)
        first_label = _must(self.store.item(first))["label"]
        second_label = _must(self.store.item(second))["label"]
        self.assertIn("Specific hint for first item only", seen_notes[first_label])
        self.assertTrue(seen_notes[second_label])
        self.assertTrue(all(note == "" for note in seen_notes[second_label]))

    def test_workspace_sync_incomplete_blocks_run_startup(self):
        with self.store.db:
            self.store.put("workspace_sync", {"from": "aaa", "target": "bbb"})
        with self.assertRaisesRegex(engine.Blocked, "incomplete workspace sync"):
            self.run_loop()

    def test_operational_config_change_does_not_invalidate_checkpoint(self):
        self.seed()
        self.step()
        self.step()
        engine._apply_config_set(self.config, "idle_seconds", "600")
        engine._apply_config_set(self.config, "agent.timeout_seconds", "900")
        self.controller.config = engine.Config(self.config_path)
        self.assertEqual(self.step(), "checks")

    def test_excluded_globs_relative_paths_and_annotated_in_scope(self):
        (self.root / "src/gen").mkdir()
        (self.root / "src/gen/skip.py").write_text("generated")
        (self.root / "src/cache.tsbuildinfo").write_text("cache")
        (self.root / "package.json").write_text("{}")
        self.data["scope"] = ["src", "package.json"]
        self.data["excluded_names"] = [".git", "*.tsbuildinfo", "src/gen"]
        self.write_config()
        cfg = engine.Config(self.config_path)
        snap = engine.snapshot(cfg)
        self.assertIn("src/value.txt", snap)
        self.assertIn("package.json", snap)
        self.assertNotIn("src/cache.tsbuildinfo", snap)
        self.assertNotIn("src/gen/skip.py", snap)
        self.assertTrue(cfg.in_scope("package.json typecheck script"))
        self.assertTrue(cfg.in_scope("src/value.txt (validate_fn)"))
        self.assertFalse(cfg.in_scope("outside/file.py"))

    def test_fail_fast_checks_and_fast_checks_ordering(self):
        marker = self.base / "heavy-ran"
        self.config.data["fast_checks"] = [
            {"name": "fast-lint", "command": [sys.executable, "-c", "raise SystemExit(3)"], "timeout_seconds": 5}
        ]
        self.config.data["checks"] = [
            {"name": "heavy-suite", "command": [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"], "timeout_seconds": 5}
        ]
        self.config.data["fail_fast_checks"] = True
        self.config.data["repeat_failure_limit"] = 1
        self.seed()
        with self.assertRaises(engine.Blocked):
            self.run_loop()
        self.assertFalse(marker.exists())

    def test_doctor_detects_missing_check_binary_and_path_prepend_fixes_it(self):
        custom_bin = self.base / "custom-tools"
        custom_bin.mkdir()
        tool = custom_bin / "my-special-checker"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o700)
        self.data["checks"] = [{"name": "custom", "command": ["my-special-checker"], "timeout_seconds": 5}]
        self.write_config()
        cfg = engine.Config(self.config_path)
        with self.assertRaisesRegex(ValueError, "my-special-checker"):
            engine._check_binaries_on_path(cfg)
        self.data["path_prepend"] = [str(custom_bin)]
        self.write_config()
        cfg2 = engine.Config(self.config_path)
        checked = engine._check_binaries_on_path(cfg2)
        self.assertTrue(any("my-special-checker" in entry for entry in checked))

    def test_inactivity_timeout_kills_silent_worker_while_active_worker_succeeds(self):
        active_cmd = [sys.executable, "-c", "import time; [(print('tick', flush=True), time.sleep(0.08)) for _ in range(5)]"]
        with contextlib.redirect_stdout(io.StringIO()):
            res = self.controller.execute(active_cmd, "active", inactivity_timeout=0.25)
        self.assertEqual(res["exit_code"], 0)
        silent_cmd = [sys.executable, "-c", "import time; time.sleep(5)"]
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(engine.ItemFailure, "inactivity timeout"):
                self.controller.execute(silent_cmd, "silent", inactivity_timeout=0.2)

    def test_clean_slate_reset_and_escalation_agent_on_retry(self):
        self.init_git()
        self.config.data["clean_slate_after_attempt"] = 2
        self.config.data["max_attempts"] = 5
        self.config.data["repeat_failure_limit"] = 5
        self.config.data["escalation_agent"] = {
            "command": [sys.executable, str(base.CONTROL / "tests/fixture_worker.py"), "happy"],
            "timeout_seconds": 5,
            "model": "strong-escalator",
        }
        self.seed()
        seen_escalated = []
        attempt = {"n": 0}

        def fake_worker(state, phase):
            item = _must(self.store.item(state["item_id"]))
            esc = bool(
                phase == "implement" and self.config.get("escalation_agent")
                and (item["attempts"] >= 2 or state.get("clean_slate_reset"))
            )
            if phase == "implement":
                seen_escalated.append((esc, bool(state.get("clean_slate_reset")), self.config.agent(phase, escalate=esc).get("model")))
                attempt["n"] += 1
                if attempt["n"] <= 2:
                    (self.root / "src/value.txt").write_text(f"bad-{attempt['n']}")
                else:
                    self.assertEqual((self.root / "src/value.txt").read_text(), "broken")
                    (self.root / "src/value.txt").write_text("fixed")
                state["source"] = engine.snapshot(self.config)
                return base.report(phase="implement")
            if phase == "assess":
                return assessment("implement")
            return base.report(phase="verify", verdict="pass")

        with patch.object(self.controller, "worker", side_effect=fake_worker):
            self.run_loop(max_items=1)
        self.assertEqual(seen_escalated[0], (False, False, None))
        self.assertEqual(seen_escalated[1], (True, False, "strong-escalator"))
        self.assertEqual(seen_escalated[2], (True, True, "strong-escalator"))
        self.assertTrue(list((self.config.runtime / "attempts").glob("*.patch")))

    def test_auto_detect_operator_commit_schedules_verification(self):
        self.init_git()
        identifier = self.seed()
        label = _must(self.store.item(identifier))["label"]
        self.controller._detect_operator_commits()
        (self.root / "src/value.txt").write_text("fixed")
        self.git("commit", "-qam", f"fix: {label} repaired externally")
        self.controller._detect_operator_commits()
        item = _must(self.store.item(identifier))
        self.assertEqual(item["status"], "candidate")
        req = json.loads(item["resolution_request"])
        self.assertEqual(req["commit"], self.controller.head())

    def test_smart_assess_fast_path_skips_assess_for_fresh_same_head_low_risk_defect(self):
        self.init_git()
        self.config.data["assess_mode"] = "smart"
        head = self.controller.head()
        with self.store.db:
            low_id, _ = self.store.add(base.finding(key="fresh-bug", risk="low"), approved=False, created_head=head)
            idea_id, _ = self.store.add(base.finding(kind="idea", key="fresh-idea", risk="low"), approved=False, created_head=head)
            high_id, _ = self.store.add(base.finding(key="high-bug", risk="high"), approved=False, created_head=head)
        self.assertTrue(self.controller._can_fast_path_assess(_must(self.store.item(low_id)), head))
        self.assertFalse(self.controller._can_fast_path_assess(_must(self.store.item(idea_id)), head))
        self.assertFalse(self.controller._can_fast_path_assess(_must(self.store.item(high_id)), head))
        self.assertFalse(self.controller._can_fast_path_assess(_must(self.store.item(low_id)), "different-head"))

    def test_assess_decompose_creates_ordered_subtasks_and_unblocks_parent(self):
        parent_id = self.seed(kind="idea", key="big-feature", title="Build multi-part feature")
        decomp = base.report(phase="verify", item_id="I-00001", verdict="decompose")
        decomp["phase"] = "assess"
        decomp["assessment"] = {
            "category": "improvement", "risk": "low", "requirement": "Multi-part feature",
            "impact": "High value improvement", "reproduction": "Missing today", "duplicate_of": "",
        }
        decomp["subtasks"] = [
            {
                "key": "sub-1", "title": "Part 1", "area": "src/value.txt",
                "evidence": "Step 1 needed", "acceptance": "Part 1 done", "effort": "small",
            },
            {
                "key": "sub-2", "title": "Part 2", "area": "src/value.txt",
                "evidence": "Step 2 needed", "acceptance": "Part 2 done", "effort": "small",
            },
        ]
        protocol.parse_report(json.dumps(decomp).encode(), protocol.schema("assess", "run", "I-00001"))
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "pass"]
        with patch.object(self.controller, "worker", return_value=decomp):
            self.step()
        parent = _must(self.store.item(parent_id))
        self.assertEqual(parent["status"], "deferred")
        deps = json.loads(parent["depends_on"])
        self.assertEqual(len(deps), 2)
        s1_id, s2_id = deps
        self.assertEqual(_must(self.store.next_item())["id"], s1_id)
        self.assertEqual(json.loads(_must(self.store.item(s2_id))["depends_on"]), [s1_id])
        self.run_loop(max_items=3)
        self.assertEqual(_must(self.store.item(s1_id))["status"], "done")
        self.assertEqual(_must(self.store.item(s2_id))["status"], "done")
        self.assertEqual(_must(self.store.item(parent_id))["status"], "done")

    def test_ideation_filter_and_value_ranking(self):
        self.config.data["ideation"] = {"enabled": True, "max_open_ideas": 1, "min_impact": "medium"}
        report = base.report(
            phase="discover", item_id="",
            findings=[
                base.finding(kind="idea", key="low-idea", impact="low", effort="large"),
                base.finding(kind="idea", key="good-idea", impact="high", effort="small"),
                base.finding(kind="idea", key="capped-idea", impact="high", effort="small"),
            ],
        )
        with self.store.db:
            added = self.controller.merge_findings(report, ideation_filter=True)
        self.assertEqual(added, 1)
        items = self.store.items()
        self.assertEqual([x["issue_key"] for x in items], ["good-idea"])
        with self.store.db:
            low_id, _ = self.store.add(base.finding(key="heavy-low", priority="p1", impact="low", effort="large"), approved=True)
            high_id, _ = self.store.add(base.finding(key="quick-win", priority="p1", impact="high", effort="small"), approved=True)
        self.assertEqual(_must(self.store.next_item())["id"], high_id)
        self.assertNotEqual(low_id, high_id)

    def test_project_memory_metrics_render_none_yet_and_discovery_slices(self):
        dismissed_id = self.seed(key="dismissed-item")
        with self.store.db:
            self.store.disposition(dismissed_id, "dismissed", "Not needed")
            self.store.add_note("fact", "k1", "SQLite WAL mode enabled", source="verify")
            self.store.record_metric("run1", dismissed_id, "assess", "dismiss", 1.5, 0, 4, "m1")
        self.store.render()
        text = (self.home / "problems.md").read_text()
        self.assertLess(text.index("None yet."), text.index("Recent dispositions"))
        summary = self.store.metrics_summary()
        self.assertEqual(summary["phases"]["assess"]["count"], 1)
        self.assertEqual(summary["notes_count"], 1)
        for sub in ("mod_a", "mod_b"):
            (self.root / "src" / sub).mkdir()
            for idx in range(7):
                (self.root / "src" / sub / f"f{idx}.py").write_text("x=1\n")
        slices = state_mod.discovery_slices(self.config)
        self.assertIn("src/mod_a", slices)
        self.assertIn("src/mod_b", slices)

    def test_cli_stop_idle_no_orphan_and_config_metrics_status(self):
        for name in engine.distribution.CODE:
            if not (self.home / name).exists():
                (self.home / name).write_bytes((base.CONTROL / name).read_bytes())

        def cli(*args):
            return subprocess.run(
                [sys.executable, "-B", str(self.home / "run.py"), "--config", str(self.config_path), *args],
                cwd=self.root, capture_output=True, text=True, timeout=20,
            )

        # Stopping an already-stopped controller must not write an orphan STOP file.
        res = cli("stop")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("No active controller", res.stdout)
        self.assertFalse((self.config.runtime / "STOP").exists())

        # config set & show work without touching checkpoints.
        res = cli("config", "set", "ideation.max_open_ideas", "12")
        self.assertEqual(res.returncode, 0, res.stderr)
        shown = json.loads(cli("config", "show").stdout)
        self.assertEqual(shown["ideation"]["max_open_ideas"], 12)

        # status reports label (not bare int), queue_counts, and stop_requested.
        item_id = self.seed()
        self.controller.new_state(_must(self.store.item(item_id)))
        st = json.loads(cli("status").stdout)
        self.assertEqual(st["item"], "P-00001")
        self.assertEqual(st["item_id"], 1)
        self.assertFalse(st["stop_requested"])
        self.assertEqual(st["queue_counts"]["working"], 1)

        # metrics outputs JSON summary.
        met = json.loads(cli("metrics").stdout)
        self.assertIn("queue_counts", met)
        self.assertIn("phases", met)

    def test_transient_backoff_retries_and_budget_exhausted_skips_repair(self):
        # Verify show/search on fresh uninitialized DB give clean ValueError (exit 2), not traceback.
        fresh_home = self.base / "fresh-control"
        fresh_home.mkdir()
        for name in engine.distribution.CODE:
            (fresh_home / name).write_bytes((base.CONTROL / name).read_bytes())
        (fresh_home / "config.json").write_text(json.dumps({"root": str(self.root), "scope": ["src"]}))
        res = subprocess.run(
            [sys.executable, "-B", str(fresh_home / "run.py"), "--config", str(fresh_home / "config.json"), "search", "foo"],
            cwd=self.root, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("no state database yet", res.stderr)

        # Transient exit 75 retries without burning report repair, then succeeds.
        self.config.data["agent"] = {"driver": "hermes", "timeout_seconds": 5}
        self.config.data["transient_retry_limit"] = 2
        self.config.data["transient_backoff_seconds"] = 0
        self.seed()
        state = self.controller.new_state(_must(self.store.next_item()))
        calls = {"n": 0}

        def fake_execute(command, label, timeout=0, prompt=None, extra_env=None, **kwargs):
            calls["n"] += 1
            env_map = _must(extra_env)
            report_path = Path(env_map["LOOP_REPORT"])
            token = env_map["LOOP_RUN_ID"]
            phase = env_map["LOOP_PHASE"]
            if calls["n"] == 1:
                report_path.with_suffix(".invalid.json").write_text(json.dumps({
                    "run_id": token, "phase": phase, "item_id": "P-00001",
                    "category": "transient_failure", "error": "HTTP 429 rate limit",
                    "session_id": "s1", "artifact": str(self.config.runtime / "rejections/x.json"),
                }))
                return {"name": label, "exit_code": agents.AGENT_TRANSIENT, "tail": "429", "log": "x.log", "seconds": 0.1, "tool_calls": 0}
            rep = assessment("implement")
            rep["run_id"] = token
            report_path.write_text(json.dumps(rep))
            return {"name": label, "exit_code": 0, "tail": "", "log": "ok.log", "seconds": 0.1, "tool_calls": 2}

        with contextlib.redirect_stdout(io.StringIO()), patch.object(self.controller, "execute", side_effect=fake_execute):
            result = self.controller.worker(state, "assess")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(result["verdict"], "implement")

        # Budget exit 68 fails immediately as ItemFailure(budget_exhausted) with 0 repairs.
        state2 = self.controller.new_state(_must(self.store.item(1)))
        budget_calls = {"n": 0}

        def fake_budget(command, label, timeout=0, prompt=None, extra_env=None, **kwargs):
            budget_calls["n"] += 1
            env_map = _must(extra_env)
            report_path = Path(env_map["LOOP_REPORT"])
            report_path.with_suffix(".invalid.json").write_text(json.dumps({
                "run_id": env_map["LOOP_RUN_ID"], "phase": env_map["LOOP_PHASE"], "item_id": "P-00001",
                "category": "budget_exhausted", "error": "Iteration budget exhausted",
                "session_id": "s2", "artifact": str(self.config.runtime / "rejections/b.json"),
            }))
            return {"name": label, "exit_code": agents.AGENT_BUDGET, "tail": "budget", "log": "b.log", "seconds": 0.1, "tool_calls": 50}

        with contextlib.redirect_stdout(io.StringIO()), patch.object(self.controller, "execute", side_effect=fake_budget):
            with self.assertRaises(engine.ItemFailure) as ctx:
                self.controller.worker(state2, "assess")
        self.assertEqual(budget_calls["n"], 1)
        self.assertEqual(ctx.exception.blocker_kind, "budget_exhausted")

    def test_quarantine_succeeds_under_detached_umask_077(self):
        self.init_git()
        os.chmod(self.root / "src/value.txt", 0o664)
        self.config.data["commit_on_pass"] = True
        self.config.data["quarantine_policy"] = "auto"
        first = self.seed(key="timeout-item", title="Times out during implement")
        second = self.seed(key="clean-item", title="Completes after quarantine")

        def worker(state, phase):
            item_id = state["item_id"]
            if phase == "assess":
                return assessment("implement")
            if phase == "implement":
                if item_id == first:
                    (self.root / "src/value.txt").write_text("partial-dirty-edit")
                    (self.root / "src/new_migration.sql").write_text("CREATE TABLE t(x INT);")
                    raise engine.ItemFailure("implement timed out (1800s)", blocker_kind="timeout")
                (self.root / "src/value.txt").write_text("fixed")
                state["source"] = engine.snapshot(self.config)
                return base.report(phase="implement")
            return base.report(phase="verify", verdict="pass")

        old_umask = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(io.StringIO()), patch.object(self.controller, "worker", side_effect=worker):
                self.run_loop(max_items=1)
        finally:
            os.umask(old_umask)
        bad = _must(self.store.item(first))
        good = _must(self.store.item(second))
        self.assertEqual(bad["status"], "blocked")
        self.assertEqual(bad["blocker_kind"], "timeout")
        self.assertTrue(bad["quarantine_ref"] and Path(bad["quarantine_ref"]).is_file())
        self.assertFalse((self.root / "src/new_migration.sql").exists())
        self.assertEqual(good["status"], "done")
        self.assertEqual((self.root / "src/value.txt").read_text(), "fixed")


if __name__ == "__main__":
    unittest.main()
