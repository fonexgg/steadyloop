"""Strict worker reports; a successful process exit is not an accepted result."""

import json
import os
import re
import stat
from copy import deepcopy


VERDICTS = {
    "assess": ["implement", "resolved", "decompose", "dismiss", "duplicate", "defer", "blocked"],
    "implement": ["ready", "blocked"],
    "verify": ["pass", "fail", "blocked"],
    "discover": ["complete", "blocked"],
}

CAPS = {
    "summary": 8000,
    "evidence": 4000,
    "detail": 4000,
    "text": 4000,
    "area": 320,
    "outcome": 800,
    "title": 300,
    "findings": 12,
}


class ReportConflict(ValueError):
    """Ambiguous identity or contradictory evidence must not be repaired into success."""

    def __init__(self, message, terminal=None):
        super().__init__(message)
        self.terminal = terminal


class ReviewConflict(ValueError):
    """An identified, structurally valid review needs a verdict or scope clarification."""


def string(maximum=1200, minimum=1, nullable=False):
    spec = {"type": "string", "minLength": minimum, "maxLength": maximum}
    if nullable:
        spec["nullable"] = True
    return spec


def obj(properties, optional=()):
    return {
        "type": "object",
        "properties": properties,
        "required": [key for key in properties if key not in optional],
        "additionalProperties": False,
    }


def array(items, maximum=24, minimum=0):
    return {"type": "array", "items": items, "maxItems": maximum, "minItems": minimum}


def choice(values):
    return {"type": "string", "enum": values}


def schema(phase, run_id, item_id, *, current_key=None):
    finding = obj({
        "kind": choice(["problem", "idea"]),
        "key": string(160),
        "title": string(CAPS["title"]),
        "priority": choice(["p0", "p1", "p2", "p3"]),
        "risk": choice(["low", "medium", "high"]),
        "area": string(CAPS["area"]),
        "evidence": string(CAPS["text"]),
        "acceptance": string(CAPS["text"]),
        "blocks_current": {"type": "boolean"},
        "reopen": {"type": "boolean"},
        "impact": choice(["low", "medium", "high"]),
        "effort": choice(["small", "medium", "large"]),
        "non_goals": string(1000, 0),
    }, optional=("impact", "effort", "non_goals"))

    coverage_entry = obj({
        "area": string(CAPS["area"]),
        "outcome": string(CAPS["outcome"]),
        "scope": choice(["current", "adjacent"]),
        "result": choice(["pass", "fail", "unknown", "not_applicable"]),
        "detail": string(CAPS["detail"]),
        "finding_key": {
            **string(160),
            "description": (
                "Required only for failed outcomes. Omit on passing/unknown/not_applicable outcomes "
                "unless linking a reported adjacent finding. Current-scope failures may cite the "
                "active item's issue_key instead of re-filing it."
            ),
        },
    }, optional=("finding_key",))

    require_coverage = phase in {"assess", "verify"}
    optional_fields = ["learnings"]
    if not require_coverage:
        optional_fields.append("coverage")

    fields = {
        "run_id": choice([run_id]),
        "phase": choice([phase]),
        "item_id": choice([item_id]),
        "verdict": choice(VERDICTS[phase]),
        "summary": string(CAPS["summary"]),
        "evidence": array(string(CAPS["evidence"]), maximum=32, minimum=1),
        "coverage": array(coverage_entry, maximum=32, minimum=1 if require_coverage else 0),
        "findings": array(finding, maximum=CAPS["findings"]),
        "next_hypothesis": string(CAPS["text"], 0),
        "learnings": array(string(600), maximum=6),
    }

    if phase == "assess":
        fields["assessment"] = obj({
            "category": choice(["defect", "requested", "improvement", "maintenance", "invalid", "uncertain"]),
            "risk": choice(["low", "medium", "high"]),
            "requirement": string(CAPS["text"], 0),
            "impact": string(CAPS["text"], 0),
            "reproduction": string(CAPS["text"], 0),
            "duplicate_of": string(40, 0),
            "impact_level": choice(["low", "medium", "high"]),
            "effort": choice(["small", "medium", "large"]),
        }, optional=("impact_level", "effort"))
        fields["plan_hint"] = obj({
            "root_cause": string(2000, 0),
            "target_files": array(string(CAPS["area"]), maximum=16),
            "approach": string(3000, 0),
            "targeted_check": string(600, 0),
        }, optional=("root_cause", "target_files", "approach", "targeted_check"))
        subtask = obj({
            "kind": choice(["problem", "idea"]),
            "key": string(160),
            "title": string(CAPS["title"]),
            "priority": choice(["p0", "p1", "p2", "p3"]),
            "risk": choice(["low", "medium", "high"]),
            "area": string(CAPS["area"]),
            "evidence": string(CAPS["text"]),
            "acceptance": string(CAPS["text"]),
            "impact": choice(["low", "medium", "high"]),
            "effort": choice(["small", "medium", "large"]),
        }, optional=("kind", "priority", "risk", "impact", "effort"))
        fields["subtasks"] = array(subtask, maximum=6, minimum=2)
        optional_fields.extend(["plan_hint", "subtasks"])
    elif phase == "implement":
        fields["root_cause"] = string(3000, 0)
        fields["changes_made"] = array(string(400), maximum=32)
        optional_fields.extend(["root_cause", "changes_made"])
    elif phase == "discover":
        fields["areas_inspected"] = array(string(400), maximum=32)
        fields["remaining_blindspots"] = array(string(400), maximum=16)
        optional_fields.extend(["areas_inspected", "remaining_blindspots"])

    result = obj(fields, optional=tuple(optional_fields))
    if item_id and current_key:
        result["x-current-item-key"] = current_key
    return result


