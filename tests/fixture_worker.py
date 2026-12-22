"""Deterministic protocol fixture. This is not an AI adapter or project verifier."""

import json
import os
from pathlib import Path
import sys
import time


mode = sys.argv[1]
phase = os.environ["LOOP_PHASE"]
report_path = Path(os.environ["LOOP_REPORT"])
source = Path(os.environ["LOOP_ROOT"]) / os.environ.get("FIXTURE_SOURCE", "src/value.txt")
counter = report_path.parent / "fixture-attempts"

if mode == "exit_error" and phase == 'implement':
    print("synthetic infrastructure failure", file=sys.stderr)
    sys.exit(9)
if mode == "timeout" and phase == 'implement':
    time.sleep(30)
if mode == "linger":
    while True:
        time.sleep(1)

if phase == "implement":
    attempts = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(attempts))
    source.write_text("candidate" if mode == "repair" and attempts == 1 else "fixed")
if mode == "mutate_review" and phase == "verify":
    source.write_text("unreviewed change")
if mode == "mutate_discovery" and phase == "discover":
    source.write_text("unauthorized audit edit")

verdict = {"assess": "resolved" if source.read_text() == 'fixed' else 'implement',
           "implement": "ready", "verify": "pass", "discover": "complete"}[phase]
findings = []
if phase == "verify" and mode == "repair" and source.read_text() != "fixed":
    verdict = "fail"
    findings = [{"kind": "problem", "key": "value-invariant", "title": "Value invariant fails",
                 "priority": "p1", "risk": "low", "area": "src/value.txt",
                 "evidence": "The fixture value is candidate instead of fixed.",
                 "acceptance": "The value must be fixed.", "blocks_current": True, "reopen": False}]
if phase == "discover" and mode == "discover":
    findings = [{"kind": "problem", "key": "value-invariant", "title": "Value invariant fails",
                 "priority": "p1", "risk": "low", "area": "src/value.txt",
                 "evidence": "Synthetic discovery evidence.", "acceptance": "The value must be fixed.",
                 "blocks_current": False, "reopen": False}]

result = {"run_id": os.environ["LOOP_RUN_ID"], "phase": phase,
          "item_id": os.environ["LOOP_ITEM_ID"], "verdict": verdict,
          "summary": "Synthetic fixture " + verdict,
          "evidence": [f"fixture pid: {os.getpid()}", "Source inspected by deterministic test worker."],
          "coverage": [{"area": "src/value.txt", "outcome": "value invariant",
                        "scope": "current", "result": "pass", "detail": "Fixture-only evidence; not a real project audit."}],
          "findings": findings,
          "next_hypothesis": "Check the value invariant directly." if verdict == "fail" else ""}
if mode == "wrong_identity":
    result["run_id"] = "stale-report"
if mode == "false_pass" and phase == "verify":
    result["coverage"][0]["result"] = "unknown"
if phase == 'assess':
    result['assessment'] = {'category': 'defect', 'risk': 'low', 'requirement': 'Value must equal fixed',
        'impact': 'The fixture consumer needs the fixed value', 'reproduction': 'Read the value file', 'duplicate_of': ''}
if verdict in {'implement', 'fail'}:
    result['coverage'][0].update(result='fail', finding_key='value-invariant')
    result['findings'] = [{"kind": "problem", "key": "value-invariant", "title": "Value invariant fails",
        "priority": "p1", "risk": "low", "area": "src/value.txt", "evidence": "The value is not fixed",
        "acceptance": "The value must be fixed", "blocks_current": True, "reopen": False}]
report_path.write_text(json.dumps(result), encoding="utf-8")
print("fixture worker finished")
