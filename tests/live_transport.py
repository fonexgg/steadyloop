"""Manual provider-backed echo probe. Never included in automatic test discovery."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import uuid


SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from protocol import read_report, schema, validate_clarification


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile")
    exercises = parser.add_mutually_exclusive_group()
    exercises.add_argument("--exercise-repair", action="store_true")
    exercises.add_argument("--exercise-clarification", action="store_true")
    args = parser.parse_args()
    driver = "hermes"
    os.umask(0o077)
    workspace = Path(tempfile.gettempdir()) / f"steadyloop-live-{os.getuid()}" / driver
    workspace.mkdir(parents=True, exist_ok=True)
    with (workspace / "probe.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = uuid.uuid4().hex
        phase, item_id = ("verify", "P-00001") if args.exercise_clarification else ("discover", "")
        expected = schema(phase, token, item_id)
        schema_file = workspace / "schema.json"
        report_file = workspace / "report.json"
        if report_file.exists():
            report_file.unlink()
        schema_file.write_text(json.dumps(expected))
        response = {"run_id": token, "phase": phase, "item_id": item_id, "verdict": "pass" if phase == "verify" else "complete",
            "summary": "Structured transport echo probe.", "evidence": ["Returned the requested literal JSON response."],
            "coverage": [{"area": "transport", "outcome": "JSON response transport", "scope": "current", "result": "pass",
                          "detail": "Echo probe only; no project audit or code change."}],
            "findings": [], "next_hypothesis": ""}
        if args.exercise_clarification:
            response["findings"] = [{"kind": "problem", "key": "adjacent-echo", "title": "Synthetic adjacent gap",
                "priority": "p3", "risk": "low", "area": "transport", "evidence": "Literal probe data only",
                "acceptance": "Separate follow-up check", "blocks_current": False, "reopen": False}]
            response["coverage"].append({"area": "transport", "outcome": "Adjacent synthetic outcome",
                "scope": "current", "result": "unknown", "detail": "Current echo acceptance deliberately unverified; probe data only"})
        original = json.loads(json.dumps(response))
        prompt = ("This is a transport echo probe, not a coding task. Do not use tools, read files, modify files, "
                  "or perform an audit. Return exactly the following JSON object as your final response, with no prose. "
                  "The adapter saves it.\n" + json.dumps(response))
        if args.exercise_repair:
            prompt = ("This is a two-turn transport probe, not a coding task. Do not use any tools. "
                      "For this FIRST turn return exactly: Anti-slop review: PASS\n"
                      "That deliberately invalid receipt will trigger report recovery. On the next turn you will "
                      "be asked to return this literal report instead, using the same session:\n" + json.dumps(response))
        prompt_file = workspace / "prompt.txt"
        prompt_file.write_text(prompt)
        env = os.environ.copy()
        env.update(LOOP_PHASE=phase, LOOP_RUN_ID=token, LOOP_ITEM_ID=item_id, LOOP_ROOT=str(workspace),
                   LOOP_PROMPT=str(prompt_file), LOOP_SCHEMA=str(schema_file), LOOP_REPORT=str(report_file))
        command = [sys.executable, "-B", str(SOURCE / "agents.py"), driver]
        if args.profile:
            command += ["--profile", args.profile]
        def invoke(command):
            with prompt_file.open("rb") as source, (workspace / "output.log").open("ab") as output:
                process = subprocess.Popen(command, cwd=workspace, env=env, stdin=source, stdout=output,
                                           stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    return process.wait(timeout=120)
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
        (workspace / "output.log").write_text("")
        code = invoke(command)
        if args.exercise_repair or args.exercise_clarification:
            if code != 65:
                raise ValueError(f"expected a deliberately invalid first receipt, got exit {code}")
            failure = json.loads(report_file.with_suffix(".invalid.json").read_text())
            prompt_file.write_text("REPORT REPAIR ONLY. No tools or source changes. Return the literal JSON report "
                                   "provided in the prior turn, preserving its evidence and identity.\n" + json.dumps(expected))
            if args.exercise_clarification:
                response['verdict'] = 'blocked'
                response['next_hypothesis'] = 'Verify the unknown current outcome in a later task.'
                prompt_file.write_text("REPORT REPAIR ONLY. Do not use tools. Preserve findings, evidence, "
                    "and coverage exactly. Correct the verdict to blocked and set next_hypothesis to "
                    "Verify the unknown current outcome in a later task. Return only the JSON report.\n" + json.dumps(expected))
            code = invoke(command + ["--resume", failure["session_id"]])
        if code:
            print(f"{driver}: probe exited {code}; private diagnostics: {workspace / 'output.log'}")
            return 2
        result = read_report(report_file, expected)
        if args.exercise_clarification:
            validate_clarification(original, result)
        if result != response:
            raise ValueError("response did not match the requested echo")
        print(f"{driver}: real CLI/provider returned the exact validated report; "
              f"profile={args.profile or 'inherited'}, resumed recovery={args.exercise_repair}, "
              f"review clarification={args.exercise_clarification}; no project tools requested")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
