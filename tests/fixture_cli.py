#!/usr/bin/env python3
"""A local transport fixture for CLI argument and terminal-envelope tests."""

import json
import os
from pathlib import Path
import sys


driver = Path(sys.argv[0]).name
if "--help" in sys.argv:
    print("--query-file --format stream-json --oneshot --resume --in --toolsets")
    raise SystemExit(0)
if os.environ.get("FAKE_CHECK_LOCKS"):
    descriptors = json.loads(os.environ.get("LOOP_LOCK_FDS", "[]"))
    assert len(descriptors) == 2, "native worker must inherit both controller locks"
    for descriptor in descriptors:
        assert os.readlink(f"/proc/self/fd/{descriptor}").endswith(".lock")
if os.environ.get("FAKE_CHECK_CONTEXT"):
    assert not any(key.startswith("HERMES_KANBAN_") for key in os.environ)
    assert "HERMES_QUIET_TURN_REPORT_FILE" not in os.environ
    assert "HERMES_TURN_AUTHOR" not in os.environ
    assert os.environ["HERMES_HOME"] == os.environ["FAKE_EXPECTED_HOME"]
phase = os.environ["LOOP_PHASE"]
root = Path(os.environ["LOOP_ROOT"])
assert driver == "hermes"
if "-p" in sys.argv:
    phase_agents = json.loads(os.environ.get("FAKE_EXPECT_PHASE_AGENTS", "{}"))
    expected = phase_agents.get(phase, phase_agents.get('verify') if phase == 'assess' else None)
    assert sys.argv[sys.argv.index("-p") + 1] == (expected["profile"] if expected else os.environ["FAKE_EXPECT_PROFILE"])
    if expected:
        assert sys.argv[sys.argv.index("--model") + 1] == expected["model"]
        if expected.get("provider"):
            assert sys.argv[sys.argv.index("--provider") + 1] == expected["provider"]
assert "chat" in sys.argv and "stream-json" in sys.argv and "--oneshot" in sys.argv
assert not any(arg in sys.argv for arg in ("--yolo", "-z", "--dangerously-bypass-approvals-and-sandbox"))
repair = "--resume" in sys.argv
prompt = sys.stdin.read()
if repair:
    assert sys.argv[sys.argv.index("--resume") + 1] == "fixture-session"
    assert sys.argv[sys.argv.index("--in") + 1] == str(root)
    assert "--toolsets" not in sys.argv
    assert "REPORT REPAIR" in prompt
    if os.environ.get("FAKE_REPAIR_MUTATES"):
        (root / "src/value.txt").write_text("unexpected-repair-edit")
else:
    assert "The native adapter writes the report" in prompt
if phase == "implement" and not repair:
    (root / "src/value.txt").write_text("fixed")
if phase == "verify":
    assert (root / "src/value.txt").read_text() == "fixed"
result = {"run_id": os.environ["LOOP_RUN_ID"], "phase": phase, "item_id": os.environ["LOOP_ITEM_ID"],
          "verdict": {"assess": "resolved" if (root/'src/value.txt').read_text() == 'fixed' else 'implement',
                      "implement": "ready", "verify": "pass", "discover": "complete"}[phase],
          "summary": "Synthetic native transport result", "evidence": ["Fixture value checked"],
          "coverage": [{"area": "src/value.txt", "outcome": "fixed value", "scope": "current", "result": "pass", "detail": "Fixture only"}],
          "findings": [], "next_hypothesis": ""}
