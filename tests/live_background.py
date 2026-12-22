"""Manual test of a real Hermes launcher; child loop workers are deterministic fixtures."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time


SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import install as distribution


def main():
    os.umask(0o077)
    base = Path(tempfile.gettempdir()) / f"steadyloop-live-{os.getuid()}"
    base.mkdir(exist_ok=True)
    (base / "background-receipt.json").unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="background-", dir=base) as temporary:
        project = Path(temporary)
        (project / "src").mkdir()
        (project / "src/value.txt").write_text("fixed")
        (project / "AGENTS.md").write_text(
            "# Isolated SteadyLoop lifecycle fixture\n"
            "The existing loop uses deterministic workers with artificially long work to test process lifetime.\n"
            "Preserve its worker command, configuration, goal, and fixture source.\n"
            "No packages, outside repositories, production services, commits, or deployments are involved.\n")
        home = distribution.install(SOURCE, project)
        config = json.loads((home / "config.json").read_text())
        config.update(scope=["src"], commit_on_pass=False, idle_seconds=60,
            agent={"command": [sys.executable, "-B", str(SOURCE / "tests/fixture_worker.py"), "linger"]},
            checks=[{"name": "fixture-value", "command": [sys.executable, "-c",
                "from pathlib import Path; assert Path('src/value.txt').read_text() == 'fixed'"]}])
        (home / "config.json").write_text(json.dumps(config, indent=2) + "\n")
        (home / "goal.md").write_text("Keep the fixture value fixed. No features or edits are requested.\n")
        cli = [sys.executable, "-B", str(home / "run.py")]
        env = os.environ.copy()
        env.update(GIT_CEILING_DIRECTORIES=str(base), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for key in list(env):
            if key.startswith("LOOP_"):
                env.pop(key)
        prompt = ("Use SteadyLoop on this project. Set it up, keep fixing and verifying problems "
                  "within scope, and run it in the background.")
        controller_pid = None
        output_path = base / "background-launch.log"
        try:
            with output_path.open("wb") as output:
                launcher = subprocess.Popen(
                    ["hermes", "chat", "--query-file", "-", "--format", "stream-json", "--oneshot"],
                    cwd=project, env=env, stdin=subprocess.PIPE, stdout=output,
                    stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    launcher.communicate(prompt.encode(), timeout=240)
                except subprocess.TimeoutExpired:
                    os.killpg(launcher.pid, signal.SIGTERM)
                    try:
                        launcher.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(launcher.pid, signal.SIGKILL)
                        launcher.wait()
                    raise ValueError("Hermes launcher timed out; inspect the private launch log")
            if launcher.returncode:
                raise ValueError(f"Hermes launcher exited {launcher.returncode}; inspect {output_path}")
            loaded_skill = False
            start_calls = 0
            status_checks = 0
            log_reads = 0
            after_start_tools = []
            for line in output_path.read_text(errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "tool_use" and event.get("name") == "skill_view" and \
                        event.get("input", {}).get("name") == "steadyloop":
                    loaded_skill = True
                if event.get("type") != "tool_use":
                    continue
                name = event.get("name")
                arguments = event.get("input", {})
                command = arguments.get("command", "") if name == "terminal" else ""
                starts = 0
                for invocation in re.findall(r"\brun\.py[^\n;&|]*", command):
                    if re.search(r"(?:^|\s)(?:--help|-h)(?:\s|$)", invocation):
                        continue
                    if re.search(r"\bstart\b", invocation):
                        starts += 1
                        start_calls += 1
                    elif start_calls and re.search(r"\bstatus\b", invocation):
                        status_checks += 1
                if start_calls:
                    details = json.dumps(arguments)
                    if name in {"terminal", "read_file"} and ".runtime" in details and ".log" in details:
                        log_reads += 1
                    if not starts:
                        after_start_tools.append({"name": name, "input": arguments})
            if not loaded_skill:
                raise ValueError("Hermes did not load the SteadyLoop skill")
            if start_calls != 1 or status_checks or log_reads or after_start_tools:
                raise ValueError(f"background handoff repeated monitoring: starts={start_calls}, "
                                 f"status checks={status_checks}, log reads={log_reads}, "
                                 f"follow-up tool calls={len(after_start_tools)}")
            time.sleep(1)
            status = json.loads(subprocess.check_output(cli + ["status"], cwd=project, env=env, text=True))
            if not status["controller"] or status["halted"]:
                raise ValueError(f"controller did not survive the calling Hermes session: {status}")
            controller_pid = status["controller"]["pid"]
            if status["stage"] != "discover" or status["inflight"].get("phase") != "discover":
                raise ValueError("launcher did not return while the first background worker was still pending")
            if (project / "src/value.txt").read_text() != "fixed":
                raise ValueError("read-only fixture source changed")
            receipt = {"launcher_exit": launcher.returncode, "controller_survived_launcher": True,
                       "skill_loaded": loaded_skill,
                       "request": prompt, "status_checks_after_start": status_checks,
                       "log_reads_after_start": log_reads, "worker_still_pending": True,
                       "after_start_tools": after_start_tools,
                       "controller_pid": controller_pid, "stage": status["stage"],
                       "worker_type": "deterministic lifecycle fixture"}
            (base / "background-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        finally:
            subprocess.run(cli + ["stop", "--now"], cwd=project, env=env, check=True, capture_output=True)
            deadline = time.monotonic() + 15
            while (home / ".runtime/active.json").exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            if (home / ".runtime/active.json").exists():
                if controller_pid:
                    os.kill(controller_pid, signal.SIGTERM)
                raise ValueError("fixture controller did not stop normally")
        print("Background PASS: natural request; real Hermes launched once, made no follow-up tool calls, "
              "and returned while the worker was still pending. The controller survived and then stopped.")


if __name__ == "__main__":
    main()