def validate(value, spec, path="report"):
    """Validate only the JSON Schema subset emitted above, without dependencies."""
    if spec.get("nullable") and value is None:
        return
    if "enum" in spec and value not in spec["enum"]:
        raise ValueError(f"{path}: unexpected value {value!r}")
    kind = spec.get("type")
    if kind == "object":
        if not isinstance(value, dict) or not set(spec["required"]).issubset(value) or set(value) - set(spec["properties"]):
            raise ValueError(f"{path}: fields must be {list(spec['properties'])}")
        for key in value:
            validate(value[key], spec["properties"][key], f"{path}.{key}")
    elif kind == "array":
        if not isinstance(value, list) or not spec["minItems"] <= len(value) <= spec["maxItems"]:
            raise ValueError(f"{path}: invalid array length or type")
        for index, child in enumerate(value):
            validate(child, spec["items"], f"{path}[{index}]")
    elif kind == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path}: expected string")
        minimum, maximum = spec.get("minLength", 0), spec.get("maxLength", 131072)
        if not minimum <= len(value) <= maximum:
            raise ValueError(f"{path}: string length {len(value)} outside {minimum}..{maximum}")
        if minimum and not value.strip():
            raise ValueError(f"{path}: blank text")
    elif kind == "boolean" and type(value) is not bool:
        raise ValueError(f"{path}: expected boolean")
    elif kind == "integer" and type(value) is not int:
        raise ValueError(f"{path}: expected integer")


def _normalize_report(value, expected):
    """Strip benign null/empty optional finding_key on non-failed rows and discover blocks_current."""
    if not isinstance(value, dict):
        return value
    phase = expected["properties"]["phase"]["enum"][0]
    coverage = value.get("coverage")
    if isinstance(coverage, list):
        for entry in coverage:
            if not isinstance(entry, dict):
                continue
            if entry.get("result") != "fail" and "finding_key" in entry:
                fk = entry["finding_key"]
                if fk is None or (isinstance(fk, str) and not fk.strip()):
                    entry.pop("finding_key", None)
    if phase == "discover" and isinstance(value.get("findings"), list):
        for finding in value["findings"]:
            if isinstance(finding, dict) and finding.get("blocks_current") is True:
                finding["blocks_current"] = False
    return value


def read_report(path, expected, *, check_verdict=True):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("report must be a regular JSON file")
        raw = handle.read(131073)
    return parse_report(raw, expected, check_verdict=check_verdict)


def _edit_distance_le(a, b, limit=2):
    if not isinstance(a, str) or not isinstance(b, str) or abs(len(a) - len(b)) > limit:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            cur[j] = val
            if val < row_min:
                row_min = val
        if row_min > limit:
            return False
        prev = cur
    return prev[-1] <= limit


def decode_report(raw, expected, path="report"):
    if len(raw) > 131072:
        raise ValueError("report must be no larger than 128 KiB")

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ReportConflict(f"duplicate report field: {key}")
            result[key] = value
        return result

    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    if isinstance(value, dict):
        exp_phase = expected["properties"]["phase"]["enum"][0]
        exp_item = expected["properties"]["item_id"]["enum"][0]
        for field in ("phase", "item_id"):
            if field in value and value[field] != expected["properties"][field]["enum"][0]:
                raise ReportConflict(f"report {field} does not match the active worker")
        if "run_id" in value:
            exp_run = expected["properties"]["run_id"]["enum"][0]
            if value["run_id"] != exp_run:
                if (
                    len(exp_run) >= 8
                    and value.get("phase") == exp_phase
                    and value.get("item_id") == exp_item
                    and _edit_distance_le(value["run_id"], exp_run, limit=2)
                ):
                    raise ValueError(
                        f"report run_id typo ({value['run_id']!r} != {exp_run!r}); echo exact run_id {exp_run!r}"
                    )
                raise ReportConflict("report run_id does not match the active worker")
        if path == "report":
            _normalize_report(value, expected)
    validate(value, expected, path)
    return value


