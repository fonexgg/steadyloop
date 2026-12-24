# SteadyLoop architecture

SteadyLoop 3.1 builds a self-healing, gap-finding, ideating autonomous engineering
loop on top of controller-owned state transitions, cryptographic integrity guards,
a central Web Cockpit, and a declarative ship-to-live release pipeline. Fresh CLI
workers supply observations, designs and patches; the controller owns scheduling,
verification gates, quarantine and commits. A model verdict never substitutes for
configured checks.

## State and ownership

SQLite (schema 4) is authoritative. Markdown boards (`problems.md`, `ideas.md`,
`changelog.md`, `ledger.md`) are generated views. `state.py` owns configuration,
racy-safe stat-cached snapshots (supporting glob and relative-path `excluded_names`
plus untracked `.gitignore` skips), locks, SQLite state, project memory
(`project_notes`), discovery coverage (`discovery_coverage`), and phase telemetry
(`phase_metrics`). `runner.py` owns phase orchestration, mechanical diff guards,
quarantine, and CLI dispatch. `workspace.py` owns isolated Git worktrees,
benign-untracked fast-forward checks, and verification-policy matching. Clean
schema-4 opens perform read-only checks without taking write locks. Items retain
their original acceptance, origin, impact/effort, dependency chain (`depends_on`),
plan hints, blocker/quarantine metadata, latest assessment, disposition, parent,
and completion receipt.

Controller integrity separates live tamper detection (`protected()`, hashing raw
`config.json`, `goal.md`, and controller code during a worker run) from cross-run
verification policy (`workspace.policy_signature()`, hashing only verification-
relevant files `runner.py`, `state.py`, `protocol.py`, `agents.py`, `prompts.md`,
`goal.md`, and canonical `config.policy_data()` while excluding operational knobs
such as timeouts, `max_turns`, `idle_seconds`, `quarantine_policy`,
`discovery_round`, and `ideation` caps, as well as non-policy files like `VERSION`
or `workspace.py`).

## Worker transports

Workers run as fresh subprocesses per phase:

- **Generic CLI command (`agent.command` / `stdio_adapter.py`).** Any CLI coding
  agent or wrapper script receives the phase prompt on `stdin` plus identity and
  output paths in environment variables (`LOOP_REPORT`, `LOOP_SCHEMA`, `LOOP_PHASE`,
  `LOOP_RUN_ID`, `LOOP_ITEM_ID`, `LOOP_CLARIFICATION`) and writes one JSON report
  object to `$LOOP_REPORT`. `stdio_adapter.py` adapts CLIs that print one JSON
  object to `stdout`.
- **Built-in Hermes driver (`driver: "hermes"` in `agents.py`).** An optional
  native driver integration created for SteadyLoop, adding per-phase profile,
  provider, model, reasoning and `max_turns` flags, streaming tool telemetry,
  gateway `session.interrupt` cancellation on timeout or `stop --now`, read-only
  `--resume` report repair, and `doctor --probe`.

## Fault isolation, adaptive repair, and protocol ergonomics

Failures are classified into three tiers:
- Global halts: Git history corruption, overlapping dirty trees, policy/source
  tampering, permanent auth/model failures, or lock errors stop the controller.
- Transient provider errors (HTTP 429/5xx, stream resets, exit 75): retried with
  bounded exponential backoff before halting.
- Item/discover-scoped faults (stalls, oscillation, `max_attempts`, timeouts,
  `budget_exhausted` exit 68, worker `blocked`, exhausted report repair): under
  `quarantine_policy: auto` (active when another item is queued or `--watch` is
  set) or `always`, the controller saves the item's scoped diff to
  `.runtime/quarantine/<label>-<cycle>.patch`, restores controller-modified
  files cleanly to `baseline` in Git repos, marks only that item `blocked` with
  `blocker_kind` and `quarantine_ref`, records a pitfall note in project memory,
  and advances to the next ready item. Failed `discover` passes record failure
  in `discovery_coverage` and clear `current` so ready items are never starved,
  halting cleanly after 3 consecutive failures.