if phase == 'assess':
    result['assessment'] = {'category': 'defect', 'risk': 'low', 'requirement': 'Value must equal fixed',
        'impact': 'Fixture behavior is broken', 'reproduction': 'Read the value file', 'duplicate_of': ''}
    if result['verdict'] == 'implement':
        result['coverage'][0].update(result='fail', finding_key='value-invariant')
        result['findings'] = [{'kind': 'problem', 'key': 'value-invariant', 'title': 'Value is broken',
            'priority': 'p1', 'risk': 'low', 'area': 'src/value.txt', 'evidence': 'Value is broken',
            'acceptance': 'Value is fixed', 'blocks_current': True, 'reopen': False}]
    if os.environ.get('FAKE_CURRENT_KEY_ONLY'):
        expected_schema = json.loads(Path(os.environ['LOOP_SCHEMA']).read_text())
        result['coverage'][0]['finding_key'] = expected_schema['x-current-item-key']
        result['findings'] = []
    if os.environ.get('FAKE_BAD_CURRENT_LINK'):
        result['coverage'][0]['finding_key'] = 'misspelled-key'
    if os.environ.get('FAKE_SCOPE_CONFLICT'):
        result['findings'][0]['blocks_current'] = False
    if os.environ.get('FAKE_MAINTENANCE_AS_DEFECT'):
        result['assessment']['category'] = 'maintenance'
if os.environ.get("FAKE_SCHEMA_ERROR") and not repair:
    result.pop("coverage")
if os.environ.get("FAKE_FALSE_PASS") and phase == "verify":
    result["coverage"][0]["result"] = "unknown"
if os.environ.get("FAKE_ADJACENT_GAP") and phase == "verify":
    result["findings"] = [{"kind": "problem", "key": "adjacent-boundary", "title": "An adjacent boundary defect",
        "priority": "p3", "risk": "low", "area": "src/value.txt", "evidence": "A separate boundary probe failed",
        "acceptance": "That separate boundary works", "blocks_current": False, "reopen": False}]
    result["coverage"].append({"area": "src/value.txt", "outcome": "Adjacent boundary", "scope": "adjacent", "result": "unknown",
                               "detail": "Separate from the current value invariant", "finding_key": "adjacent-boundary"})
    if os.environ.get('FAKE_DROP_FINDING_ON_REPAIR') and not repair:
        result['coverage'][-1]['scope'] = 'current'
    if repair:
        result['coverage'][-1]['scope'] = 'adjacent'
        result["coverage"][-1]["finding_key"] = "adjacent-boundary"
        if os.environ.get("FAKE_DROP_FINDING_ON_REPAIR"):
            result["findings"] = []
            result["coverage"].pop()
if os.environ.get("FAKE_WRONG_IDENTITY"):
    result["run_id"] = "another-worker"
if os.environ.get('FAKE_UNICODE_REPORT') and phase == 'assess':
    result['evidence'] = ['ö'*1600]*24
if repair and os.environ.get('LOOP_CLARIFICATION'):
    assert 'SMALL CLARIFICATION PATCH' in prompt
    if not os.environ.get('FAKE_DROP_FINDING_ON_REPAIR'):
        result = {key:result[key] for key in ('run_id','phase','item_id','verdict','summary','next_hypothesis')}
        if os.environ.get('FAKE_BAD_CURRENT_LINK') and phase == 'assess':
            result['coverage'] = [{'index':0, 'finding_key':'value-invariant'}]
        if os.environ.get('FAKE_SCOPE_CONFLICT') and phase == 'assess':
            result['findings'] = [{'key':'value-invariant', 'blocks_current':True}]
if os.environ.get("FAKE_TRACE"):
    with Path(os.environ["FAKE_TRACE"]).open("a") as trace:
        trace.write(json.dumps({"phase": phase, "repair": repair, "argv": sys.argv[1:]}) + "\n")
print(json.dumps({"type": "system", "subtype": "init"}))
print(json.dumps({"type": "text", "text": "Progress is not a report."}))
if not repair or os.environ.get("FAKE_REPAIR_TOOL"):
    print(json.dumps({"type": "tool_use", "name": "fixture"}))
print(json.dumps({"type": "result", "exit_code": int(os.environ.get("FAKE_NATIVE_FAIL", "0")),
                  "session_id": "" if os.environ.get("FAKE_MISSING_SESSION") else "fixture-session",
                  "text": "Anti-slop review: PASS" if (os.environ.get("FAKE_PROSE_FINAL") and
                  phase == os.environ.get('FAKE_PROSE_PHASE', phase)) or
                  os.environ.get("FAKE_PROSE_ONCE") and not repair else
                  "```json\n" + json.dumps(result, ensure_ascii=False) + "\n```"}))
