import contextlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import agents
import install as distribution
import runner
import lifecycle


class PortableTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(tempfile.gettempdir()) / f"steadyloop-tests-{os.getuid()}"
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.base = Path(self.temp.name)
        self.project = self.base / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src/value.txt").write_text("broken")
        self.home = distribution.install(SOURCE, self.project)
        binary = self.base / "bin"
        binary.mkdir()
        fixture = (SOURCE / "tests/fixture_cli.py").read_text()
        for driver in agents.DRIVERS:
            path = binary / driver
            path.write_text(f"#!{sys.executable}\n" + "\n".join(fixture.splitlines()[1:]) + "\n")
            path.chmod(0o700)
        self.env = patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "GIT_CEILING_DIRECTORIES": str(self.base), "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(self.home / "run.py"), *args],
                              cwd=self.project, capture_output=True, text=True, timeout=20)

    def setup_project(self, driver):
        check = [sys.executable, "-c", "from pathlib import Path; assert Path('src/value.txt').read_text() == 'fixed'"]
        result = self.cli("setup", "--agent", driver, "--scope", "src", "--check-json", json.dumps(check),
                          "--goal", "Repair the value invariant. Value must equal fixed.", "--no-commit")
        self.assertEqual(result.returncode, 0, result.stderr)

    def queue(self):
        result = self.cli("add", "problem", "--title", "Value is broken", "--area", "src/value.txt",
                          "--evidence", "Value is broken", "--acceptance", "Value must equal fixed")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_version_does_not_require_valid_configuration_or_create_state(self):
        (self.home / "config.json").write_text("not configured yet")
        before = sorted(path.name for path in (self.home / ".runtime").iterdir())
        result = self.cli("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        version = (SOURCE / "VERSION").read_text().strip()
        self.assertEqual(result.stdout.strip(), f"SteadyLoop {version}")
        details = self.cli("version", "--json")
        self.assertEqual(details.returncode, 0, details.stderr)
        record = json.loads(details.stdout)
        self.assertEqual(record["version"], version)
        self.assertEqual(record["installed_version"], version)
        self.assertEqual(record["installation_state"], "ready")
        self.assertEqual(record["modified_files"], [])
        self.assertEqual(record["path"], str(self.home))
        self.assertEqual(before, sorted(path.name for path in (self.home / ".runtime").iterdir()))

    def test_search_is_read_only_and_does_not_migrate_or_rewrite_state(self):
        self.setup_project('hermes')
        self.queue()
        with contextlib.closing(sqlite3.connect(self.home/'.runtime/state.sqlite3')) as handle:
            with handle:
                handle.execute('PRAGMA user_version=2')
        result = self.cli('search','value')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]['label'],'P-00001')
        shown = self.cli('show','P-00001')
        self.assertEqual(shown.returncode,0,shown.stderr)
        self.assertEqual(json.loads(shown.stdout)['label'],'P-00001')
        with contextlib.closing(sqlite3.connect(self.home/'.runtime/state.sqlite3')) as handle:
            self.assertEqual(handle.execute('PRAGMA user_version').fetchone()[0],2)

    def test_workspace_status_can_be_read_while_controller_owns_the_workspace(self):
        self.setup_project('hermes')
        with runner.controller_lock(runner.Config(self.home/'config.json')):
            result = self.cli('workspace','status')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['mode'],'shared')

    def test_version_reports_local_edits_without_relabeling_the_release(self):
        with (self.home / "runner.py").open("a") as handle:
            handle.write("\n# Local customization\n")
        result = self.cli("version", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["modified_files"], ["runner.py"])
        self.assertEqual(record["version"], record["installed_version"])

    def test_hermes_native_complete_cycle_in_installed_project(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_CHECK_LOCKS": "1"}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "done")
        self.assertIn("[x]", (self.home / "problems.md").read_text())

    def test_native_failure_envelope_does_not_complete_item(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_NATIVE_FAIL": "1"}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "blocked")

    def test_native_worker_does_not_inherit_launching_hermes_job(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_CHECK_CONTEXT": "1", "HERMES_KANBAN_TASK": "parent-task",
             "HERMES_KANBAN_GOAL_MODE": "1", "HERMES_QUIET_TURN_REPORT_FILE": "parent-report",
             "HERMES_TURN_AUTHOR": "parent-author", "HERMES_HOME": str(self.base / "hermes-profile"),
             "FAKE_EXPECTED_HOME": str(self.base / "hermes-profile")}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "done")

    def test_doctor_checks_hermes_interface(self):
        self.setup_project("hermes")
        result = self.cli("doctor")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("hermes:", result.stdout)
        version = (SOURCE / "VERSION").read_text().strip()
        self.assertIn(f"SteadyLoop {version}", result.stdout)
        self.assertEqual(json.loads(self.cli("status").stdout)["version"], version)

    def test_hermes_prose_final_preserves_evidence_but_cannot_pass_gate(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_PROSE_FINAL": "1"}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        status = json.loads(self.cli("status").stdout)
        self.assertEqual(status["items"][0]["status"], "blocked")
        self.assertEqual((self.home / ".runtime/last-invalid-response.txt").read_text(), "Anti-slop review: PASS")
        self.assertIn("not JSON", next((self.home / ".runtime/logs").glob("*.log")).read_text())

    def test_native_format_and_schema_recovery_resume_without_reimplementing(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "native-trace.jsonl"
        with patch.dict(os.environ, {"FAKE_PROSE_ONCE": "1", "FAKE_TRACE": str(trace)}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual([(x["phase"], x["repair"]) for x in calls],
                         [("assess", False), ("assess", True), ("implement", False), ("implement", True), ("verify", False), ("verify", True)])
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "done")

    def test_schema_recovery_handles_missing_fields(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_SCHEMA_ERROR": "1"}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_adjacent_uncertainty_passes_without_repair_and_queues_a_candidate(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "trace.jsonl"
        with patch.dict(os.environ, {"FAKE_ADJACENT_GAP": "1", "FAKE_TRACE": str(trace)}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual([(x["phase"], x["repair"]) for x in calls],
                         [("assess", False), ("implement", False), ("verify", False)])
        status = json.loads(self.cli("status").stdout)
        self.assertEqual([item["status"] for item in status["items"]], ["done", "candidate"])
        rejected = list((self.home / ".runtime/rejections").glob("*.json"))
        self.assertEqual(len(rejected), 0)

    def test_clarification_cannot_discard_an_inconvenient_finding(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_ADJACENT_GAP": "1", "FAKE_DROP_FINDING_ON_REPAIR": "1"}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 2, result.stderr)
        status = json.loads(self.cli("status").stdout)
        self.assertEqual([item["status"] for item in status["items"]], ["blocked", "candidate"])
        self.assertIn("clarification", status["halted"])

    def test_assessor_can_link_the_existing_queue_item_without_duplicate_findings(self):
        self.setup_project('hermes')
        self.queue()
        trace = self.base/'trace.jsonl'
        with patch.dict(os.environ, {'FAKE_CURRENT_KEY_ONLY':'1', 'FAKE_TRACE':str(trace)}):
            result = self.cli('run', '--max-items', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(self.cli('status').stdout)
        self.assertEqual([item['status'] for item in status['items']], ['done'])
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual([(x['phase'],x['repair']) for x in calls],
                         [('assess',False), ('implement',False), ('verify',False)])

    def check_assessment_clarification(self, defect):
        self.setup_project('hermes')
        self.queue()
        with patch.dict(os.environ, {defect:'1'}):
            result = self.cli('run', '--max-items', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        original = json.loads((self.home/'.runtime/clarification.json').read_text())
        self.assertEqual(original['evidence'], ['Fixture value checked'])
        self.assertEqual(original['coverage'][0]['result'], 'fail')
        with contextlib.closing(sqlite3.connect(self.home/'.runtime/state.sqlite3')) as db:
            accepted = json.loads(db.execute('SELECT assessment FROM items WHERE id=1').fetchone()[0])
        self.assertEqual(accepted['evidence'], original['evidence'])
        self.assertEqual(accepted['assessment'], original['assessment'])
        self.assertEqual(accepted['coverage'][0]['detail'], original['coverage'][0]['detail'])
        self.assertEqual(accepted['coverage'][0]['result'], 'fail')

    def test_small_clarification_repairs_a_link_without_rewriting_the_probe(self):
        self.check_assessment_clarification('FAKE_BAD_CURRENT_LINK')

    def test_small_clarification_acknowledges_a_blocker_without_rewriting_findings(self):
        self.check_assessment_clarification('FAKE_SCOPE_CONFLICT')

    def test_unicode_report_survives_snapshot_and_native_clarification(self):
        self.setup_project('hermes')
        self.queue()
        with patch.dict(os.environ, {'FAKE_UNICODE_REPORT':'1', 'FAKE_BAD_CURRENT_LINK':'1'}):
            result = self.cli('run', '--max-items', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(self.cli('status').stdout)
        self.assertEqual(status['items'][0]['status'], 'done')
        original = json.loads((self.home/'.runtime/clarification.json').read_text())
        self.assertEqual(original['evidence'], ['ö'*1600]*24)

    def test_unresolved_assessment_decision_is_deferred_without_implementation(self):
        self.setup_project('hermes')
        self.queue()
        trace = self.base/'trace.jsonl'
        with patch.dict(os.environ, {'FAKE_MAINTENANCE_AS_DEFECT':'1','FAKE_TRACE':str(trace)}):
            result = self.cli('run')
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(self.cli('status').stdout)
        self.assertEqual([item['status'] for item in status['items']], ['deferred'])
        self.assertFalse(status['halted'])
        self.assertEqual((self.project/'src/value.txt').read_text(), 'broken')
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual([x['repair'] for x in calls if x['phase']=='assess'], [False, True, True])
        self.assertNotIn('implement', [x['phase'] for x in calls])
        with contextlib.closing(sqlite3.connect(self.home/'.runtime/state.sqlite3')) as db:
            accepted = json.loads(db.execute('SELECT assessment FROM items WHERE id=1').fetchone()[0])
        self.assertEqual(accepted['assessment']['category'], 'maintenance')
        self.assertEqual(accepted['coverage'][0]['result'], 'fail')
        self.assertIn('clarification failed', accepted['summary'])

    def test_identity_conflict_preserves_report_and_precise_error_without_retry(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "trace.jsonl"
        with patch.dict(os.environ, {"FAKE_WRONG_IDENTITY": "1", "FAKE_TRACE": str(trace)}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(trace.read_text().splitlines()), 1)
        status = json.loads(self.cli("status").stdout)
        self.assertIn("run_id does not match", status["halted"])
        self.assertIn("report_conflict", status["halted"])
        rejected = list((self.home / ".runtime/rejections").glob("*.json"))
        self.assertEqual(len(rejected), 1)
        evidence = json.loads(rejected[0].read_text())
        self.assertEqual(evidence["category"], "report_conflict")
        self.assertIn("another-worker", evidence["response"])
        self.assertEqual((self.home / ".runtime/last-invalid-response.txt").read_text(), evidence["response"])

    def test_report_repair_cannot_change_source(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_PROSE_ONCE": "1", "FAKE_REPAIR_MUTATES": "1"}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("read-only phase changed source", result.stderr)
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "blocked")

    def test_report_repair_tool_calls_are_rejected(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_PROSE_ONCE": "1", "FAKE_REPAIR_TOOL": "1"}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "blocked")

    def test_failed_native_envelope_is_not_retried_as_formatting(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "native-trace.jsonl"
        with patch.dict(os.environ, {"FAKE_NATIVE_FAIL": "1", "FAKE_TRACE": str(trace)}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(trace.read_text().splitlines()), 1)
        status = json.loads(self.cli("status").stdout)
        self.assertIn("agent_failure: Hermes failed", status["halted"])
        self.assertEqual(status["last_error"]["category"], "agent_failure")
        self.assertTrue(Path(status["last_error"]["artifact"]).is_file())

    def test_phase_agent_selection_preserves_project_setup_and_is_used(self):
        self.setup_project("hermes")
        self.queue()
        before = {name: (self.home / name).read_bytes() for name in ("goal.md", "problems.md", ".runtime/state.sqlite3")}
        settings = {"implement": {"profile": "worker", "model": "fixture-worker"},
                    "verify": {"profile": "reviewer", "provider": "fixture-provider", "model": "fixture-reviewer"}}
        for phase, selection in settings.items():
            arguments = ["agent", "--phase", phase, "--profile", selection["profile"], "--model", selection["model"]]
            if selection.get("provider"):
                arguments += ["--provider", selection["provider"]]
            result = self.cli(*arguments)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, {name: (self.home / name).read_bytes() for name in before})
        with patch.dict(os.environ, {"FAKE_EXPECT_PHASE_AGENTS": json.dumps(settings)}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(self.cli("status").stdout)
        self.assertEqual(status["agents"]["verify"]["model"], "fixture-reviewer")
        self.assertEqual(status["agents"]["verify"]["provider"], "fixture-provider")

    def test_legacy_text_stamps_are_converted_on_open_and_never_exposed(self):
        self.setup_project("hermes")
        self.queue()
        database = self.home / ".runtime/state.sqlite3"
        with contextlib.closing(sqlite3.connect(database)) as handle:
            with handle:
                handle.execute("UPDATE items SET created='1793572015000', updated='1793572015000' WHERE id=1")
                handle.execute("INSERT INTO completions VALUES ('legacy-token', 1, '1793572015000', "
                               "'legacy summary', 'abc', 'check-1')")
                handle.execute("INSERT INTO runs(token,pid,started,finished) VALUES "
                               "('legacy-run', 1, '1793572015000', '1793572615000')")
        status = self.cli("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIsNone(re.search(r"\d{4}-\d{2}-\d{2}", status.stdout))
        with contextlib.closing(sqlite3.connect(database)) as handle:
            for table, column in (("items", "created"), ("items", "updated"),
                                  ("completions", "stamp"), ("runs", "started"), ("runs", "finished")):
                kinds = {row[0] for row in handle.execute(f"SELECT typeof({column}) FROM {table}")}
                self.assertEqual(kinds, {"integer"}, f"{table}.{column} kept a text stamp")

    def test_text_typed_time_columns_are_rebuilt_as_integers(self):
        self.setup_project("hermes")
        database = self.home / ".runtime/state.sqlite3"
        with contextlib.closing(sqlite3.connect(database)) as handle:
            with handle:
                handle.executescript("""
                DROP TABLE IF EXISTS items; DROP TABLE IF EXISTS completions; DROP TABLE IF EXISTS runs;
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, issue_key TEXT NOT NULL,
                    title TEXT NOT NULL, priority TEXT NOT NULL, risk TEXT NOT NULL,
                    area TEXT NOT NULL, evidence TEXT NOT NULL, acceptance TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    stalls INTEGER NOT NULL DEFAULT 0, signature TEXT NOT NULL DEFAULT '',
                    last_failure TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                    revision TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, updated TEXT NOT NULL,
                    UNIQUE(kind, issue_key));
                CREATE TABLE completions (
                    token TEXT PRIMARY KEY, item_id INTEGER NOT NULL, stamp TEXT NOT NULL,
                    summary TEXT NOT NULL, revision TEXT NOT NULL, checks TEXT NOT NULL);
                CREATE TABLE runs (
                    token TEXT PRIMARY KEY, pid INTEGER NOT NULL, started TEXT NOT NULL,
                    finished TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT 'running',
                    detail TEXT NOT NULL DEFAULT '');
            """)
                handle.execute("INSERT INTO items VALUES (1,'problem','legacy-key','Legacy row','p1','low',"
                               "'src/value.txt','observed','criteria','ready',0,0,'','','','',"
                               "'1793572015000','1793572015000')")
                handle.execute("INSERT INTO completions VALUES ('legacy-token',1,'1793572615000','summary','abc','check-1')")
                handle.execute("INSERT INTO runs VALUES ('legacy-run',1,'1793572015000','1793572615000','stopped','')")
        status = self.cli("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIsNone(re.search(r"\d{4}-\d{2}-\d{2}", status.stdout))
        with contextlib.closing(sqlite3.connect(database)) as handle:
            for table, column in (("items", "created"), ("items", "updated"), ("completions", "stamp"),
                                  ("runs", "started"), ("runs", "finished")):
                kinds = {row[0] for row in handle.execute(f"SELECT typeof({column}) FROM {table}")}
                self.assertEqual(kinds, {"integer"}, f"{table}.{column} still stores text")
            self.assertEqual(handle.execute("SELECT created FROM items WHERE id=1").fetchone()[0],
                             1793572015000)
            self.assertEqual(handle.execute("SELECT status FROM items WHERE id=1").fetchone()[0], "ready")
            self.assertEqual(handle.execute("SELECT stamp FROM completions").fetchone()[0], 1793572615000)

    def test_profile_is_forwarded_to_native_workers(self):
        self.setup_project("hermes")
        data = json.loads((self.home / "config.json").read_text())
        data["agent"]["profile"] = "worker"
        (self.home / "config.json").write_text(json.dumps(data))
        self.queue()
        with patch.dict(os.environ, {"FAKE_EXPECT_PROFILE": "worker"}):
            result = self.cli("run", "--max-items", "1")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_report_repairs_are_bounded_and_keep_the_original_work(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "native-trace.jsonl"
        with patch.dict(os.environ, {"FAKE_PROSE_FINAL": "1", "FAKE_PROSE_PHASE": "implement", "FAKE_TRACE": str(trace)}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual([x["repair"] for x in calls if x["phase"] == "implement"], [False, True, True])
        self.assertEqual((self.project / "src/value.txt").read_text(), "fixed")
        self.assertIn("after 2 repair attempt(s)", result.stderr)

    def test_rejected_report_artifacts_have_bounded_retention(self):
        self.setup_project("hermes")
        self.queue()
        path = self.home / "config.json"
        config = json.loads(path.read_text())
        config["retained_logs"] = 2
        path.write_text(json.dumps(config))
        with patch.dict(os.environ, {"FAKE_PROSE_FINAL": "1"}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        artifacts = list((self.home / ".runtime/rejections").glob("*.json"))
        self.assertEqual(len(artifacts), 2)
        latest = json.loads((self.home / ".runtime/last-rejection.json").read_text())
        self.assertTrue(Path(latest["artifact"]).exists())

    def test_missing_session_id_cannot_resume_an_unrelated_worker(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "native-trace.jsonl"
        with patch.dict(os.environ, {"FAKE_PROSE_ONCE": "1", "FAKE_MISSING_SESSION": "1", "FAKE_TRACE": str(trace)}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("no resumable worker session", result.stderr)
        self.assertEqual(len(trace.read_text().splitlines()), 1)

    def test_contradictory_native_review_is_not_repaired_into_a_pass(self):
        self.setup_project("hermes")
        self.queue()
        trace = self.base / "native-trace.jsonl"
        with patch.dict(os.environ, {"FAKE_FALSE_PASS": "1", "FAKE_TRACE": str(trace)}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual(sum(x["repair"] for x in calls), 2)
        self.assertIn("unknown current", result.stderr)
        self.assertEqual(json.loads(self.cli("status").stdout)["items"][0]["status"], "blocked")

    def test_invalid_setup_preserves_existing_configuration(self):
        before = (self.home / "config.json").read_bytes()
        result = self.cli("setup", "--agent", "hermes", "--scope", "..", "--check-json", '["true"]', "--goal", "A goal")
        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.home / "config.json").read_bytes(), before)

    def test_scope_cannot_include_controller_descendants(self):
        result = self.cli("setup", "--agent", "hermes", "--scope", "loop/runner.py",
                          "--check-json", '["true"]', "--goal", "Invalid source scope")
        self.assertEqual(result.returncode, 2)
        self.assertIn("controller directory", result.stderr)

    def test_incomplete_integrity_manifest_is_rejected(self):
        master = self.base / "template"
        master.mkdir()
        (master / distribution.SEAL).write_text('{"format":1,"files":{}}')
        with self.assertRaisesRegex(ValueError, "integrity record"):
            distribution.verify_template(master)

    def test_upgrade_preserves_goal_queue_configuration_and_writable_files(self):
        self.setup_project("hermes")
        self.queue()
        before = {name: (self.home / name).read_bytes() for name in distribution.EDITABLE}
        distribution.install(SOURCE, self.project, upgrade=True)
        self.assertEqual(before, {name: (self.home / name).read_bytes() for name in distribution.EDITABLE})
        self.assertTrue(os.stat(self.home / "runner.py").st_mode & 0o200)
        self.assertEqual(len(json.loads(self.cli("status").stdout)["items"]), 1)

    def test_legacy_upgrade_adds_release_without_touching_project_state(self):
        self.setup_project("hermes")
        self.queue()
        marker = self.home / distribution.MARKER
        previous = json.loads(marker.read_text())
        previous.pop("version", None)
        previous["files"].pop("VERSION", None)
        marker.write_text(json.dumps(previous))
        (self.home / "VERSION").unlink(missing_ok=True)
        names = (*distribution.EDITABLE, ".runtime/state.sqlite3")
        before = {name: (self.home / name).read_bytes() for name in names}
        distribution.install(SOURCE, self.project, upgrade=True)
        self.assertEqual(before, {name: (self.home / name).read_bytes() for name in names})
        record = json.loads(marker.read_text())
        self.assertEqual(record["version"], (SOURCE / "VERSION").read_text().strip())
        self.assertEqual(record["state"], "ready")
        self.assertIn("VERSION", record["files"])

    def test_legacy_upgrade_does_not_overwrite_an_unmanaged_version_file(self):
        marker = self.home / distribution.MARKER
        previous = json.loads(marker.read_text())
        previous.pop("version", None)
        previous["files"].pop("VERSION", None)
        marker.write_text(json.dumps(previous))
        (self.home / "VERSION").write_text("user-owned file")
        with self.assertRaisesRegex(ValueError, "local controller edit"):
            distribution.install(SOURCE, self.project, upgrade=True)
        self.assertEqual((self.home / "VERSION").read_text(), "user-owned file")

    def test_upgrade_refuses_local_controller_edits(self):
        with (self.home / "runner.py").open("a") as handle:
            handle.write("\n# A local customization\n")
        with self.assertRaisesRegex(ValueError, "local controller edit"):
            distribution.install(SOURCE, self.project, upgrade=True)

    def test_upgrade_recovers_after_a_partial_write(self):
        new_source = self.base / "updated-template"
        new_source.mkdir()
        for name in (*distribution.CODE, *distribution.EDITABLE):
            shutil.copyfile(SOURCE / name, new_source / name)
        for name in ("runner.py", "protocol.py"):
            with (new_source / name).open("a") as handle:
                handle.write("\n# Updated fixture version\n")
        (new_source / "VERSION").write_text("9.8.7\n")
        original = distribution.write_file
        def fail_protocol(path, data):
            if path.name == "protocol.py":
                raise OSError("simulated disk failure")
            original(path, data)
        with patch.object(distribution, "write_file", side_effect=fail_protocol):
            with self.assertRaises(OSError):
                distribution.install(new_source, self.project, upgrade=True)
        interrupted = self.cli("version", "--json")
        self.assertEqual(interrupted.returncode, 0, interrupted.stderr)
        record = json.loads(interrupted.stdout)
        self.assertEqual(record["installation_state"], "installing")
        self.assertEqual(record["installed_version"], "9.8.7")
        self.assertEqual(record["version"], (SOURCE / "VERSION").read_text().strip())
        self.assertIn("protocol.py", record["modified_files"])
        distribution.install(new_source, self.project, upgrade=True)
        for name in ("runner.py", "protocol.py"):
            self.assertEqual((new_source / name).read_bytes(), (self.home / name).read_bytes())
        completed = json.loads(self.cli("version", "--json").stdout)
        self.assertEqual(completed["version"], "9.8.7")
        self.assertEqual(completed["installation_state"], "ready")
        self.assertEqual(completed["modified_files"], [])

    def test_different_copies_cannot_control_one_workspace_concurrently(self):
        other_home = distribution.install(SOURCE, self.project, directory="another-loop")
        first = runner.Config(self.home / "config.json")
        second = runner.Config(other_home / "config.json")
        with runner.controller_lock(first):
            with self.assertRaisesRegex(runner.Blocked, "another controller"):
                with runner.controller_lock(second):
                    pass

    def test_install_does_not_overwrite_unmanaged_directory(self):
        other = self.base / "other"
        (other / "loop").mkdir(parents=True)
        (other / "loop/user.txt").write_text("preserve")
        with self.assertRaises(ValueError):
            distribution.install(SOURCE, other, upgrade=True)
        self.assertEqual((other / "loop/user.txt").read_text(), "preserve")

    def test_project_copy_is_not_a_template_for_another_project(self):
        with self.assertRaisesRegex(ValueError, "shared master"):
            distribution.install(self.home, self.base / "other-project")

    def test_stale_pid_receipt_does_not_report_a_running_controller(self):
        config = runner.Config(self.home / "config.json")
        (config.runtime / "active.json").write_text(json.dumps({"pid": os.getpid(), "token": "stale"}))
        self.assertIsNone(lifecycle.active(config))

    def test_sealed_master_rejects_run_and_creates_writable_copies(self):
        master = self.base / "template"
        master.mkdir()
        files = [*distribution.CODE, *distribution.EDITABLE]
        for name in files:
            shutil.copyfile(SOURCE / name, master / name)
        distribution.seal(master, files)
        self.assertFalse(os.stat(master / "runner.py").st_mode & 0o222)
        version = subprocess.run([sys.executable, str(master / "run.py"), "version", "--json"],
                                 capture_output=True, text=True)
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertEqual(json.loads(version.stdout)["version"], (SOURCE / "VERSION").read_text().strip())
        self.assertFalse((master / ".runtime").exists())
        result = subprocess.run([sys.executable, str(master / "run.py"), "run"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("read-only master", result.stderr)
        self.assertFalse((master / ".runtime").exists())
        copied = distribution.install(master, self.base / "fresh")
        self.assertTrue(os.stat(copied / "runner.py").st_mode & 0o200)
        self.assertFalse((copied / distribution.SEAL).exists())

    def test_integrity_mismatch_prevents_copy(self):
        master = self.base / "template"
        master.mkdir()
        files = [*distribution.CODE, *distribution.EDITABLE]
        for name in files:
            shutil.copyfile(SOURCE / name, master / name)
        distribution.seal(master, files)
        changed = master / "runner.py"
        changed.chmod(0o600)
        changed.write_text("tampered")
        with self.assertRaisesRegex(ValueError, "integrity"):
            distribution.install(master, self.base / "fresh")

    def test_detached_start_reports_active_controller_then_stops(self):
        self.setup_project("hermes")
        started = self.cli("start", "--watch")
        self.assertEqual(started.returncode, 0, started.stderr)
        status = json.loads(self.cli("status").stdout)
        self.assertIsNotNone(status["controller"])
        pid = status["controller"]["pid"]
        try:
            self.assertIn(f"SteadyLoop {(SOURCE / 'VERSION').read_text().strip()}", started.stdout)
            stopped = self.cli("stop", "--now")
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            deadline = time.monotonic() + 8
            while (self.home / ".runtime/active.json").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse((self.home / ".runtime/active.json").exists())
        finally:
            if (self.home / ".runtime/active.json").exists():
                os.kill(pid, 15)

    def test_pause_request_validation_and_run_scoped_cleanup(self):
        runtime = self.home / ".runtime"
        path = runtime / "PAUSE"
        path.write_text("{not json")
        with self.assertRaisesRegex(ValueError, "invalid pause request"):
            lifecycle.read_pause(runtime)
        path.write_text(json.dumps({"run_id": "run-a", "requested_ms": 1, "owner": "operator"}))
        self.assertFalse(lifecycle.clear_pause(runtime, "run-b"))
        self.assertTrue(path.exists())
        self.assertTrue(lifecycle.clear_pause(runtime, "run-a"))
        self.assertFalse(path.exists())

    def test_stop_requests_are_run_scoped(self):
        config = runner.Config(self.home / "config.json")
        store = runner.Store(config)
        controller = runner.Controller(config, store)
        controller._run_token = "run-a"
        stop = config.runtime / "STOP"
        try:
            stop.write_text(json.dumps({"immediate": True, "run_id": "run-b"}), encoding="utf-8")
            self.assertFalse(controller.stop_requested())
            self.assertFalse(controller.stop_requested(immediate=True))
            self.assertFalse(lifecycle.clear_stop(config.runtime, "run-a"))
            self.assertTrue(stop.exists())
            stop.write_text(json.dumps({"immediate": True, "run_id": "run-a"}), encoding="utf-8")
            self.assertTrue(controller.stop_requested())
            self.assertTrue(controller.stop_requested(immediate=True))
            self.assertTrue(lifecycle.clear_stop(config.runtime, "run-a"))
            self.assertFalse(stop.exists())
            stop.write_text(json.dumps({"immediate": False}), encoding="utf-8")
            self.assertTrue(controller.stop_requested())
            self.assertTrue(lifecycle.clear_stop(config.runtime, "run-a"))
        finally:
            store.close()

    def test_stop_precedes_pause_with_inflight_checkpoint(self):
        self.setup_project("hermes")
        config = runner.Config(self.home / "config.json")
        store = runner.Store(config)
        controller = runner.Controller(config, store)
        receipt = {"token": "run-stop"}
        try:
            with store.db:
                store.put("current", {"inflight": {"phase": "checks"}})
            (config.runtime / "PAUSE").write_text(json.dumps({
                "run_id": "run-stop", "requested_ms": 1, "owner": "operator",
            }), encoding="utf-8")
            (config.runtime / "STOP").write_text(json.dumps({"immediate": False}), encoding="utf-8")
            self.assertEqual(controller._wait_for_pause(receipt), 0.0)
            self.assertNotIn("pause_state", receipt)
        finally:
            store.close()

    def wait_for_pause_state(self, expected, timeout=15):
        deadline = time.monotonic() + timeout
        latest = None
        while time.monotonic() < deadline:
            result = self.cli("status")
            self.assertEqual(result.returncode, 0, result.stderr)
            latest = json.loads(result.stdout)
            controller = latest.get("controller")
            if controller and controller.get("pause_state") == expected:
                return latest
            time.sleep(0.1)
        self.fail(f"controller did not reach pause state {expected}: {latest}")

    def test_detached_pause_resume_preserves_run_and_lock(self):
        self.setup_project("hermes")
        started = self.cli("start", "--watch")
        self.assertEqual(started.returncode, 0, started.stderr)
        original = json.loads(self.cli("status").stdout)["controller"]
        pid = original["pid"]
        try:
            wrong_run = self.cli("pause", "--owner", "deepseek-guard", "--expect-run-id", "replacement-run")
            self.assertNotEqual(wrong_run.returncode, 0)
            self.assertFalse((self.home / ".runtime/PAUSE").exists())
            paused = self.cli("pause", "--owner", "deepseek-guard", "--expect-run-id", original["token"])
            self.assertEqual(paused.returncode, 0, paused.stderr)
            current = self.wait_for_pause_state("paused")["controller"]
            self.assertEqual(current["pid"], pid)
            self.assertEqual(current["token"], original["token"])
            self.assertEqual(current["pause_owner"], "deepseek-guard")
            self.assertTrue((self.home / ".runtime/PAUSE").is_file())
            second = self.cli("start", "--watch")
            self.assertNotEqual(second.returncode, 0)
            wrong_run_resume = self.cli("resume", "--owner", "deepseek-guard", "--expect-run-id", "replacement-run")
            self.assertNotEqual(wrong_run_resume.returncode, 0)
            self.assertTrue((self.home / ".runtime/PAUSE").is_file())
            wrong_owner = self.cli("resume", "--owner", "operator")
            self.assertNotEqual(wrong_owner.returncode, 0)
            self.assertTrue((self.home / ".runtime/PAUSE").is_file())
            resumed = self.cli("resume", "--owner", "deepseek-guard", "--expect-run-id", original["token"])
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            running = self.wait_for_pause_state("running")["controller"]
            self.assertEqual(running["pid"], pid)
            self.assertEqual(running["token"], original["token"])
            self.assertFalse((self.home / ".runtime/PAUSE").exists())
        finally:
            self.cli("stop", "--now")
            deadline = time.monotonic() + 8
            while (self.home / ".runtime/active.json").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            if (self.home / ".runtime/active.json").exists():
                os.kill(pid, 15)

    def test_stop_overrides_pause_and_cleans_request(self):
        self.setup_project("hermes")
        started = self.cli("start", "--watch")
        self.assertEqual(started.returncode, 0, started.stderr)
        original = json.loads(self.cli("status").stdout)["controller"]
        pid = original["pid"]
        try:
            self.assertEqual(self.cli("pause").returncode, 0)
            self.wait_for_pause_state("paused")
            wrong_stop = self.cli("stop", "--expect-run-id", "replacement-run")
            self.assertNotEqual(wrong_stop.returncode, 0)
            self.assertTrue((self.home / ".runtime/active.json").exists())
            self.assertFalse((self.home / ".runtime/STOP").exists())
            stopped = self.cli("stop", "--expect-run-id", original["token"])
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            deadline = time.monotonic() + 8
            while (self.home / ".runtime/active.json").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse((self.home / ".runtime/active.json").exists())
            self.assertFalse((self.home / ".runtime/PAUSE").exists())
            status = json.loads(self.cli("status").stdout)
            self.assertEqual(status["last_run"]["outcome"], "stopped")
            self.assertEqual(status["last_run"]["token"], original["token"])
            expired_stop = self.cli("stop", "--expect-run-id", original["token"])
            self.assertNotEqual(expired_stop.returncode, 0)
        finally:
            self.cli("stop", "--now")
            if (self.home / ".runtime/active.json").exists():
                os.kill(pid, 15)

    def test_start_does_not_report_success_if_controller_pauses_during_handoff(self):
        self.setup_project("hermes")
        def paused_start(config, *args):
            store = runner.Store(config)
            try:
                with store.db:
                    store.put("halted", "provider unavailable")
            finally:
                store.db.close()
            return {"pid": 123}
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(lifecycle, "start", side_effect=paused_start), \
                patch.object(runner, "__file__", str(self.home / "runner.py")), \
                patch.object(sys, "argv", [str(self.home / "run.py"), "start"]), \
                patch.object(sys, "stdout", output), patch.object(sys, "stderr", errors):
            self.assertEqual(runner.main(), 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("provider unavailable", errors.getvalue())

    def test_invalid_release_is_rejected_before_background_launch(self):
        self.setup_project("hermes")
        (self.home / "VERSION").write_text("invalid release")
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(lifecycle, "start") as launch, \
                patch.object(runner, "__file__", str(self.home / "runner.py")), \
                patch.object(sys, "argv", [str(self.home / "run.py"), "start"]), \
                patch.object(sys, "stdout", output), patch.object(sys, "stderr", errors):
            self.assertEqual(runner.main(), 2)
        launch.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertIn("invalid VERSION", errors.getvalue())

    def test_exit_waiter_observes_stop_without_stopping_the_controller(self):
        self.setup_project("hermes")
        started = self.cli("start", "--watch")
        self.assertEqual(started.returncode, 0, started.stderr)
        exit_command = next(line for line in started.stdout.splitlines() if line.startswith('Exit watcher'))
        self.assertNotIn('--attention', exit_command)
        self.assertNotIn('Approval watcher', started.stdout)
        receipt = json.loads(self.cli("status").stdout)["controller"]
        waiter = subprocess.Popen([sys.executable, "-B", str(self.home / "run.py"), "wait", "--run-id", receipt["token"]],
                                  cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.1)
            self.assertIsNone(waiter.poll())
            self.assertEqual(self.cli("stop").returncode, 0)
            output, error = waiter.communicate(timeout=10)
            self.assertEqual(waiter.returncode, 0, error)
            result = json.loads(output)
            self.assertEqual(result["token"], receipt["token"])
            self.assertEqual(result["outcome"], "stopped")
            self.assertTrue(result["finished"])
        finally:
            self.cli("stop", "--now")
            if waiter.poll() is None:
                waiter.terminate()
                waiter.communicate(timeout=5)

    def test_exit_waiter_reports_blocker_and_is_bound_to_the_old_run(self):
        self.setup_project("hermes")
        self.queue()
        with patch.dict(os.environ, {"FAKE_NATIVE_FAIL": "1"}):
            result = self.cli("run")
        self.assertEqual(result.returncode, 2)
        prior = json.loads(self.cli("status").stdout)["last_run"]
        self.assertEqual(prior["outcome"], "blocked")
        result = self.cli("wait", "--run-id", prior["token"])
        self.assertEqual(result.returncode, 2)
        self.assertIn("agent_failure: Hermes failed", json.loads(result.stdout)["detail"])
        self.assertEqual(self.cli("retry", "--reason", "Fixture failure removed").returncode, 0)
        self.assertEqual(self.cli("run", "--max-items", "1").returncode, 0)
        result = self.cli("wait", "--run-id", prior["token"])
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["token"], prior["token"])

    def test_waiter_reports_disappearance_without_claiming_completion(self):
        config = runner.Config(self.home / "config.json")
        store = runner.Store(config)
        try:
            store.begin_run({"pid": os.getpid(), "token": "missing-controller", "started": "fixture"})
            result = lifecycle.wait_for_exit(config, store, "missing-controller")
            self.assertEqual(result["outcome"], "lost")
        finally:
            store.close()


class TransportTests(unittest.TestCase):
    def test_hermes_requires_one_successful_terminal_result(self):
        for events in ([{"type": "text", "text": "{}"}],
                       [{"type": "result", "exit_code": 1, "text": "{}"}],
                       [{"type": "result", "exit_code": 0, "text": "{}"}] * 2):
            with self.assertRaises(ValueError):
                agents.hermes_result(io.BytesIO("\n".join(json.dumps(x) for x in events).encode()))

    def test_transport_does_not_reinterpret_shell_text(self):
        result = agents.cli_command(model="model-$(not-a-shell)")
        self.assertIn("model-$(not-a-shell)", result)
        self.assertNotIn("--yolo", result)

    def test_pinned_provider_precedes_the_model_on_the_command_line(self):
        result = agents.cli_command(model="deepseek/deepseek-v4.1-flash", provider="commandcode")
        self.assertEqual(result[result.index("--provider") + 1], "commandcode")
        self.assertLess(result.index("--provider"), result.index("--model"))
        self.assertEqual(result[result.index("--model") + 1], "deepseek/deepseek-v4.1-flash")
        self.assertNotIn("--provider", agents.cli_command(model="plain-model"))

    def test_stamps_are_stored_as_epoch_and_rendered_in_local_finnish_time(self):
        import time as _time
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Helsinki"
        _time.tzset()
        try:
            self.assertEqual(agents.local_stamp(1793572015000), "2.11.2026 00:26:55")
            self.assertEqual(agents.local_stamp(1793572015000, seconds=False), "2.11.2026 00:26")
            self.assertEqual(agents.local_stamp(1786957500000, seconds=False), "17.8.2026 12:05")
            self.assertEqual(agents.local_stamp(""), "")
            self.assertEqual(agents.local_stamp(None), "")
            self.assertEqual(agents.local_stamp("not-a-timestamp"), "")
            for rendered in (agents.local_stamp(1793572015000), agents.local_stamp(1793572015000, seconds=False)):
                self.assertNotIn("T", rendered)
                self.assertNotIn("-", rendered)
            self.assertEqual(runner.epoch(1793572015000), 1793572015000)
            self.assertEqual(runner.epoch("1793572015000"), 1793572015000)
            self.assertEqual(runner.epoch(""), "")
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            _time.tzset()



if __name__ == "__main__":
    unittest.main()