def parse_report(raw, expected, *, check_verdict=True):
    value = decode_report(raw, expected)
    findings = {x["key"]: x for x in value["findings"]}
    if len(findings) != len(value["findings"]):
        raise ReportConflict("duplicate finding keys make coverage references ambiguous")
    if not check_verdict:
        return value
    coverage = value.get("coverage", [])
    current = [x for x in coverage if x["scope"] == "current"]
    current_keys = {expected["properties"]["item_id"]["enum"][0], expected.get("x-current-item-key")} - {"", None}
    for entry in coverage:
        if "finding_key" in entry:
            related = findings.get(entry["finding_key"])
            if related is None:
                if entry["finding_key"] in current_keys and entry["result"] in {"pass", "not_applicable"}:
                    pass
                elif entry["scope"] != "current" or entry["finding_key"] not in current_keys:
                    raise ReviewConflict(
                        f"coverage references unknown finding {entry['finding_key']!r}; "
                        "use a reported finding, the active item's key in current scope, or clear finding_key with null on non-failed entries"
                    )
            elif (
                value["phase"] != "discover"
                and entry["result"] == "fail"
                and related["blocks_current"] != (entry["scope"] == "current")
            ):
                raise ReviewConflict("failed coverage scope and finding blocks_current must agree")
        if entry["result"] == "fail" and "finding_key" not in entry:
            raise ReviewConflict("a failed outcome must link its demonstrated finding")
    for finding in value["findings"]:
        if finding["blocks_current"] and not any(
            x["scope"] == "current" and x["result"] == "fail" and x.get("finding_key") == finding["key"]
            for x in current
        ):
            raise ReviewConflict("a blocking finding requires a linked failed current outcome")
    passing = value["verdict"] in {"pass", "resolved"}
    if passing and any(x["blocks_current"] for x in value["findings"]):
        raise ReviewConflict("a passing review cannot contain a blocking finding")
    if passing and (
        not any(x["result"] == "pass" for x in current)
        or any(x["result"] in {"fail", "unknown"} for x in current)
    ):
        raise ReviewConflict("a passing review requires demonstrated current success and no failed or unknown current outcomes")
    if value["verdict"] in {"fail", "blocked", "defer"} and not value["next_hypothesis"].strip():
        raise ReviewConflict("failed/blocked/deferred reports must supply a next investigation or unblock action")
    if value["phase"] == "assess":
        assessment = value["assessment"]
        decision = value["verdict"]
        if decision in {"implement", "resolved", "decompose", "duplicate", "dismiss"} and not all(
            assessment[key].strip() for key in ("requirement", "impact", "reproduction")
        ):
            raise ReviewConflict("assessment decisions require a requirement, impact and observed reproduction or counterevidence")
        if decision == "implement" and (
            assessment["category"] not in {"defect", "requested", "improvement"}
            or not any(x["result"] == "fail" for x in current)
        ):
            raise ReviewConflict("implementation requires an evidenced defect, improvement, or requested behavior with a failed current outcome")
        if decision == "decompose":
            subtasks = value.get("subtasks") or []
            if assessment["category"] not in {"defect", "requested", "improvement"} or len(subtasks) < 2:
                raise ReviewConflict("decompose requires an evidenced defect, improvement, or request with 2..6 ordered subtasks")
            if len({x["key"].casefold() for x in subtasks}) != len(subtasks):
                raise ReportConflict("decompose subtasks must use distinct keys")
        if decision == "resolved" and assessment["category"] not in {"defect", "requested", "improvement"}:
            raise ReviewConflict("cosmetic or uncertain findings cannot be counted as resolved defects")
        if decision == "dismiss" and assessment["category"] not in {"maintenance", "invalid"}:
            raise ReviewConflict("uncertainty cannot dismiss a candidate")
        if decision == "duplicate" and not assessment["duplicate_of"].strip():
            raise ReviewConflict("duplicate assessment requires an existing item identity")
        if assessment["duplicate_of"] and not re.fullmatch(r"[PI]-\d+", assessment["duplicate_of"]):
            raise ValueError("duplicate_of must be a queue label such as P-00001")
    return value


