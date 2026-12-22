"""Regressions for 2.1.0 architectural hardening, state guards, and lifecycle safety."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import agents
import lifecycle
import protocol
import runner as engine
import state as state_mod
import test_loop as base
import workspace
from test_redesign import assessment


class HardeningTests(base.LoopFixture):
    def test_rejecting_blocked_checkpoint_requires_reverting_edits_then_clears_state(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        self.config.data["repeat_failure_limit"] = 1
        self.config.data["quarantine_policy"] = "never"
        self.config.data["checks"][0]["command"] = [sys.executable, "-c", "raise SystemExit(7)"]
        with self.store.db:
            identifier, _ = self.store.add(base.finding())
            second, _ = self.store.add(base.finding(key="next-item", title="Next item"))
        with self.assertRaisesRegex(engine.Blocked, "same failure"):
            self.run_loop(max_items=1)
        label = self.store.item(identifier)["label"]
        self.assertEqual(self.store.item(identifier)["status"], "blocked")
        dismiss_args = argparse.Namespace(action="dismiss", id=label, reason="Abandoning stuck item")
        with self.assertRaisesRegex(engine.Blocked, "revert or move preserved edits"):
            engine.queue_action(dismiss_args, self.store)
        (self.root / "src/value.txt").write_text("broken")
        with contextlib.redirect_stdout(io.StringIO()):
            engine.queue_action(dismiss_args, self.store)
        self.assertEqual(self.store.item(identifier)["status"], "dismissed")
        self.assertIsNone(self.store.get("current"))
        self.assertIsNone(self.store.get("halted"))
        self.assertEqual(self.store.get("last_abandoned")["item_id"], identifier)
        self.assertEqual(self.store.next_item()["id"], second)

    def test_legacy_proposed_items_are_automatically_picked_and_completed(self):
        with self.store.db:
            identifier, _ = self.store.add(base.finding(risk="high"))
            self.store.disposition(identifier, "proposed", "Legacy 2.0 proposal")
        self.assertEqual(self.store.next_item()["id"], identifier)
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["status"], "done")

    def test_external_commit_before_implement_returns_to_assess_not_checks(self):
        self.init_git()
        self.seed()
        self.assertEqual(self.step(), "assess")
        self.assertEqual(self.store.get("current")["stage"], "implement")
        (self.root / "notes.txt").write_text("Operator note before implementation")
        self.git("add", "notes.txt")
        self.git("commit", "-qm", "Disjoint operator note")
        self.assertEqual(self.step(), "workspace_updated")
        self.assertEqual(self.store.get("current")["stage"], "assess")

    def test_worker_commit_inside_scope_during_implement_is_blocked(self):
        self.init_git()
        self.seed()
        self.assertEqual(self.step(), "assess")
        original = self.controller.execute
        def worker_commits(*args, **kwargs):
            result = original(*args, **kwargs)
            self.git("add", "src/value.txt")
            self.git("commit", "-qm", "Unauthorized worker commit")
            return result
        with patch.object(self.controller, "execute", side_effect=worker_commits):
            with self.assertRaisesRegex(engine.Blocked, "worker commits are forbidden"):
                self.step()

    def test_uncommitted_edit_during_report_only_implement_with_external_commit_is_blocked(self):
        self.init_git()
        self.seed()
        self.step()
        self.step()
        state = self.store.get("current")
        before = self.controller.guard()
        state["inflight"] = {"phase": "implement", "report_only": True, "guard": before}
        self.store.save(state)
        (self.root / "notes.txt").write_text("External note")
        self.git("add", "notes.txt")
        self.git("commit", "-qm", "External note")
        (self.root / "src/value.txt").write_text("sneaky edit during report repair")
        with self.assertRaisesRegex(engine.Blocked, "ownership is ambiguous"):
            self.controller.adopt_external(state, before)

    def test_failed_worktree_pending_review_blocks_other_items_and_discovery(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        workspace.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        (self.root / "operator.txt").write_text("Operator commit")
        self.git("add", "operator.txt")
        self.git("commit", "-qm", "Operator commit")
        other = self.seed(key="other-item", title="Other queued item")
        workspace.sync(self.controller)
        pending_id = self.store.get("workspace")["pending_review"]
        self.assertEqual(self.store.next_item()["id"], pending_id)
        with self.store.db:
            self.store.disposition(pending_id, "deferred", "Waiting on combined conflict review")
        self.assertIsNone(self.store.next_item())
        with self.assertRaisesRegex(engine.Blocked, "combined-tree verification"):
            self.step()
        self.assertEqual(self.store.item(other)["status"], "ready")

    def test_worktree_status_and_sync_survive_detached_origin_head_and_integrate_refuses_it(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        info = workspace.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        self.git("checkout", "--detach", "HEAD")
        status = workspace.state(self.controller)
        self.assertEqual(status["mode"], "isolated")
        self.assertIsNone(status["origin_branch"])
        self.assertEqual(status["origin_head"], info["base"])
        synced = workspace.sync(self.controller)
        self.assertEqual(synced["origin_head"], info["base"])
        with self.assertRaisesRegex(ValueError, "switch back before integrating"):
            workspace.integrate(self.controller, info["base"])

    def test_worktree_remove_round_trip_and_unintegrated_guard(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        info = workspace.create(self.controller, engine.atomic_write)
        self.seed()
        self.run_loop(max_items=1)
        with self.assertRaisesRegex(ValueError, "unintegrated commits"):
            workspace.remove(self.controller, engine.atomic_write)
        workspace.integrate(self.controller, info["base"])
        removed = workspace.remove(self.controller, engine.atomic_write)
        self.assertEqual(removed["mode"], "shared")
        self.assertFalse(Path(info["path"]).exists())
        self.assertIsNone(self.store.get("workspace"))
        self.assertEqual(self.config.root, self.root)
        # Creating a fresh worktree afterwards must succeed cleanly.
        recreated = workspace.create(self.controller, engine.atomic_write)
        self.seed(key="unintegrated-item", title="Unintegrated item")
        (self.config.root / "src/value.txt").write_text("broken")
        subprocess.run(["git", "commit", "-qam", "break"], cwd=self.config.root, check=True)
        self.run_loop(max_items=1)
        forced = workspace.remove(self.controller, engine.atomic_write, force=True)
        self.assertEqual(forced["mode"], "shared")
        self.assertFalse(Path(recreated["path"]).exists())

    def test_snapshot_skips_gitignored_untracked_files_and_keeps_tracked_ones(self):
        self.init_git()
        (self.root / ".gitignore").write_text("*.tsbuildinfo\ndist-types/\nsrc/gen/\n")
        (self.root / "src/gen").mkdir()
        (self.root / "src/gen/keep.txt").write_text("tracked")
        self.git("add", ".gitignore")
        self.git("add", "-f", "src/gen/keep.txt")
        self.git("commit", "-qm", "add gitignore and tracked file")
        (self.root / "src/dist-types").mkdir()
        (self.root / "src/dist-types/a.d.ts").write_text("generated")
        (self.root / "src/cache.tsbuildinfo").write_text("cache")
        (self.root / "src/gen/skip.tmp").write_text("ignored")
        snap = engine.snapshot(self.config)
        self.assertIn("src/value.txt", snap)
        self.assertIn("src/gen/keep.txt", snap)
        self.assertNotIn("src/dist-types/a.d.ts", snap)
        self.assertNotIn("src/cache.tsbuildinfo", snap)
        self.assertNotIn("src/gen/skip.tmp", snap)
        # A check generating a gitignored file must not fail read-only guard or git add.
        self.config.data["commit_on_pass"] = True
        self.config.data["checks"][0]["command"] = [
            sys.executable, "-c",
            "from pathlib import Path; Path('src/check.tsbuildinfo').write_text('tmp'); "
            "assert Path('src/value.txt').read_text() == 'fixed'",
        ]
        identifier = self.seed()
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)["status"], "done")

    def test_snapshot_hash_cache_respects_racy_window(self):
        target = self.root / "src/value.txt"
        old_time = time.time() - 60
        os.utime(target, (old_time, old_time))
        first = engine.snapshot(self.config)["src/value.txt"]
        second = engine.snapshot(self.config)["src/value.txt"]
        self.assertEqual(first, second)
        # Same byte length overwrite within the racy window must never return stale cached hash.
        target.write_text("fixed!")
        third = engine.snapshot(self.config)["src/value.txt"]
        target.write_text("other!")
        fourth = engine.snapshot(self.config)["src/value.txt"]
        self.assertNotEqual(third, fourth)

    def test_clean_store_open_performs_no_writes(self):
        # Hold an explicit write lock on a separate connection; clean Store open must not block or fail.
        blocker = sqlite3.connect(self.config.runtime / "state.sqlite3", timeout=0.1)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            reader = engine.Store(self.config)
            try:
                self.assertEqual(reader.items(), [])
            finally:
                reader.close()
            blocker.rollback()
        finally:
            blocker.close()

    def test_out_of_scope_adjacent_finding_logs_event_without_halting_review(self):
        identifier = self.seed()
        report = base.report(verdict="pass", findings=[base.finding(
            key="out-of-scope-doc", area="docs/notes.md", blocks_current=False)])
        with contextlib.redirect_stdout(io.StringIO()), self.store.db:
            added = self.controller.merge_findings(report, identifier)
        self.assertEqual(added, 0)
        events = [dict(row) for row in self.store.db.execute("SELECT * FROM events WHERE kind='out_of_scope'")]
        self.assertEqual(len(events), 1)
        self.assertIn("docs/notes.md", events[0]["detail"])

    def test_commit_clears_resolution_request_and_reopen_resets_stale_fields_and_blocks_worker_undismiss(self):
        self.init_git()
        self.config.data["commit_on_pass"] = True
        identifier = self.seed()
        (self.root / "src/value.txt").write_text("fixed")
        self.git("commit", "-qam", "operator fix")
        with self.store.db:
            self.store.db.execute("UPDATE items SET resolution_request=? WHERE id=?", ("external", identifier))
        self.run_loop(max_items=1)
        done_item = self.store.item(identifier)
        self.assertEqual(done_item["status"], "done")
        self.assertEqual(done_item["resolution_request"], "")
        # Worker reopening a previously operator-approved done item must reset approved=0 and upgrade risk.
        with self.store.db:
            reopened_id, is_new = self.store.add(base.finding(
                reopen=True, risk="high", evidence="Fresh regression observed"))
        self.assertEqual((reopened_id, is_new), (identifier, True))
        reopened = self.store.item(identifier)
        self.assertEqual(reopened["status"], "candidate")
        self.assertEqual(reopened["approved"], 0)
        self.assertEqual(reopened["risk"], "high")
        # Worker cannot reopen a dismissed item even with reopen=True and fresh evidence.
        with self.store.db:
            self.store.disposition(identifier, "dismissed", "Intentional behavior")
            same_id, was_reopened = self.store.add(base.finding(
                reopen=True, evidence="Different wording trying to reopen"))
        self.assertEqual((same_id, was_reopened), (identifier, False))
        self.assertEqual(self.store.item(identifier)["status"], "dismissed")

    def test_dismiss_does_not_reset_empty_audits_in_watch_mode(self):
        for _ in engine.LENSES:
            self.step()
        self.assertEqual(self.step(), "idle")
        with self.store.db:
            deferred, _ = self.store.add(base.finding(key="style-only", risk="high"))
            self.store.disposition(deferred, "deferred", "Postponed item")
        with contextlib.redirect_stdout(io.StringIO()):
            engine.queue_action(
                argparse.Namespace(action="dismiss", id=self.store.item(deferred)["label"], reason="Not needed"),
                self.store,
            )
        self.assertEqual(self.store.get("empty_audits"), len(engine.LENSES))
        with patch.object(self.controller, "worker", side_effect=AssertionError("unexpected re-audit")):
            self.assertEqual(self.step(), "idle")

    def test_setup_preserves_phase_agents_and_ignores_terminal_out_of_scope_items(self):
        (self.root / "old").mkdir()
        (self.root / "old/file.txt").write_text("legacy")
        self.data["scope"] = ["src", "old"]
        self.data["phase_agents"] = {"verify": {"driver": "hermes", "profile": "reviewer", "model": "m1", "timeout_seconds": 0}}
        self.write_config()
        self.config = engine.Config(self.config_path)
        self.store.config = self.config
        with self.store.db:
            old_id, _ = self.store.add(base.finding(key="old-item", area="old/file.txt"))
            self.store.disposition(old_id, "dismissed", "Retired module")
        args = argparse.Namespace(
            root=None, scope=["src"],
            check_json=[json.dumps([sys.executable, "-c", "pass"])],
            agent="hermes", profile=None, goal="Keep src healthy", no_commit=True,
        )
        engine.configure(args, self.config, self.store)
        saved = json.loads(self.config_path.read_text())
        self.assertEqual(saved["scope"], ["src"])
        self.assertEqual(saved["phase_agents"]["verify"]["model"], "m1")

    def test_reconcile_detects_post_reconcile_uncommitted_drift(self):
        self.init_git()
        self.seed()
        self.step()
        self.step()
        self.git("add", "src/value.txt")
        self.git("commit", "-qm", "External fix")
        revision = self.controller.head()
        self.controller.reconcile("Reviewed external fix", revision, apply=True, expect_head=revision)
        (self.root / "src/value.txt").write_text("unreviewed drift after reconcile")
        with self.assertRaisesRegex(engine.Blocked, "source changed outside"):
            self.step()

    def test_protocol_reports_exact_string_length_limits_and_prompts_list_caps(self):
        expected = protocol.schema("verify", "run", "P-00001")
        oversized = base.report(summary="x" * 8500)
        with self.assertRaisesRegex(ValueError, r"string length 8500 outside 1\.\.8000"):
            protocol.parse_report(json.dumps(oversized).encode(), expected)
        prompts_text = (base.CONTROL / "prompts.md").read_text(encoding="utf-8")
        self.assertIn("8000", prompts_text)
        self.assertIn("8000", engine.REPORT_CAPS_HINT)
        verify_only = engine.phase_prompt(prompts_text, "verify")
        self.assertIn("## verify", verify_only)
        self.assertNotIn("## assess", verify_only)
        self.assertNotIn("## discover", verify_only)
        self.assertNotIn("## implement", verify_only)


class TransportAndLifecycleHardeningTests(unittest.TestCase):
    def test_local_stamp_zero_and_bool_render_empty(self):
        self.assertEqual(agents.local_stamp(0), "")
        self.assertEqual(agents.local_stamp(-1000), "")
        self.assertEqual(agents.local_stamp(False), "")
        self.assertEqual(agents.local_stamp(True), "")

    def test_final_json_strips_fence_with_trailing_spaces(self):
        raw = "```json   \n{\"ok\": true}\n```  "
        self.assertEqual(json.loads(agents.final_json(raw)), {"ok": True})

    def test_hermes_result_tolerates_non_json_chatter_large_events_and_keeps_session(self):
        big_text = "a" * (1500 * 1024)
        stream = io.BytesIO((
            "Warning: noisy plugin stdout line\n"
            "\n"
            + json.dumps({"type": "system", "session_id": "sess-42"}) + "\n"
            + json.dumps({"type": "text", "text": big_text}) + "\n"
            + json.dumps({"type": "result", "exit_code": 0, "text": "{}"}) + "\n"
        ).encode())
        with contextlib.redirect_stderr(io.StringIO()):
            result = agents.hermes_result(stream)
        self.assertEqual(result["session_id"], "sess-42")
        self.assertEqual(result["text"], "{}")
        # Mid-stream missing terminal result still preserves earlier session_id on AgentFailure.
        broken = io.BytesIO((json.dumps({"type": "system", "session_id": "sess-99"}) + "\n").encode())
        with self.assertRaises(agents.AgentFailure) as ctx:
            agents.hermes_result(broken)
        self.assertEqual(ctx.exception.terminal["session_id"], "sess-99")

    def test_lifecycle_active_handles_permission_error_and_invalid_pids(self):
        scratch = base.SCRATCH
        scratch.mkdir(parents=True, exist_ok=True)
        with unittest.mock.patch.object(os, "kill", side_effect=PermissionError("other user")):
            tmp = Path(base.tempfile.mkdtemp(dir=scratch))
            try:
                (tmp / ".runtime").mkdir()
                (tmp / "config.json").write_text("{}")
                cfg = state_mod.Config(tmp / "config.json")
                (cfg.runtime / "active.json").write_text(json.dumps({"pid": 12345, "token": "t"}))
                self.assertIsNone(lifecycle.active(cfg))
                for bad_pid in (0, -1, True, "123", None):
                    (cfg.runtime / "active.json").write_text(json.dumps({"pid": bad_pid, "token": "t"}))
                    self.assertIsNone(lifecycle.active(cfg))
            finally:
                for child in sorted(tmp.rglob("*"), reverse=True):
                    child.unlink() if child.is_file() or child.is_symlink() else child.rmdir()
                tmp.rmdir()


if __name__ == "__main__":
    unittest.main()
