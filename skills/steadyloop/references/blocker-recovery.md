# Blocker recovery

Use this reference when diagnosing a stopped run. A diagnosis request authorizes
inspection, not repairs or a restart. Preserve an explicit stop instruction.

## Establish the actual state

Read `python3 loop/run.py version --json` and one `status` snapshot. Identify the
item, phase, controller, run, and actual halt reason. For 1.1.0 and later,
`last_error` identifies the rejection category, worker session, timestamp, and
artifact. Read that artifact or a bounded relevant log excerpt. A log full of
tool names does not establish whether the final report was valid.

Inspect Git without resetting, stashing, deleting, or committing unrelated work:

```bash
git status --short
git log --oneline -5
git show --stat FIX_COMMIT_SHA
git merge-base --is-ancestor FIX_COMMIT_SHA HEAD
```

A commit and passing tests are evidence to inspect. They do not by themselves
complete an item whose independent review is missing or whose baseline changed.
The controller's generated boards show accepted queue state, not every claim a
worker made. Do not edit boards or set item status manually.

## Classify the failure

- `report_format` / adapter exit 65: malformed output, missing schema fields, or
  exceeded string length caps (from 3.0.0 caps are `summary` <= 8000,
  `evidence`/`detail` <= 4000, up to 12 findings; `coverage` is optional on
  `implement`/`discover`, empty/null `finding_key` on non-failed entries is
  normalized, and `agents.py` extracts a single unambiguous JSON envelope from
  fenced/prose-wrapped output).
- `review_conflict` / exit 65: an identified review needs verdict or coverage
  clarification. From 3.0.0 clarification patches accept `"finding_key": null`
  to clear invalid links on non-failed entries (eliminating the adjacent-unknown
  deadlock) while still forbidding clearing failed links, erasing blockers,
  demoting current scope, or turning unknown outcomes into passes.
- `report_conflict` / exit 66: duplicate fields, mismatched identity, or prohibited
  recovery tool calls. Do not rewrite identities or erase blockers to force a pass.
- `budget_exhausted` / exit 68: worker hit iteration/turn limit before emitting
  a report; skips pointless report-repair retries and quarantines or halts cleanly.
- `transient_failure` / exit 75: provider 429/5xx or stream reset; controller
  automatically retries with bounded exponential backoff before halting.
- `agent_failure` / exit 69: permanent provider, auth, or model-routing failure.
  Run `doctor --probe` to verify pins and check executables on PATH.
- Quarantined items (3.0.0+): when `quarantine_policy` is `auto` (with another
  item queued or `--watch`) or `always`, item-scoped failures save a patch under
  `.runtime/quarantine/`, restore clean baseline in Git repos, mark only that
  item `blocked` with `blocker_kind` and `quarantine_ref`, and continue the
  queue. Use `reopen ID` after fixing the cause. Use `abandon --reason` to clear
  a stopped `discover` or blocked checkpoint.

Native rejections retain bounded artifacts in `.runtime/rejections/`. If a validly
identified review cannot be accepted, scoped findings are queued as candidates for
assessment. Reports with identity conflicts remain diagnostic evidence only. Any
item that still becomes a proposal must be inspected before approval; do not
automatically approve every claim. Do not assume most halts have one particular cause.

Before 1.1.0, exit 2 could hide a report conflict and its response might not have
been retained. Read the named log's actual error. The old timestamp on
`last-invalid-response.txt` may belong to another run. Upgrade a stopped managed
copy through the master installer when maintenance is authorized.

## Recover a historical report only when its local artifact is missing

When using the built-in Hermes driver, locate the exact worker session from its log
or receipt and open the selected profile's session database read-only (`mode=ro`).
Do not search unrelated conversations or assume every profile uses the default
database. Select only that session's final assistant text and model/profile
metadata. Inspect the message role and tool-call fields, since the latest assistant
message may be a tool call. Check `run_id`, `phase`, and `item_id` against the
saved worker invocation. Save the unaltered report privately in the project runtime
directory. Never print secrets or entire unrelated transcripts into chat.