def validate_clarification(original, replacement, current_key=None):
    if any(original[key] != replacement[key] for key in ("run_id", "phase", "item_id")):
        raise ReportConflict("report clarification changed worker identity")
    old_findings = [{k: v for k, v in x.items() if k != "blocks_current"} for x in original["findings"]]
    new_findings = [{k: v for k, v in x.items() if k != "blocks_current"} for x in replacement["findings"]]
    if old_findings != new_findings or original["evidence"] != replacement["evidence"]:
        raise ReportConflict("report clarification removed or changed recorded findings/evidence")
    for old, new in zip(original["findings"], replacement["findings"]):
        if old["blocks_current"] and not new["blocks_current"]:
            raise ReportConflict("report clarification cannot erase declared blockers in findings")
    before, after = original.get("coverage", []), replacement.get("coverage", [])
    if len(before) != len(after):
        raise ReportConflict("report clarification removed or added coverage")
    finding_keys = {x["key"] for x in original["findings"]}
    current_keys = {original["item_id"], current_key} - {"", None}
    for old, new in zip(before, after):
        if {k: v for k, v in old.items() if k not in {"scope", "finding_key"}} != {
            k: v for k, v in new.items() if k not in {"scope", "finding_key"}
        }:
            raise ReportConflict("report clarification changed observed coverage; no new checks ran")
        if original["phase"] != "discover" and old["scope"] == "current" and new["scope"] != "current":
            raise ReportConflict("report clarification cannot move current coverage outside acceptance")
        old_key = old.get("finding_key")
        new_key = new.get("finding_key")
        # Preserve valid links to reported findings and valid current-scope item links;
        # allow correcting or clearing dangling/mis-scoped links on non-failed entries.
        valid_old_link = (
            old_key in finding_keys
            or (old["scope"] == "current" and old_key in current_keys)
        )
        if valid_old_link and old_key != new_key:
            raise ReportConflict("report clarification cannot reassign an existing finding link")
    if original.get("assessment") != replacement.get("assessment"):
        raise ReportConflict("report clarification changed assessment evidence")
    if original["verdict"] in {"fail", "blocked"} and replacement["verdict"] in {
        "pass", "resolved", "ready", "implement", "decompose", "complete",
    }:
        raise ReportConflict("report clarification cannot turn a failure into a pass")


def clarification_schema(expected, original):
    fields = {
        key: expected["properties"][key]
        for key in ("run_id", "phase", "item_id", "verdict", "summary", "next_hypothesis")
    }
    coverage_len = len(original.get("coverage", []))
    fields["coverage"] = array(
        obj({
            "index": {"type": "integer", "enum": list(range(coverage_len))},
            "scope": choice(["current", "adjacent"]),
            "finding_key": string(160, minimum=0, nullable=True),
        }, optional=("scope", "finding_key")),
        maximum=max(24, coverage_len),
    )
    fields["findings"] = array(
        obj({"key": string(160), "blocks_current": {"type": "boolean"}}),
        maximum=CAPS["findings"],
    )
    return obj(fields, optional=("verdict", "summary", "next_hypothesis", "coverage", "findings"))


def parse_clarification(raw, expected, original):
    """Apply metadata edits to controller-owned observations, then validate the report."""
    patch = decode_report(raw, clarification_schema(expected, original), path="clarification patch")
    replacement = deepcopy(original)
    for key in ("verdict", "summary", "next_hypothesis"):
        if key in patch:
            replacement[key] = patch[key]
    seen = set()
    for entry in patch.get("coverage", []):
        index = entry["index"]
        if index in seen:
            raise ReviewConflict("report clarification repeats a coverage index")
        seen.add(index)
        target = replacement["coverage"][index]
        if "scope" in entry:
            target["scope"] = entry["scope"]
        if "finding_key" in entry:
            fk = entry["finding_key"]
            if fk is None or (isinstance(fk, str) and not fk.strip()):
                if target["result"] == "fail":
                    raise ReviewConflict("cannot clear finding_key on a failed coverage outcome")
                target.pop("finding_key", None)
            else:
                target["finding_key"] = fk
    findings = {x["key"]: x for x in replacement["findings"]}
    seen.clear()
    for entry in patch.get("findings", []):
        key = entry["key"]
        if key not in findings or key in seen:
            raise ReviewConflict("report clarification needs distinct existing finding keys")
        seen.add(key)
        findings[key]["blocks_current"] = entry["blocks_current"]
    try:
        validate_clarification(original, replacement, expected.get("x-current-item-key"))
    except ReportConflict as error:
        raise ReviewConflict(str(error)) from error
    return parse_report(json.dumps(replacement, ensure_ascii=False, separators=(",", ":")).encode(), expected)