Verify stall signatures hash `(failed_current_targets, blocking_keys,
checked_source_digest)` so varying summary prose cannot create infinite loops
while genuine source changes on a reused key are never falsely counted as
stalls. Revisiting an earlier failed source digest triggers oscillation
detection. After `clean_slate_after_attempt` failed attempts in a Git repo, the
controller archives the failed diff to `.runtime/attempts/`, resets scoped edits
back to `baseline`, and routes the next attempt to `escalation_agent` when
configured.

Phase schemas match each phase's job: `coverage` is strictly required on
`assess` and `verify` and optional on `implement` and `discover`. Generous text
caps (`summary` <= 8000, `evidence`/`detail` <= 4000, title <= 300, up to 12
findings, 128 KiB total envelope), benign normalization of empty/null
`finding_key` on non-failed rows, `finding_key: null` clearing in clarification
patches, short 10-hex `run_id` typo tolerance (edit distance <= 2 routed to
report-only repair), and unambiguous JSON envelope extraction in `agents.py`
eliminate mechanical report rejections without weakening identity, duplicate-key,
or anti-fabrication guards.

## Paired discovery rounds, ideation, decomposition, and project memory

Discovery partitions multi-module scopes into bounded `discovery_slices` and
supports paired rounds (`discovery_round: {"problems": 1, "ideas": 1}`) as well
as `bug_hunt`, `gap_analysis`, and `ideate` rotation, recording per-slice status
in `discovery_coverage`. Ideation enforces `ideation.enabled`,
`ideation.min_impact`, `ideation.max_open_ideas`, and the Anti-Slop Idea
Contract. A complete `completed_ledger` context packet and cross-kind exact-key
re-file block prevent rediscovering work already recorded in `ledger.md`.

`assess` may return `decompose` with 2..6 ordered subtasks when an idea or
multi-subsystem fix is too large for one clean commit. Subtasks chain via
`depends_on`, execute sequentially under the value-ranked scheduler, and
automatically schedule final end-to-end verification of the parent once all
subtasks complete. Fresh same-HEAD low-risk defects from discovery can fast-path
past redundant cold `assess` under `assess_mode: smart`. Repeated `assess`
claims of `resolved` on an already-failing HEAD escalate directly to `implement`.

Bounded `project_notes` (up to 60 entries) retains verified worker `learnings`,
controller-observed hotspots, out-of-scope boundaries, quarantined pitfalls, and
dismissed directions, injected alongside a HEAD-cached `repo_map` into fresh
workers. `verify` receives pre-computed `diff_stat`, bounded `diff_patch`, and
deterministic `mechanical_guards` (flagging added skips, removed assertions,
lint suppressions, and empty error handlers). External operator commits whose
subjects cite open item labels automatically schedule fresh verification.

Findings enter as candidates. A fresh read-only assessment examines current source,
the requirement, practical consequence and related items. It chooses implementation,
verification of existing behavior, dismissal, or a duplicate link. Assessment uses
the verifier's agent selection unless pinned separately. Out-of-scope non-blocking
findings are logged as `out_of_scope` events instead of aborting a valid review or
discovery pass. Workers cannot reopen previously dismissed or duplicate items;
reopening a `done` item on fresh regression evidence clears stale resolution
metadata.

There is no manual approval gate: all demonstrated defects and requested work
proceed directly to implementation, configured checks, and fresh review regardless
of risk level or kind. Cosmetic maintenance and invalid claims are dismissed
automatically; uncertain or unclarified assessments are deferred without blocking
other work. Explicit operator requests cannot be automatically dismissed or merged.
Duplicate disposition requires an open canonical item: a historical done target
could be a regression. Exact keys prevent repeated inserts.

Blocking review findings stay in the current item's retry evidence. Adjacent
findings receive candidate assessment. Patch hygiene belongs in the current review.

## Transitions

```mermaid
flowchart TD
    Q[Candidate or queued request] --> A[Read-only assessment]
    A -->|Evidenced work| I[Implement]
    A -->|Already satisfies acceptance| T[Registered checks]
    A -->|Invalid, duplicate, or deferred| D[Recorded disposition]
    I --> T
    T -->|Pass| V[Fresh review]
    T -->|Failure| I
    V -->|Current failure| I
    V -->|Pass on unchanged source| C[Commit and completion receipt]
    C --> Q
```

