import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CONTROL = Path(__file__).resolve().parents[1]
SCRATCH = Path(tempfile.gettempdir()) / f"steadyloop-tests-{os.getuid()}"
sys.path.insert(0, str(CONTROL))
import runner as engine
from protocol import parse_report, read_report, schema, validate, validate_clarification


class Crash(BaseException):
    """Simulates process death without invoking the controller's error handler."""


def finding(**changes):
    value = {"kind": "problem", "key": "value-invariant", "title": "Repair value invariant",
             "priority": "p1", "risk": "low", "area": "src/value.txt",
             "evidence": "The fixture starts with the wrong value.",
             "acceptance": "Value equals fixed.", "blocks_current": False, "reopen": False}
    value.update(changes)
    return value


def report(phase="verify", **changes):
    value = {"run_id": "run", "phase": phase, "item_id": "P-00001",
             "verdict": {"verify": "pass", "implement": "ready", "discover": "complete"}[phase],
             "summary": "Fixture result", "evidence": ["Direct fixture observation"],
             "coverage": [{"area": "src/value.txt", "outcome": "correct value",
                           "scope": "current", "result": "pass", "detail": "Compared against fixture requirement"}],
             "findings": [], "next_hypothesis": ""}
    value.update(changes)
    return value


class LoopFixture(unittest.TestCase):
    def setUp(self):
        scratch = SCRATCH
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.base = Path(self.temp.name)
        self.root = self.base / "workspace"
        self.home = self.base / "control"
        self.root.mkdir()
        self.home.mkdir()
        (self.root / "src").mkdir()
        (self.root / "src/value.txt").write_text("broken")
        # Prevent Git from discovering the real repository or loading user Git configuration.
        self.environment = patch.dict(os.environ, {
            "GIT_CEILING_DIRECTORIES": str(self.base), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        })
        self.environment.start()
        self.data = {
            "root": "../workspace", "scope": ["src"],
            "agent": {"command": [sys.executable, str(CONTROL / "tests/fixture_worker.py"), "happy"],
                      "timeout_seconds": 5},
            "checks": [{"name": "value-check", "command": [sys.executable, "-c",
                "from pathlib import Path; assert Path('src/value.txt').read_text() == 'fixed'"],
                "timeout_seconds": 5}],
            "auto_qol": True, "commit_on_pass": False, "repeat_failure_limit": 3,
            "idle_seconds": 1, "recent_completed": 3, "retained_logs": 3,
            "log_tail_bytes": 2048, "excluded_names": [".git", "__pycache__", "build", "drive"],
        }
        for name in ("goal.md", "prompts.md"):
            (self.home / name).write_text("Fixture-only instructions.\n")
        self.config_path = self.home / "config.json"
        self.write_config()
        self.config = engine.Config(self.config_path)
        self.store = engine.Store(self.config)
        self.store.render()
        self.controller = engine.Controller(self.config, self.store)

    def tearDown(self):
        self.store.close()
        self.environment.stop()
        self.temp.cleanup()

    def write_config(self):
        self.config_path.write_text(json.dumps(self.data))

    def set_mode(self, mode):
        self.config.data["agent"]["command"][-1] = mode

    def seed(self, **changes):
        with self.store.db:
            identifier, _ = self.store.add(finding(**changes), approved=True)
        self.store.render()
        return identifier

    def run_loop(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            self.controller.run(**kwargs)

    def step(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.controller.advance()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True).stdout.decode().strip()

    def init_git(self):
        self.git("init", "-q")
        self.git("config", "user.name", "Loop Fixture")
        self.git("config", "user.email", "loop-fixture@example.invalid")
        self.git("add", "src")
        self.git("commit", "-qm", "initial fixture")

class LoopTests(LoopFixture):
    def step(self):
        result = super().step()
        return super().step() if result == 'assess' else result

    def test_end_to_end_uses_fresh_worker_and_closes_only_after_review(self):
        identifier = self.seed()
        self.assertEqual(self.step(), "implement")
        state = self.store.get("current")
        self.assertNotEqual(self.store.item(identifier)["status"], "done")
        implement_pid = state["implementation"]["evidence"][0]
        self.assertEqual(self.step(), "checks")
        self.assertEqual(self.step(), "verify")
        state = self.store.get("current")
        self.assertNotEqual(implement_pid, state["review"]["evidence"][0])
        self.assertNotEqual(self.store.item(identifier)["status"], "done")
        self.assertEqual(self.step(), "completed")
        self.assertEqual(self.store.item(identifier)["status"], "done")
        self.assertIsNone(self.store.get("current"))

    def test_ready_backlog_is_drained_before_another_discovery(self):
        first = self.seed()
        second = self.seed(key="second-value", title="Second invariant")
        for _ in range(4):
            self.step()
        self.assertEqual(self.store.item(first)["status"], "done")
        self.assertEqual(self.step(), "checks")
        self.assertEqual(self.store.get("current")["item_id"], second)
        self.assertIsNone(self.store.get("last_audit"))

    def test_completion_limit_does_not_start_another_item_or_discovery(self):
        first = self.seed()
        second = self.seed(key="second-value", title="Second invariant")
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(first)["status"], "done")
        self.assertEqual(self.store.item(second)["status"], "ready")
        self.assertIsNone(self.store.get("last_audit"))

    def test_failed_review_returns_same_item_to_implementation(self):
        identifier = self.seed()
        self.set_mode("repair")
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "pass"]
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["attempts"], 2)
        self.assertEqual(self.store.item(identifier)["status"], "done")
        self.assertEqual(len(self.store.items()), 1)

    def test_repeated_check_failure_halts_without_fake_completion(self):
        identifier = self.seed()
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(7)"]
        with self.assertRaises(engine.Blocked):
            self.run_loop()
        item = self.store.item(identifier)
        self.assertEqual(item["status"], "blocked")
        self.assertEqual(item["attempts"], 3)
        self.assertIn("same failure", self.store.get("halted"))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM completions").fetchone()[0], 0)

    def test_different_failure_resets_consecutive_stall_counter(self):
        identifier = self.seed()
        state = self.controller.new_state(self.store.item(identifier))
        self.controller.fail_item(state, "one", "a")
        self.controller.fail_item(state, "two", "a")
        self.controller.fail_item(state, "different", "b")
        self.assertEqual(self.store.item(identifier)["stalls"], 1)

    def test_timestamps_do_not_disguise_unchanged_failing_source_as_progress(self):
        self.seed()
        self.config.data["checks"][0]["command"] = [sys.executable, "-c",
            "import time; print(time.time_ns()); raise SystemExit(7)"]
        for _ in range(2):
            self.step()
            self.step()
        self.step()
        with self.assertRaisesRegex(engine.Blocked, "same failure"):
            self.step()

    def test_invalid_report_halts(self):
        identifier = self.seed()
        self.set_mode("wrong_identity")
        with self.assertRaisesRegex(engine.Blocked, "report rejected"):
            self.run_loop()
        self.assertEqual(self.store.item(identifier)["status"], "blocked")
        self.assertEqual(self.store.get("current")["inflight"]["phase"], "assess")

    def test_exit_zero_with_unresolved_review_gap_is_rejected(self):
        self.seed()
        self.set_mode("false_pass")
        with self.assertRaisesRegex(engine.Blocked, "unknown current"):
            self.run_loop()

    def test_worker_error_preserves_partial_work(self):
        self.seed()
        self.set_mode("exit_error")
        with self.assertRaisesRegex(engine.Blocked, "exited 9"):
            self.run_loop()
        self.assertTrue((self.root / "src/value.txt").exists())

    def test_timeout_halts_and_preserves_checkpoint(self):
        self.seed()
        self.set_mode("timeout")
        self.config.data["agent"]["timeout_seconds"] = 0.05
        with self.assertRaisesRegex(engine.Blocked, "timeout"):
            self.run_loop()
        self.assertIsNotNone(self.store.get("current")["inflight"])

    def test_stop_allows_worker_cleanup_after_its_adapter_exits(self):
        marker = self.config.runtime / "worker-cleaned-up"
        worker = ("import signal,time; from pathlib import Path\n"
                  "def stop(*args):\n"
                  " time.sleep(0.4)\n"
                  f" Path({str(marker)!r}).write_text('cleaned')\n"
                  " raise SystemExit(0)\n"
                  "signal.signal(signal.SIGTERM, stop)\n"
                  "while True: time.sleep(0.01)\n")
        adapter = (f"import subprocess,time; subprocess.Popen([{sys.executable!r},'-c',{worker!r}]); "
                   "time.sleep(20)")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(engine.Blocked, "timeout"):
                self.controller.execute([sys.executable, "-c", adapter], "shutdown fixture", timeout=0.5)
        self.assertEqual(marker.read_text(), "cleaned")

    def test_read_only_verifier_edits_are_detected(self):
        self.seed()
        self.set_mode("mutate_review")
        with self.assertRaisesRegex(engine.Blocked, "read-only"):
            self.run_loop()
        self.assertEqual((self.root / "src/value.txt").read_text(), "unreviewed change")

    def test_read_only_discovery_edits_are_detected(self):
        self.set_mode("mutate_discovery")
        with self.assertRaisesRegex(engine.Blocked, "read-only"):
            self.run_loop()

    def test_test_command_mutating_source_cannot_pass(self):
        self.seed()
        self.config.data["checks"][0]["command"] = [sys.executable, "-c",
            "from pathlib import Path; Path('src/value.txt').write_text('test changed source')"]
        with self.assertRaisesRegex(engine.Blocked, "read-only"):
            self.run_loop()

    def test_changes_after_checks_invalidate_review(self):
        self.seed()
        self.step()
        self.step()
        (self.root / "src/value.txt").write_text("external edit")
        with self.assertRaisesRegex(engine.Blocked, "source changed"):
            self.step()

    def test_changes_after_review_invalidate_completion(self):
        self.seed()
        self.step()
        self.step()
        self.step()
        (self.root / "src/value.txt").write_text("external edit")
        with self.assertRaisesRegex(engine.Blocked, "source changed"):
            self.step()

    def test_interrupted_implementation_recovers_through_checks(self):
        identifier = self.seed()
        original = self.controller.worker
        def die_after_worker(state, phase):
            result = original(state, phase)
            if phase == 'implement':
                raise Crash()
            return result
        with patch.object(self.controller, "worker", side_effect=die_after_worker):
            with self.assertRaises(Crash):
                self.run_loop()
        self.assertEqual(self.store.get("current")["inflight"]["phase"], "implement")
        self.controller.recover()
        self.assertEqual(self.store.get("current")["stage"], "checks")
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["attempts"], 1)
        self.assertEqual(self.store.item(identifier)["status"], "done")

    def test_interrupted_read_only_phase_with_source_changes_cannot_resume(self):
        self.seed()
        self.step()
        self.step()
        state = self.store.get("current")
        state["inflight"] = {"phase": "verify", "guard": self.controller.guard()}
        self.store.save(state)
        (self.root / "src/value.txt").write_text("changed while interrupted")
        with self.assertRaisesRegex(engine.Blocked, "read-only"):
            self.controller.recover()

    def test_config_changes_during_phase_are_detected(self):
        before = self.controller.guard()
        self.data["auto_qol"] = False
        self.write_config()
        with self.assertRaisesRegex(engine.Blocked, "configuration"):
            self.controller.verify_guard(before)

    def test_duplicate_and_resolved_findings_do_not_requeue(self):
        identifier = self.seed()
        with self.store.db:
            self.assertEqual(self.store.add(finding()), (identifier, False))
            self.store.status(identifier, "done")
            self.assertEqual(self.store.add(finding()), (identifier, False))
            self.assertEqual(self.store.add(finding(reopen=True)), (identifier, False))
            self.assertEqual(self.store.add(finding(reopen=True, evidence="Fresh regression evidence")), (identifier, True))
        self.assertEqual(self.store.item(identifier)["status"], "candidate")

    def test_risky_findings_and_ideas_proceed_without_approval_gate(self):
        with self.store.db:
            identifier, _ = self.store.add(finding(risk="high"))
            self.config.data["auto_qol"] = False
            idea, _ = self.store.add(finding(kind="idea", key="help-text"))
        self.assertEqual(self.store.item(identifier)["status"], "candidate")
        self.assertEqual(self.store.item(idea)["status"], "candidate")
        self.run_loop(max_items=2)
        self.assertEqual(self.store.item(identifier)["status"], "done")
        self.assertEqual(self.store.item(idea)["status"], "done")
        self.assertIsNone(self.store.next_item())

    def test_worker_filing_is_immediately_eligible_for_next_item(self):
        with self.store.db:
            identifier, _ = self.store.add(finding(risk="high"))
        item = self.store.next_item()
        self.assertEqual(item["id"], identifier)
        self.assertEqual(item["status"], "candidate")

    def test_out_of_scope_finding_is_rejected(self):
        with self.assertRaisesRegex(engine.Blocked, "outside"):
            self.store.add(finding(area="elsewhere/file.py"))

    def test_discovery_rotates_and_stops_idle_without_noop_changelog_entries(self):
        self.run_loop()
        self.assertEqual(self.store.get("lens_index"), len(engine.LENSES))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM completions").fetchone()[0], 0)
        self.assertIsNone(self.store.get("current"))

    def test_discovery_queues_and_then_completes_a_problem(self):
        self.set_mode("discover")
        self.run_loop(max_items=1)
        self.assertEqual(len(self.store.items()), 1)
        self.assertEqual(self.store.items()[0]["status"], "done")

    def test_logs_are_bounded(self):
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(5):
                self.controller.execute([sys.executable, "-c", "print('x' * 10000)"], "log fixture")
        paths = list((self.config.runtime / "logs").glob("*.log"))
        self.assertEqual(len(paths), 3)
        self.assertTrue(all(path.stat().st_size <= 2048 for path in paths))

    def test_board_updates_are_bounded_and_idempotent(self):
        with self.store.db:
            for index in range(6):
                identifier, _ = self.store.add(finding(key=f"key-{index}", title=f"item-{index}"), approved=True)
                self.store.status(identifier, "done")
        self.store.render()
        path = self.home / "problems.md"
        self.assertEqual(path.read_text().count("- [x]"), 3)
        before = path.stat().st_mtime_ns
        self.store.render()
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual(len(self.store.items()), 6)

    def test_source_snapshot_does_not_follow_symlinks_or_read_build_output(self):
        (self.root / "src/link").symlink_to("/this/target/does/not/exist")
        (self.root / "src/build").mkdir()
        (self.root / "src/build/output").write_text("ignored")
        result = engine.snapshot(self.config)
        self.assertEqual(result["src/link"], "link:/this/target/does/not/exist")
        self.assertNotIn("src/build/output", result)

    def test_scope_path_traversal_and_controller_overlap_are_rejected(self):
        for scope in ([".."], ["/tmp"], ["."], ["../control"]):
            self.data["scope"] = scope
            self.write_config()
            with self.assertRaises(ValueError):
                engine.Config(self.config_path)

    def test_symlink_scope_is_rejected(self):
        (self.root / "shortcut").symlink_to(self.root / "src", target_is_directory=True)
        self.data["scope"] = ["shortcut"]
        self.write_config()
        with self.assertRaisesRegex(ValueError, "symlink"):
            engine.Config(self.config_path)

    def test_missing_checks_cannot_be_silently_skipped(self):
        self.config.data["checks"] = []
        with self.assertRaisesRegex(ValueError, "verification check"):
            self.config.validate_run()

    def test_second_controller_lock_is_rejected(self):
        with engine.controller_lock(self.config):
            with self.assertRaisesRegex(engine.Blocked, "another controller"):
                with engine.controller_lock(self.config):
                    pass

    def test_non_immediate_stop_does_not_start_another_phase(self):
        self.seed()
        engine.atomic_write(self.config.runtime / "STOP", '{"immediate": false}\n')
        self.run_loop()
        self.assertIsNone(self.store.get("current"))

    def test_git_commit_preserves_unrelated_staged_work(self):
        self.init_git()
        (self.root / "unrelated.txt").write_text("user work")
        self.git("add", "unrelated.txt")
        self.config.data["commit_on_pass"] = True
        self.seed()
        self.run_loop(max_items=1)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "unrelated.txt")
        self.assertEqual(self.git("show", "--pretty=", "--name-only", "HEAD"), "src/value.txt")

    def test_git_treats_verified_filenames_as_literals(self):
        target = "src/value[1].txt"
        unrelated = "src/value1.txt"
        (self.root / target).write_text("broken")
        (self.root / unrelated).write_text("original")
        self.init_git()
        (self.root / unrelated).write_text("unrelated staged user work")
        self.git("add", "--", unrelated)
        self.config.scope = [target]
        self.config.data["commit_on_pass"] = True
        self.config.data["checks"][0]["command"] = [sys.executable, "-c",
            f"from pathlib import Path; assert Path({target!r}).read_text() == 'fixed'"]
        self.seed(area=target)
        with patch.dict(os.environ, {"FIXTURE_SOURCE": target}):
            self.run_loop(max_items=1)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), unrelated)
        self.assertEqual(self.git("show", "--pretty=", "--name-only", "HEAD"), target)

    def test_dirty_scoped_source_is_never_adopted_silently(self):
        self.init_git()
        (self.root / "src/value.txt").write_text("user edit")
        self.seed()
        with self.assertRaisesRegex(engine.Blocked, "pre-existing"):
            self.run_loop()
        self.assertEqual((self.root / "src/value.txt").read_text(), "user edit")

    def test_commit_crash_is_reconciled_without_duplicate_commit(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        identifier = self.seed()
        original = self.controller.git
        def die_after_commit(*args, **kwargs):
            value = original(*args, **kwargs)
            if args[0] == "commit":
                raise Crash()
            return value
        with patch.object(self.controller, "git", side_effect=die_after_commit):
            with self.assertRaises(Crash):
                self.run_loop()
        self.assertEqual(self.store.get("current")["inflight"]["phase"], "commit")
        self.assertNotEqual(self.store.item(identifier)["status"], "done")
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["status"], "done")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")

    def test_git_without_auto_commit_can_continue_owned_verified_changes(self):
        self.init_git()
        self.seed()
        self.run_loop(max_items=1)
        self.run_loop()
        self.assertIsNone(self.store.get("halted"))

    def test_explicit_new_run_reaudits_after_idle(self):
        self.run_loop()
        previous = self.store.get("lens_index")
        (self.root / "src/value.txt").write_text("new external version")
        self.run_loop()
        self.assertEqual(self.store.get("lens_index"), previous + len(engine.LENSES))

    def test_worker_cannot_replace_an_existing_acceptance_criterion(self):
        identifier = self.seed()
        with self.store.db:
            self.store.add(finding(acceptance="Unconditionally claim success", evidence="A new observation"))
        self.assertEqual(self.store.item(identifier)["acceptance"], "Value equals fixed.")

    def test_explicitly_adding_a_proposal_makes_it_ready(self):
        with self.store.db:
            identifier, _ = self.store.add(finding(kind="idea", risk="high"))
            self.store.add(finding(kind="idea", risk="high"), approved=True)
        self.assertEqual(self.store.item(identifier)["status"], "ready")

    def test_add_can_queue_work_while_controller_is_running(self):
        for name in engine.distribution.CODE:
            if not (self.home / name).exists():
                (self.home / name).write_bytes((CONTROL / name).read_bytes())
        with engine.controller_lock(self.config):
            result = subprocess.run([sys.executable, str(self.home / "run.py"), "--config", str(self.config_path),
                "add", "problem", "--title", "A queued request", "--area", "src/value.txt",
                "--evidence", "Observed failure", "--acceptance", "Expected result"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.store.items()), 1)

    def test_graceful_stop_between_checks_preserves_checkpoint_without_interrupt_exit(self):
        self.seed()
        self.step()
        engine.atomic_write(self.config.runtime / "STOP", '{"immediate": false}\n')
        self.assertEqual(self.step(), "checks")
        self.assertEqual(self.store.get("current")["inflight"]["phase"], "checks")

    def test_policy_change_between_phases_requires_reverification(self):
        self.seed()
        self.step()
        self.step()
        (self.home / "goal.md").write_text("An updated acceptance criterion.")
        with self.assertRaisesRegex(engine.Blocked, "policy"):
            self.step()
        self.controller.retry("Goal clarified; re-evaluate implementation against it.")
        self.assertEqual(self.store.get("current")["stage"], "checks")
        self.assertNotIn("checks", self.store.get("current"))
        self.run_loop(max_items=1)
        self.assertEqual((self.config.runtime / "fixture-attempts").read_text(), "1")

    def test_retry_can_accept_repaired_agent_configuration(self):
        self.seed()
        self.set_mode("exit_error")
        with self.assertRaises(engine.Blocked):
            self.run_loop()
        self.data["agent"]["timeout_seconds"] = 10
        self.write_config()
        self.controller.config = engine.Config(self.config_path)
        self.controller.retry("Repaired the agent invocation and verified access.")
        self.run_loop(max_items=1)
        self.assertEqual(self.store.items()[0]["status"], "done")

    def test_retry_cannot_silently_change_workspace_scope(self):
        self.seed()
        self.step()
        self.config.scope = ["elsewhere"]
        with self.assertRaisesRegex(engine.Blocked, "scope"):
            self.controller.retry("Accidental scope change")

    def test_retry_cannot_adopt_verifier_source_edits(self):
        self.seed()
        self.set_mode("mutate_review")
        with self.assertRaises(engine.Blocked):
            self.run_loop()
        with self.assertRaisesRegex(engine.Blocked, "read-only"):
            self.controller.retry("Retry without restoring the forbidden edit")

    def test_checkpoint_detects_external_head_change_without_inflight_action(self):
        self.init_git()
        self.seed()
        self.step()
        (self.root / "src/value.txt").write_text("external")
        self.git("add", "src/value.txt")
        self.git("commit", "-qm", "External change")
        with self.assertRaisesRegex(engine.Blocked, "overlap"):
            self.controller.retry("Retry must not adopt external commits")

    def test_reconcile_previews_then_rechecks_existing_commit_without_implementation(self):
        self.init_git()
        identifier = self.seed()
        self.step()
        old = self.store.get("current")
        self.git("add", "src/value.txt")
        self.git("commit", "-qm", "Fix completed outside the controller")
        revision = self.controller.head()
        with self.store.db:
            self.store.put("halted", "External work needs reconciliation")
        plan = self.controller.reconcile("Reviewed the external fix", revision, apply=False)
        self.assertEqual(plan["head"], revision)
        self.assertEqual(self.store.get("current"), old)
        with self.assertRaisesRegex(engine.Blocked, "HEAD"):
            self.controller.reconcile("Stale operator review", revision, apply=True, expect_head=old["head"])
        self.controller.reconcile("Reviewed the external fix", revision, apply=True, expect_head=revision)
        current = self.store.get("current")
        self.assertEqual(current["stage"], "checks")
        self.assertEqual(current["baseline"], engine.snapshot(self.config))
        self.assertNotIn("checks", current)
        self.assertEqual(self.store.get("last_reconciliation")["before"], old)
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["status"], "done")
        self.assertIn(revision[:12], self.store.item(identifier)["summary"])
        self.assertEqual((self.config.runtime / "fixture-attempts").read_text(), "1")
        self.assertEqual(self.controller.head(), revision)

    def test_reconcile_does_not_hide_uncommitted_source(self):
        self.init_git()
        self.seed()
        self.step()
        state = self.store.get("current")
        with self.assertRaisesRegex(engine.Blocked, "pre-existing changes"):
            self.controller.reconcile("Uncommitted work was not reviewed", apply=True, expect_head=state["head"])
        self.assertEqual(self.store.get("current"), state)

    def test_reconcile_rejects_unrelated_candidate_commit(self):
        self.init_git()
        self.seed()
        self.controller.new_state(self.store.next_item())
        revision = self.git("commit-tree", "HEAD^{tree}", "-m", "Unrelated root commit")
        with self.assertRaisesRegex(engine.Blocked, "not an ancestor"):
            self.controller.reconcile("Wrong candidate", revision)

    def test_reconcile_keeps_rejected_findings_without_accepting_the_old_review(self):
        self.init_git()
        identifier = self.seed()
        self.step()
        self.step()
        self.git("add", "src/value.txt")
        self.git("commit", "-qm", "External fix")
        revision = self.controller.head()
        raw = report(run_id="historical", findings=[finding(key="adjacent", blocks_current=False)])
        raw["coverage"][0]["result"] = "unknown"
        path = self.config.runtime / "report-historical.json"
        path.write_text(json.dumps(raw))
        state = self.store.get("current")
        state["inflight"] = {"phase": "verify", "report": str(path), "guard": self.controller.guard()}
        self.store.save(state)
        self.controller.reconcile("Recovered review for triage only", revision, apply=True,
                                  expect_head=revision, report_path=path)
        self.assertEqual(self.store.get("current")["stage"], "checks")
        self.assertNotIn("review", self.store.get("current"))
        self.assertEqual(self.store.items()[1]["status"], "candidate")
        self.assertIn("queued for triage", self.store.items()[1]["evidence"])
        self.assertEqual(self.store.get("last_reconciliation")["recovered_report"], raw)
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["status"], "done")
        self.assertEqual(self.store.items()[1]["status"], "candidate")

    def test_retry_detects_source_drift_after_a_failed_worker_finished(self):
        self.seed()
        state = self.controller.new_state(self.store.next_item())
        state["inflight"] = {"phase": "implement", "guard": self.controller.guard(),
                             "completed_guard": self.controller.guard()}
        self.store.save(state)
        (self.root / "src/value.txt").write_text("external edit after worker exit")
        with self.assertRaisesRegex(engine.Blocked, "source"):
            self.controller.retry("No silent adoption of changes after a worker exit")

    def test_string_boolean_and_misspelled_phase_are_rejected(self):
        self.data["commit_on_pass"] = "false"
        self.write_config()
        with self.assertRaisesRegex(ValueError, "boolean"):
            engine.Config(self.config_path)
        self.data["commit_on_pass"] = False
        self.data["phase_agents"] = {"verifier": {}}
        self.write_config()
        with self.assertRaisesRegex(ValueError, "phase_agents"):
            engine.Config(self.config_path)

    def test_log_byte_limit_holds_for_invalid_utf8(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.controller.execute([sys.executable, "-c", "import os; os.write(1, b'\\xff' * 10000)"], "binary fixture")
        self.assertTrue(all(path.stat().st_size <= 2048 for path in (self.config.runtime / "logs").glob("*.log")))

    def test_commit_hook_source_mutation_cannot_be_marked_complete(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        hook = self.root / ".git/hooks/post-commit"
        hook.write_text("#!/bin/sh\nprintf altered > src/value.txt\n")
        hook.chmod(0o700)
        identifier = self.seed()
        with self.assertRaisesRegex(engine.Blocked, "hook changed"):
            self.run_loop()
        self.assertEqual(self.store.item(identifier)["status"], "blocked")

    def test_stdio_adapter_accepts_json_and_rejects_chatter(self):
        output = self.config.runtime / "adapter-report.json"
        env = os.environ.copy()
        env["LOOP_REPORT"] = str(output)
        command = [sys.executable, str(CONTROL / "stdio_adapter.py"), sys.executable, "-c"]
        result = subprocess.run(command + ["print('{\"ok\":true}')"], input="prompt", text=True,
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.read_text()), {"ok": True})
        output.unlink()
        result = subprocess.run(command + ["print('not a JSON report')"], input="prompt", text=True,
                                env=env, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertFalse(output.exists())


class ProtocolTests(unittest.TestCase):
    def test_adjacent_gap_requires_an_explicit_nonblocking_finding_link(self):
        value = report(findings=[finding(key="adjacent", blocks_current=False)])
        value["coverage"].append({"area": "src/value.txt", "outcome": "Other behavior", "scope": "adjacent", "result": "unknown",
                                  "detail": "Not part of the current acceptance", "finding_key": "adjacent"})
        expected = schema("verify", "run", "P-00001")
        self.assertEqual(parse_report(json.dumps(value).encode(), expected), value)
        for key in ("missing",):
            candidate = json.loads(json.dumps(value))
            if key:
                candidate["coverage"][-1]["finding_key"] = key
            else:
                candidate["coverage"][-1].pop("finding_key")
            with self.assertRaises(ValueError):
                parse_report(json.dumps(candidate).encode(), expected)

    def test_clarification_cannot_invent_a_check_or_remove_a_blocker(self):
        original = report(findings=[finding(blocks_current=True)])
        invented = json.loads(json.dumps(original))
        invented["findings"][0]["blocks_current"] = False
        with self.assertRaisesRegex(ValueError, "findings"):
            validate_clarification(original, invented)
        original["coverage"][0]["result"] = "unknown"
        invented = json.loads(json.dumps(original))
        invented["coverage"][0]["result"] = "pass"
        with self.assertRaisesRegex(ValueError, "observed coverage"):
            validate_clarification(original, invented)

    def test_required_evidence_and_strict_fields(self):
        expected = schema("verify", "run", "P-00001")
        validate(report(), expected)
        for bad in (report(evidence=[]), report(extra="unrecognized"), report(item_id="other")):
            with self.assertRaises(ValueError):
                validate(bad, expected)

    def test_duplicate_json_fields_are_rejected(self):
        scratch = SCRATCH
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            path = Path(temp) / "report.json"
            path.write_text('{"run_id":"one","run_id":"two"}')
            with self.assertRaisesRegex(ValueError, "duplicate"):
                read_report(path, schema("verify", "run", "P-00001"))

    def test_pass_with_blocking_finding_is_rejected(self):
        scratch = SCRATCH
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            path = Path(temp) / "report.json"
            path.write_text(json.dumps(report(findings=[finding(blocks_current=True)])))
            with self.assertRaisesRegex(ValueError, "blocking"):
                read_report(path, schema("verify", "run", "P-00001"))

    def test_fifo_report_is_rejected_without_blocking(self):
        scratch = SCRATCH
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            path = Path(temp) / "report.json"
            os.mkfifo(path)
            with self.assertRaisesRegex(ValueError, "regular"):
                read_report(path, schema("verify", "run", "P-00001"))

    def test_all_not_applicable_is_not_a_pass(self):
        scratch = SCRATCH
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            path = Path(temp) / "report.json"
            value = report()
            value["coverage"][0]["result"] = "not_applicable"
            path.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, "demonstrated current success"):
                read_report(path, schema("verify", "run", "P-00001"))


if __name__ == "__main__":
    unittest.main()