A report recovered from history is not a fresh passing review. For an original
verify invocation, reconciliation's `--report PATH` can preserve its findings as
candidates while requiring current checks and a new verifier.

## Abandoning a stopped blocked checkpoint with preserved edits

From 2.2.0, there is no manual `proposed` approval gate: demonstrated defects and
requested improvements of any risk level proceed automatically through
implementation, checks, fresh review, and commit (legacy `proposed` rows are
picked up automatically). If a stopped checkpoint is `blocked` (or a legacy
`proposed` row) with preserved edits on disk and you want to abandon it, revert or
move the preserved files first and then run `dismiss`, `defer`, or `duplicate` on
that item while stopped; the controller verifies edits are reverted, archives the
checkpoint, and clears `current` and `halted`.

## Reconcile external commits with the supported command

Version 2.0 automatically adopts disjoint forward commits and invalidates previous
verification. From 2.1.0, in-scope commits landing during an active writable
`implement` phase halt instead of being silently adopted (preventing unauthorized
worker commits), untracked `.gitignore`-matched paths are skipped in snapshots,
and out-of-scope non-blocking findings are recorded as `out_of_scope` events
instead of halting a valid review. Use reconciliation for ambiguous/overlapping
checkpoint changes.
For queued items fixed externally, use `resolve ID --reason ... --commit SHA` or
`sync --reason ...` instead. These schedule current verification without marking done.
For isolated worktrees use `workspace status` and `workspace sync`; integration
requires the current combined-tree receipt. Never discard a merge conflict to make
the controller look healthy.

Never issue SQL updates to `current.head`, guards, baselines, accepted workspaces,
or completion state. Changing only HEAD leaves the old source baseline and
verification attached to a different tree. A database backup does not make that
operation a valid recovery mechanism.

For 2.0.0 assessment incidents, inspect the original report before blaming the
model's investigation: missing findings may mean its coverage links the already
selected item. Upgrade and retry re-run that phase under the corrected contract;
do not mark the item done or edit the saved report to bypass validation.

After inspecting external changes and the candidate fix, preview:

```bash
python3 loop/run.py reconcile --reason 'Inspected external changes and existing fix' \
  --commit FIX_COMMIT_SHA
```

Apply the reviewed plan using the same arguments plus
`--apply --expect-head CURRENT_HEAD_FROM_PREVIEW`. If recovering the original
rejected review, include `--report PATH` on both commands. The controller must be
stopped. Unexpected scoped edits, a changed HEAD, an unrelated candidate commit,
or an interrupted controller commit require investigation first.

Reconciliation archives the previous checkpoint and recovered report, adopts a
fresh baseline, and prepares checks followed by independent review. It does not
mark the item done, reimplement it first, or start the loop. A later successful
review can attribute an existing commit. Fresh check/review failures go back to
implementation. Use `retry --reason ...` for a routine corrected blocker when
source/history have not drifted; do not use it to bypass reconciliation.

## Select and identify the intended workers and models

With the built-in `hermes` driver, omitting explicit phase selection inherits the
calling profile's default model. A model matching a worker's model does not prove
the intended profile was used. Verify current profiles and model settings, then pin
profile, provider, and model through `loop/run.py agent --phase ...`. Confirm
provider access with `doctor --probe` before long dispatch; CLI flag checks alone
are insufficient. With custom `agent.command` entries, confirm the exact command
array in `loop/config.json` and test the adapter directly before launching. Loop
status and receipts show the requested phase selection. Do not silently replace an
unavailable model.

Keep unrelated untracked files intact. Ignore the project-local controller only
when project policy permits it; do not hide arbitrary files to satisfy a clean
worktree rule. Report any remaining project-policy blocker accurately.