Failed external-fix verification (`resolve`/`sync`) returns to normal repair.
Scope, project instructions and immutable acceptance constrain all work.

Coverage separates scope (`current`/`adjacent`) from result
(`pass`/`fail`/`unknown`/`not_applicable`). Failures link their findings; every
blocking finding has a failed current outcome. Current uncertainty prohibits
passing; adjacent uncertainty does not prohibit an otherwise supported current
pass. Current coverage may link the selected item's issue key or label instead of
re-filing its defect in findings. Adjacent failures still need explicit findings.

Report repair (when supported by the active driver, such as the built-in Hermes
driver's `--resume`) resumes the same worker session with tools forbidden.
Identified reviews receive a small patch schema; the controller reconstructs the
complete report from its preserved original. Finding content, evidence, assessment
and observed coverage stay immutable. Scope may only promote adjacent to current,
declared blockers cannot be erased, and valid links cannot be reassigned.
After bounded clarification attempts, an inconsistent assessment can be deferred
without blocking other eligible work. Identity conflicts remain fatal. Rejections
retain bounded artifacts under `.runtime/rejections/`.

## External work

Every selected item is assessed against the current tree before implementation.
External fixes go through checks and fresh review without redundant implementation.
Commit titles are attribution clues, never proof. `sync` and `resolve` schedule
verification through supported queue operations.

In a shared checkout, disjoint forward commits can be adopted between phases or
during workers. Changed paths must not overlap recorded worker/uncommitted paths.
In-scope commits landing during an active writable implementation phase are never
silently adopted; an external commit before any implementation edit returns the
item to assessment rather than skipping implementation. Unexplained read-only
edits, rewritten history and policy drift remain blockers. Snapshots skip untracked
`.gitignore`-matched paths in Git repositories so generated build artifacts align
with `git add`. Adoption refreshes the baseline and discards old checks/review.

Two same-user writers editing the same uncommitted file cannot be reliably
attributed by hashes. Shared mode is cooperative protection, not a sandbox. Use an
isolated worktree for concurrent operator and worker editing.

## One reusable isolated checkout

`workspace create` records ownership and creates one branch and checkout beside
the original repository. It preserves operator edits and copies no untracked
data, dependencies or credentials. Configure checks for this checkout; shared
services and databases still require project-specific isolation.

Between items, committed operator changes on the target branch merge into the
worker branch (or advance `base` without invalidating receipts when origin merely
fast-forwarded along verified worker history). Verification is invalidated before
merging divergent operator commits. A combined-tree verification item
(`pending_review`) gates all subsequent work and discovery in the isolated checkout
and must pass checks and fresh review before integration. Conflicts remain in the
isolated tree for inspection; the controller never resets, stashes, aborts or
cleans operator work.

`workspace integrate --expect-head SHA` requires a stopped controller (or clean
`discover` checkpoint), clean worker tree, no tracked or colliding untracked files
in origin (`clean_for_fast_forward`), the expected operator branch/HEAD, current
source and verification-policy proof, and no pending combined review. It
fast-forwards the operator checkout to the verified branch. `workspace remove`
cleanly tears down a clean isolated checkout and returns the controller to the
operator repository (refusing unintegrated commits unless `--force` is supplied).

## Central Web Cockpit and release pipeline

`web/server.py` and `web/deploy.py` provide one standard-library web interface
across every installed project:

- Read-only SQLite and Git telemetry with server-side pagination and search across
  items, ledger, dispositions, events, discovery coverage, commits, and logs
  (worker, controller, deploy, and matched systemd/Docker service logs).
- Lifecycle controls (`start`, `start --watch`, `pause`, `resume`, `stop`, `stop --now`,
  graceful restart, `retry`, `abandon`, `reconcile` preview/apply, `workspace` create/sync/
  integrate, `doctor`, in-UI upgrades with SQLite backup, and an `Install repo`
  wizard).
- Declarative ship-to-live releases (`loop/deploy.json`): validates receipts before
  mutating anything, runs pre-checks, detects migration diffs and executes online
  SQLite backups (`web/sqlite_backup.py`), integrates or fast-forwards verified
  commits, snapshots rollback paths, builds (restoring snapshots on build failure),
  restarts the live service, and verifies health, schema version, and hashed web
  assets (rolling back snapshots + restart when health fails on non-migration
  releases).

## Idle and completion watching

Ready work and candidates precede discovery. A complete topic rotation without new
verified source changes records the audited tree. Watch mode checks for changes at
the configured interval without repeatedly invoking models on an unchanged tree.

`wait --run-id` monitors a detached controller run without consuming model calls
and exits with `0` on clean terminal states or `2` on `blocked`, `error`, or
`lost`. Any calling agent or terminal supervisor can register `wait --run-id` as
its completion watcher; detachment alone cannot guarantee notifications across host
outages.

## Graceful controller pause

`pause` writes a validated `.runtime/PAUSE` request containing `run_id`,
`requested_ms` and an `owner`. It is only a request until the controller finishes the
current `_advance()` stage. At that boundary the controller re-saves `meta.current`,
requires no `inflight` worker, records `pause_state: paused` in `active.json`, and
waits without calling another stage. The PID, run ID, SQLite run row and workspace
locks remain alive; `wait --run-id` remains pending and a second start is refused.

Removing the matching request is `resume`. The controller marks itself running and
continues the same run, never a replacement process. Pause time is excluded from
watch-idle deadlines, and completion/limit returns are delayed until after resume.
STOP retains precedence in every state, including an already-paused controller.
Startup discards valid stale requests, while malformed requests fail closed for
inspection. A process crash while paused leaves a clean checkpoint but cannot resume
the same PID, so the guard marks the old marker stale instead of starting another run.

The DeepSeek guard owns requests marked `owner: deepseek-guard`. It journals intent
before CLI invocation and reconciles it with the live receipt on the next tick. It
resumes only a matching active run and owner off-peak. Guard CLI calls carry
`--expect-run-id` and lifecycle revalidates that identity immediately before changing
`PAUSE`, so a replacement run is refused rather than deliberately paused or resumed.
`.runtime/pause.lock` serializes those mutations with `active.json` publication at
startup and removal at exit, closing the controller-handoff race. Manual Cockpit
lifecycle actions use the same identity pin. `stop` also accepts `--expect-run-id`
and writes `run_id` into STOP; the controller honors only its matching run, and exit
cleanup cannot erase a replacement run's STOP. Startup explicitly clears stale STOP
state before publishing a new run. Legacy STOP files without `run_id` remain valid.
Manual pauses, legacy entries, run-ID mismatches and inactive controllers are never
resumed, and the guard never issues `stop --now` or `start`. Older project copies
without `pause`/`resume` are reported as unsupported rather than using the old
stop/start behavior.

## Counterexamples and protections

| New risk | Protection |
| --- | --- |
| Triage dismisses uncertainty | Uncertain findings defer; explicit requests need an operator decision |
| Duplicate suppression hides a regression | Closed targets need current verification; cross-kind exact-key re-file blocked |
| Rejected cosmetics sustain discovery | Count completed topics; reset only for verified source changes |
| External commit invalidates review | Disjoint forward changes only; discard old checks and review |
| Worker branch is mistaken for delivered work | Separate completion and explicit integration / deploy gate |
| Merge succeeds before a crash | Invalidate proof and persist intent before Git; reverify |
| Integration succeeds before a crash | Persist expected source/target; recover idempotently |
| Upgrade fabricates historical correctness | Preserve rows and disclose missing provenance |
| State inspection overwrites concurrent progress | Serialize legacy normalization; read-only show/search/ledger never migrate |
| Worker commits directly during implement | In-scope HEAD drift during writable implement halts instead of adopting |
| Failed combined-tree verification skipped | `pending_review` blocks other work and discovery until resolved |
| Stuck blocked checkpoint with preserved edits | `dismiss`/`defer`/`duplicate` abandons the stopped checkpoint once edits are reverted |
| Legacy table rebuild crashes after creating replacement | Rebuild inside a transaction; preserve the original on interruption |

## Limits

Triage and review may share model blind spots. Tests cover only what they exercise.
Scope fingerprints and Git guards do not prevent arbitrary same-user filesystem or
network effects. Infrastructure failures, conflicting edits, unavailable verification
and real authorization decisions can still require intervention. These limitations
remain visible rather than being counted as progress.
