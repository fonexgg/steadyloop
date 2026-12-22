"""Manual Hermes process-registry integration; queues a local event, sends no messages."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time


SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import install as distribution

sys.path.insert(0, os.environ.get("HERMES_AGENT_DIR", str(Path.home() / ".hermes" / "hermes-agent")))
import hermes_bootstrap


def main():
    os.umask(0o077)
    base = Path(tempfile.gettempdir()) / f"steadyloop-live-{os.getuid()}"
    base.mkdir(exist_ok=True)
    receipt_path = base / "notification-receipt.json"
    receipt_path.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="notification-", dir=base) as temporary:
        root = Path(temporary)
        os.environ["HERMES_HOME"] = str(root / "hermes-home")
        Path(os.environ["HERMES_HOME"]).mkdir()
        from tools.process_registry import ProcessRegistry
        from tools.process_registry import _checkpoint_path
        assert root in _checkpoint_path().parents, "notification registry must use the isolated data root"

        project = root / "project"
        (project / "src").mkdir(parents=True)
        (project / "src/value.txt").write_text("fixed")
        home = distribution.install(SOURCE, project)
        data = json.loads((home / "config.json").read_text())
        worker = ("from pathlib import Path\nimport time\n"
                  "while not Path('fail-worker').exists(): time.sleep(0.1)\n"
                  "raise SystemExit(9)\n")
        data.update(scope=["src"], commit_on_pass=False,
                    agent={"command": [sys.executable, "-c", worker]},
                    checks=[{"name": "fixture-value", "command": [sys.executable, "-c",
                        "from pathlib import Path; assert Path('src/value.txt').read_text() == 'fixed'"]}])
        (home / "config.json").write_text(json.dumps(data))
        (home / "goal.md").write_text("Isolated exit-notification test. No source edits.\n")
        cli = [sys.executable, "-B", str(home / "run.py")]
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(base), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1")
        registry = ProcessRegistry()
        watcher = None
        try:
            subprocess.run(cli + ["start", "--watch"], cwd=project, env=env, check=True, capture_output=True)
            status = json.loads(subprocess.check_output(cli + ["status"], cwd=project, env=env, text=True))
            token = status["controller"]["token"]
            watcher = registry.spawn_local(shlex.join(cli + ["wait", "--run-id", token]),
                                           cwd=str(project), env_vars=env, task_id="steadyloop-fixture")
            watcher.notify_on_complete = True
            (project / "fail-worker").touch()
            notification = registry.completion_queue.get(timeout=20)
            assert notification["exit_code"] == 2, notification
            output = json.loads(notification["output"])
            assert output["token"] == token and output["outcome"] == "blocked", output
            assert "process exited 9" in output["detail"], output
            assert not (home / ".runtime/active.json").exists()
            receipt = {"hermes_completion_event": True, "exit_code": 2, "outcome": "blocked",
                       "detail": output["detail"], "run_identity_matched": True,
                       "external_message_delivery": "not exercised"}
        finally:
            subprocess.run(cli + ["stop", "--now"], cwd=project, env=env, capture_output=True)
            if watcher and watcher.process.poll() is None:
                watcher.process.terminate()
                watcher.process.wait(timeout=5)
            deadline = time.monotonic() + 10
            while (home / ".runtime/active.json").exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not (home / ".runtime/active.json").exists(), "fixture controller failed to stop"
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
        print("Notifications PASS: installed Hermes queued a completion event with the exact blocked-run reason. "
              "No external message was sent.")


if __name__ == "__main__":
    main()
