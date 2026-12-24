# Release verification history

Every entry was observed on the sealed master or an exact temporary sealed copy of
it. Test counts come from `python3 -B -m unittest discover -s tests -q`; Cockpit counts
from `python3 -B -m unittest -v web/test_web.py`; seal status from
`python3 -B run.py doctor`. Dates are Finnish local dates. Test fixtures are
deterministic CLI worker stand-ins over real Git repositories, so a green suite
proves controller behavior, not that a specific model follows the protocol.

## Release 3.1.10 (24.12.2026)

- Added validated, run-scoped graceful controller `pause` and `resume`. The controller
  finishes the active phase, saves its checkpoint, and keeps the same PID, run ID and
  locks alive while paused. STOP takes precedence, including when a checks stage
  returns with an inflight checkpoint. `.runtime/pause.lock` serializes
  pause/resume/stop mutations with controller startup and exit publication.
- Changed the DeepSeek guard from stop/start to owner-scoped graceful pause/resume.
  Guard calls pin `--expect-run-id`, journal intent, reconcile live receipts, and never
  start a replacement or issue `stop --now`. Older installed copies without the new
  commands and flag are reported as unsupported.
- Manual Cockpit pause/resume/stop/restart actions now pin the displayed run ID.
  The CLI accepts `--expect-run-id` on stop as well as pause/resume; run-scoped STOP
  cleanup preserves a replacement run's request and legacy STOP files remain valid.
- Fixed reproduced SteadyLoop Cockpit crash mechanisms: invalid JSON/object and nested
  array payloads and null list rows, malformed config/deploy history and numeric
  identifiers, truthful render errors, project-switch/disappearance cleanup, stale
  drawer and cross-project mutation responses, and manual fetch failures that
  previously became unhandled rejections.
  Added paused/pausing/resuming/error UI states and changed deploy actions to say stop
  where they actually stop the controller.
- `web/deploy.py` now ignores non-object JSONL history rows before they reach server
  `.get()` calls. The optional synthetic Chromium suite is documented in `README.md`
  and skips cleanly when Playwright or Chromium is unavailable.
- Verification on the sealed master (51 files, including `web/test_frontend.py`):
  `python3 -B -m unittest discover -s tests -q` passed **237 tests in 217.242s**;
  `python3 -B -m unittest -q web/test_web.py` passed **38 tests in 20.364s**;
  `python3 -B -m unittest -q web/test_frontend.py` passed **29 tests in 56.155s**.
  The complete pre-commit gate also passed doctor/seal, version, JavaScript and diff
  checks, the CI path/date guard, and responsive UI measurements with exit 0.
  Installation-based tests used writable temporary copies from the sealed master.
  Independent static re-review signed off with no remaining correctness blockers.
  No optional live provider probes or real autonomous project loops were run.

## Release 3.1.9 (23.12.2026)

Web Cockpit-only release: no controller module (`run.py`, `runner.py`, `state.py`,
`protocol.py`, `agents.py`, `workspace.py`, `prompts.md`) changed, so installed
project copies keep working and upgrading is optional.

- Added a GitHub Release update check for the SteadyLoop master.
  `GET /api/update/status` serves the cached result and kicks a background
  refresh when older than 6 hours (never calls GitHub from the 3 s browser poll);
  `POST /api/update/check` forces a refresh with a 30 s minimum unless `force` is
  true; `POST /api/update/apply {"version": "x.y.z"}` starts an update. Requests
  send `User-Agent: SteadyLoop/<version>` and
  `Accept: application/vnd.github+json`, use a 5 s timeout and ETag/If-None-Match
  304 support, fall back to `git ls-remote --tags origin`, and keep the last good
  release when a check fails. Cache lives at
  `~/.local/state/steadyloop-web/update-state.json` (directory 0700, file 0600),
  overridable with `STEADYLOOP_UPDATE_STATE`. Semantic versions compare
  numerically; prereleases and non-matching tags are ignored.
- The updater returns 409 with `blocked_reason` while any discovered project has
  an active controller, or when the working tree is dirty, the master is not a
  git work tree/root, origin is missing, the requested version is wrong or
  already current, or a job is running. It fetches origin tags, checks out the
  exact release tag detached, verifies the tag's `.template-lock.json`, restores
  the canonical seal with `install.seal`, confirms `run.py version --json`
  reports the target with zero modified files, then returns 202 and restarts
  `steadyloop-web.service` detached. Pre-restart failures roll back to the
  recorded previous HEAD and reseal; job state persists in the state file and a
  startup reconciliation marks the restart succeeded or failed.
- Frontend: two-row header. Row 1 keeps the brand/version and sync meta plus
  Refresh, Install repo, Queue item, DeepSeek check and Theme; row 2 pairs
  project tabs (horizontal scroll, phone `<select>`) with the update area. The
  update area shows up-to-date with Finnish checked time and `Check now`, update
  available with a primary `Update to vX.Y.Z` button and current to latest text,
  checking, updating/restarting with a 1.5 s `/api/health` poll up to 60 s before
  reload, and error/pending with tooltip. Project tabs show a subtle `behind`
  chip and title when the copy lags master so the existing Upgrade stays
  visible. Update area wraps cleanly at 360 px and on phones sits below the
  full-width project select.
- CI fix: the custom-directory install endpoint test stubs a fake `hermes` CLI on
  `PATH` so `doctor` passes on GitHub Actions runners without Hermes; verified
  locally with a stripped `PATH` and temporary `HOME`.
- Verification on the sealed master: `python3 -B -m unittest discover -s tests -q`
  passed 232 tests; `python3 -B -m unittest -v web/test_web.py` passed 30 tests;
  `python3 -B run.py doctor` reports `SteadyLoop 3.1.9` with
  `sealed template: 50 files verified`; `run.py version --json` reports release
  3.1.9 with `modified_files: []`.

## Release 3.1.8 (23.12.2026)

Web Cockpit-only release: no controller module (`run.py`, `runner.py`, `state.py`,
`protocol.py`, `agents.py`, `workspace.py`, `prompts.md`) changed, so installed
project copies keep working and upgrading is optional.

- Added a DeepSeek peak pricing check and automatic guard. Peak rates apply
  Monday-Friday 01:00-04:00 and 06:00-10:00 UTC, excluding Chinese public
  holidays shipped as a static year table; evaluation is pure UTC so daylight
  saving never shifts the windows. `GET /api/deepseek/peak` reports `now_ms`,
  `peak`, `next_change_ms`, `guard_enabled` and paused project ids;
  `POST /api/deepseek/guard` persists the on/off toggle in
  `~/.local/state/steadyloop-web/deepseek-guard.json` (directory 0700, atomic
  write), overridable with `STEADYLOOP_DEEPSEEK_GUARD_STATE`.
- A single daemon guard thread ticks every 10 s, sends a graceful `run.py stop`
  five minutes before each peak window, `run.py stop --now` once per peak window
  while a controller is still active, and resumes paused projects after the peak
  with `run.py start --watch` (or plain `start` after a one-shot start). It never
  edits `.runtime` files or project state. The decision is a pure function
  (`deepseek_guard_plan`) covered without subprocesses.
- Frontend: `DeepSeek check` topbar toggle (`aria-pressed`) shows a red peak
  countdown or green off-peak countdown computed client-side from the server
  payload, neutral when disabled; contrast uses the existing theme tokens.
- Also includes the earlier interrupted Cockpit resilience work: TTL caches for
  discovery, git-state, service and build-artifact probes, a 64-slot listen
  backlog with a 15 s handler socket timeout and per-request exception guard,
  plus a 10 s client fetch timeout and render-signature skips in `app.js`.
- Verification on the sealed master: `python3 -B -m unittest discover -s tests -q`
  passed 232 tests; `python3 -B -m unittest -v web/test_web.py` passed 23 tests;
  `python3 -B run.py doctor` reports `SteadyLoop 3.1.8` with
  `sealed template: 50 files verified` and `run.py version --json` lists zero
  modified files.

## Release 3.1.7 (22.12.2026)

Documentation-only alignment and accuracy pass. No controller code, tests, or Web
Cockpit code changed, so installed copies keep working and upgrading is optional.

- Cleaned `AGENTS.md` to remove the last remaining local home-directory paths and
  updated it to reflect the Web Cockpit, deploy pipeline, and standalone test gates.
- Reframed `README.md`, `AGENT_GUIDE.md`, `DESIGN.md`, and the bundled
  `skills/steadyloop/` files neutrally across coding agents (Codex, Claude Code,
  Hermes, OpenClaw, and custom CLI agents via `agent.command` and
  `stdio_adapter.py`) while documenting the built-in `hermes` driver accurately as
  an optional native integration created for SteadyLoop.
- Fixed factual documentation errors caught against code inspection: corrected
  `config set agent.timeout_seconds` key path, clarified that `path_prepend` and
  `env` belong to `policy_data()`, corrected `sqlite_backup.py` path in
  `deploy.json` examples to `<STEADYLOOP_DIR>/web/sqlite_backup.py`, corrected
  the `install` file copy description, and updated the Web Cockpit `Install repo`
  modal description to reflect full setup support.
- Verification on the sealed master: `install.verify_template` and `run.py doctor`
  report `SteadyLoop 3.1.7` with `sealed template: 50 files verified`;
  `python3 -B -m unittest discover -s tests -q` and `web/test_web.py` pass; the
  CI tracked-file guard reports zero personal home paths and zero ISO dates across
  all tracked files (including `AGENTS.md`).

## Release 3.1.6 (22.12.2026)

Documentation-only correction: updated the copyright holder name in `LICENSE`
to `fonexgg`, the current GitHub account.
No controller code, tests, or other docs changed, so installed copies keep working
and upgrading is optional.

- Verification on the sealed master: `python3 -B run.py doctor` reports
  `SteadyLoop 3.1.6` with `sealed template: 50 files verified`;
  `python3 -B -m unittest discover -s tests -q` ran 232 tests with no failures.

## Release 3.1.5 (22.12.2026)

Public-release preparation and Cockpit service-path portability. No controller
behavior changed: `runner.py`, `state.py`, `protocol.py`, `agents.py`, `prompts.md`
and `goal.md` are untouched, so existing verified worktree receipts keep matching
`workspace.policy_signature()`.

- Scrubbed personal host paths and names from every tracked file. `web/server.py`
  resolves the dashboard service list through `_services_json_path()`, which reads
  `STEADYLOOP_SERVICES_JSON` and otherwise falls back to `~/dashboard/services.json`
  only when that file exists; the cache is keyed on the resolved path plus mtime so
  environment changes and tests reload cleanly.
- `web/app.js` points operators at `STEADYLOOP_SERVICES_JSON` and `loop/deploy.json`
  instead of a hardcoded path.
- `tests/live_notifications.py` resolves the Hermes runtime from `HERMES_AGENT_DIR`
  with a home-relative default; `tests/test_v3.py` and `tests/test_v31.py` use
  neutral project, profile and fixture names.
- `web/test_web.py` gained a service-path test and a hermetic environment guard so a
  host dashboard file cannot leak into the suite.
- Added `AGENT_GUIDE.md`, `LICENSE`, `.github/workflows/test.yml`,
  `skills/steadyloop/references/providers-and-models.md` and
  `skills/steadyloop/references/web-cockpit-and-deploy.md`; rewrote `README.md` and
  the bundled `skills/steadyloop/SKILL.md` for release 3.1.5.
- Verification on the sealed master: `python3 -B run.py doctor` reports
  `SteadyLoop 3.1.5` with `sealed template: 50 files verified`;
  `python3 -B -m unittest discover -s tests -q` ran 232 tests in 185.602 seconds
  with no failures; `python3 -B -m unittest -v web/test_web.py` ran 13 tests in
  34.779 seconds, all OK. The tracked-file guard in `.github/workflows/test.yml`
  reports zero ISO dates and no maintainer home paths outside `AGENTS.md`, which
  still carries three maintainer-local lines in its anti-slop block because that
  file could not be rewritten in this pass. One approved `AGENTS.md` edit is needed
  before the guard passes.

## Earlier releases

| Release | Date | Unit tests | Seal |
| --- | --- | --- | --- |
| 3.1.4 | 22.12.2026 | not recorded in this file | 37 files |
| 3.1.3 | 22.12.2026 | not recorded in this file | 37 files |
| 3.1.2 | 22.12.2026 | not recorded in this file | 37 files |
| 3.1.1 | 15.12.2026 | 228 passed | 37 entries verified |
| 3.1.0 | 15.12.2026 | 227 passed | 37 entries verified |
| 3.0.1 | 28.11.2026 | 219 passed | 35 entries verified |
| 3.0.0 | 28.11.2026 | 218 passed | every entry verified, zero mismatches |
| 2.2.0 | 19.11.2026 | 189 passed | master verified |
| 2.1.0 | 19.11.2026 | 188 passed | master verified |
| 2.0.3 | 19.11.2026 | 168 passed in 162.335s | master, zero modified files |
| 2.0.2 | 2.11.2026 | 167 passed in 110.205s | documentation release |
| 2.0.1 | 2.11.2026 | 167 passed in 93.105s | master only |
| 2.0.0 | 2.11.2026 | 148 passed in 112.778s | master only |
| 1.2.4 | 2.11.2026 | 112 passed in 53.294s | master only |
| 1.2.3 | 2.11.2026 | 112 passed in 69.254s | master only |
| 1.2.2 | 2.11.2026 | 111 passed in 98.989s | master only |
| 1.2.1 | 2.11.2026 | 110 passed in 110.959s | master only |
| 1.2.0 | 2.11.2026 | 110 passed in 86.378s | master only |
| 1.1.3 | 2.11.2026 | 109 passed in 85.083s | master only |
| 1.1.2 | 2.11.2026 | 108 passed in 62.055s | master only |
| 1.1.1 | 2.11.2026 | 107 passed in 81.542s | 29-file seal intact |
| 1.1.0 | 2.11.2026 | 107 passed in 54.789s | master only |
| 1.0.0 | 1.11.2026 | 94 passed in 49.066s | first numbered release |
| commissioning | 31.10.2026 | 74 passed | initial release |

## Release 3.1.4 (22.12.2026)

Cockpit frontend fixes, service control and release coverage for every repo, and an
in-UI repo installer. Controller code (`runner.py`, `state.py`, `protocol.py`,
`agents.py`, `prompts.md`, `goal.md`) is unchanged; existing verified worktree
receipts keep matching `workspace.policy_signature()`.

- `web/server.py`: direct `POST /api/projects/<id>/service` (systemd-user,
  systemd-system via `sudo -n`, docker), `source=service` logs via journald JSON or
  `docker logs --timestamps` rendered in Finnish stamps, docker service matching
  with `actions_supported`, monorepo and binary build-artifact detection, exact
  deploy-history commit drift (`rev-list --count <sha>..HEAD`), shared-mode checkout
  dirt shared between `/state` and `/deploy`, `worktree_ahead` counted from live
  `origin_head..HEAD`, `POST /api/projects/<id>/upgrade` with SQLite backup,
  `reconcile_preview` and `reconcile_apply`, `workspace create`, `doctor`, pre-3.0
  `add` flag probing, `GET /api/install/repos`, `POST /api/install`, and non-`loop`
  installation discovery.
- `web/deploy.py`: stale-base receipt acceptance after origin fast-forwards along
  verified worker history, broader asset reference regex, self-signed TLS support for
  LAN and loopback health checks, automatic snapshot rollback plus restart when
  restart or health fails without migrations, and `build_artifact_paths`.
- `web/sqlite_backup.py`: Finnish backup filename stamp and no doubled prefix.
- `web/app.js`, `web/index.html`, `web/app.css`: install modal, upgrade button,
  reconcile preview and apply, doctor drawer, service restart controls, deploy drawer
  state preservation, drawer-alert error routing, focus trap, contrast tokens, logs
  paging, tab overflow cue, polling race guards, and click-through links for
  revisions, event items and discovery slices.
- `web/test_web.py`: coverage for install, service control and logs, upgrade, stale
  base receipt, worktree ahead, shared-mode preflight and rollback, and ISO-free
  payloads and backup names.

## Release 3.1.3 (22.12.2026)

Scoped `workspace.policy_signature()` to verification-relevant inputs, added the
Cockpit sync preflight, and made `web/sqlite_backup.py` a standalone tool with
`--db`, `--out-dir`, `--tag` and `--keep`.

## Release 3.1.2 (22.12.2026)

Ship-to-live deploy pipeline (`web/deploy.py` and the Cockpit drawer), fast-forward
tolerance for non-colliding benign untracked files, and server-side pagination with
deep log paging.

## Release 3.1.1 (15.12.2026)

Patch release preventing single-character transcription slips on random hex `run_id`
tokens from halting unattended loops as unrecoverable identity conflicts.

- `runner.py`: shortened the worker `run_id` token from 32 to 10 hex characters.
- `protocol.py`: when `phase` and `item_id` match the active worker and `run_id` is
  within edit distance 2 of an 8-character-or-longer expected token, raise a
  repairable `ValueError` (`report_format`) so the report-only repair turn corrects
  the typo in-session; foreign `run_id`, `phase` or `item_id` values still raise
  unrecoverable `ReportConflict`.
- `tests/test_v31.py`: added
  `test_run_id_minor_typo_is_repairable_while_foreign_id_remains_conflict`.

## Release 3.1.0 (15.12.2026)

Hermes reliability, paired problem plus improvement discovery rounds, and a complete
persistent ledger, resolving the recurring timeout, zombie-worker and infinite-loop
failure modes seen in installed loops.

- `protocol.py`: exempted `discover` from the failed-coverage scope agreement check
  and current-scope demotion lock, eliminating the unrecoverable `discover`
  clarification deadlock; raised the finding and subtask `title` cap from 180 to 300
  characters. Replaying saved `discover` rejection artifacts confirmed that all 11
  formerly rejected initial reports parse cleanly on the first pass.
- `agents.py`, `runner.py`: live Hermes session id capture from worker stderr and
  gateway `session.interrupt` cancellation on `SIGTERM`, timeout, inactivity timeout
  or `stop --now`, so timed-out workers cannot keep editing files server-side;
  `tool_result` progress output and throttled streaming heartbeats; default
  `inactivity_timeout_seconds` raised from 300 to 900; `--max-turns`, `--timeout`
  and `--inactivity-timeout` on `run.py agent` with base-timeout inheritance for
  `escalation_agent`.
- `runner.py`, `prompts.md`: tracked `resolved_failures` and escalated repeated
  `resolved` verdicts on an already-failing HEAD directly to `implement`; halted
  after three consecutive `discover` failures instead of looping; implemented paired
  `discovery_round` (`{"problems": 1, "ideas": 1}` in the template) running `round`
  mode with ranked per-round caps and ideation filtering across all discovery modes.
- `state.py`, `install.py`, `runner.py`, `ledger.md`: complete unclipped `ledger.md`
  generation, read-only `run.py ledger`, `completed_ledger` context injection into
  `discover` and `assess`, 20-commit `repo_map` history, and cross-kind exact-key
  re-file prevention against `done` and `dismissed` items.
- `tests/test_v31.py`: eight new regression tests.

## Release 3.0.1 (28.11.2026)

Patch release fixing detached-daemon quarantine baseline mode restoration and
eliminating redundant full-workspace test runs inside worker phases.

- `runner.py`: `_save_patch_and_revert()` restores each checked-out file's exact
  baseline permission mode after `git checkout HEAD --`, preventing the detached
  controller's `os.umask(0o077)` from turning clean reverts into `mode:sha256`
  snapshot mismatches that falsely halted quarantine on `implement` timeouts.
- `prompts.md`: `assess` stays a fast read-only triage pass, `implement` runs only
  targeted tests, and `verify` relies on controller-supplied checks plus focused
  inspection.
- `tests/test_v3.py`: added `test_quarantine_succeeds_under_detached_umask_077`.

## Release 3.0.0 (28.11.2026)

Major autonomy, reliability, ideation and efficiency release. SQLite schema advances
to version 4 with automatic read-only-clean migration from versions 0 through 3.

- `protocol.py`: eliminated the unsatisfiable adjacent-unknown clarification deadlock
  by allowing `finding_key: null` to clear invalid links on non-failed coverage
  entries while preserving failed-link and blocker invariants; normalized empty or
  null `finding_key` on non-failed entries and `blocks_current` during `discover`;
  raised text caps (`summary` <= 8000, `evidence` and `detail` <= 4000, up to 12
  findings, 128 KiB envelope); made `coverage` optional on `implement` and
  `discover`; replaced `propose` with `defer` and added `decompose` (`subtasks`
  2..6), `plan_hint`, `learnings`, `impact`, `effort`, `non_goals`,
  `areas_inspected` and `remaining_blindspots`.
- `agents.py`: unambiguous JSON envelope extraction from fenced or prose-wrapped
  output; `stream-json` telemetry (`tool_calls`, compact targets, `LOOP_TELEMETRY`);
  distinct exit codes for `AGENT_BUDGET` (68) and `AGENT_TRANSIENT` (75); `probe()`
  for `doctor --probe`.
- `state.py`: schema 4 (`impact`, `effort`, `depends_on`, `blocker_kind`,
  `quarantine_ref`, `created_head`, `plan_hint` columns and the `project_notes`,
  `discovery_coverage` and `phase_metrics` tables) with zero write locks on clean
  schema-4 opens; buffered `write_log()`; glob and relative-path `excluded_names`;
  annotated path parsing in `in_scope()`; `effective_env()`; canonical
  `policy_data()`; multi-module `discovery_slices()`; `DISCOVERY_LENSES`;
  dependency-aware value-ranked `Store.next_item()`.
- `runner.py`, `lifecycle.py`, `workspace.py`: per-item quarantine
  (`quarantine_policy: auto|always|never`), stuck discovery recovery, verify stall
  signatures, oscillation detection, `max_attempts`, clean-slate reset,
  `escalation_agent`, `assess_mode: smart`, controller-compiled context packets,
  `fast_checks` with `fail_fast_checks`, dual inactivity and wall-clock timeouts,
  transient exponential backoff, external-commit auto-detection, `workspace_sync`
  startup guard, and the `abandon`, `config show|set`, `metrics`, `doctor --probe`
  and `agent --phase escalation` commands.
- Tests: `tests/test_v3.py` added 29 unit and integration regressions.

## Release 2.2.0 (19.11.2026)

Removed the manual `proposed` approval gate so SteadyLoop runs autonomously while
preserving read-only assessment, executable checks, fresh independent review and all
source, policy, Git and lock guards. SQLite schema stays at version 3.

- `runner.py`: removed `propose_item()` and every approval-gate branch. Every
  demonstrated defect or requested improvement proceeds to implementation, checks,
  review and commit; cosmetic candidates are dismissed; uncertain assessments are
  deferred without blocking other work.
- `state.py`: `Store.next_item()` picks `ready`, `candidate` and legacy `proposed`
  rows so upgraded copies drain old proposals automatically.
- `prompts.md`, `ideas.md`, `DESIGN.md`, `README.md` and the bundled skill were
  updated to drop approval-gate instructions and the approval watcher.

## Release 2.1.0 (19.11.2026)

Architectural hardening release for state-machine deadlocks, external-commit and
worktree guard leaks, snapshot and SQLite scaling, transport resilience and module
coupling. `state.py` joined `install.CODE` so stopped copies receive it.

- Modularization: configuration, stat-cached snapshots, locks, the SQLite ledger and
  board rendering moved into `state.py`, removing the `workspace -> runner` circular
  import.
- Checkpoint guards: `dismiss`, `defer` and `duplicate` can abandon a stopped
  checkpoint once preserved edits are reverted; `adopt_external()` refuses in-scope
  commits during an active writable `implement`; `reconcile()` persists `source` and
  `dirty`.
- Isolated worktrees: failed or pending combined-tree verification blocks other work;
  `workspace status` and `sync` survive a detached HEAD or a different origin branch;
  added `workspace remove`.
- Snapshot, store and lifecycle: gitignored untracked paths are skipped in snapshots;
  racy-safe SHA-256 cache; read-only clean schema-3 opens; `search` and `show` close
  connections; `agents.local_stamp(0)` renders empty.
- Protocol and transport: exact string length bounds in error messages; worker
  prompts sliced to the active phase; 8 MiB event budget and stray stdout tolerance
  in `agents.hermes_result()`.
- Tests: `tests/test_hardening.py` added 20 regressions.

## Release 2.0.3 (19.11.2026)

An unaccepted finding is filed as an immediately workable candidate instead of a
proposal that waited for confirmation.

- `Store.add` no longer accepts `proposed`; the `proposed` early-return dedupe path
  is gone and no approval event is written for a filed finding.
- Findings from a rejected review report are retained with the evidence prefix
  `Unaccepted review <run_id>; queued for triage.` and become candidates.
- No prompt, protocol, configuration or check behavior changed. The bundled skill
  states the current contract.

## Release 2.0.2 (2.11.2026)

Documentation-only release making supervision part of every background launch. No
controller code or project installation changed.

- Launch instructions require `background=true`, `notify=true` and
  `persist_on_release=true` on a run-specific exit waiter in the originating main
  conversation, and require the returned session ID and enabled notification and
  persistence flags before promising monitoring.
- Flags and lifecycle semantics were checked against the installed Hermes terminal
  schema, background launcher and process-registry cleanup behavior.

## Release 2.0.1 (2.11.2026)

Repaired assessment references and report clarification after two 2.0.0 incidents.

- Saved original assessments were read through read-only SQLite connections. Both
  referenced their existing item instead of re-filing it as a finding; the old
  validator rejected that relationship. The corrected validator accepts the unchanged
  report.
- Semantic clarification returns small metadata patches. Tests verify that
  observations survive, dangling links can be corrected, blockers can be
  acknowledged, and current failures or unknowns cannot become passing verification.
- A Unicode regression failed before correcting JSON serialization; its unit and
  installed native-adapter checks now preserve valid reports within the byte limit.
- Exit and approval subscriptions gained separate commands and bundled skill
  instructions.

## Release 2.0.0 (2.11.2026)

Redesigned admission, review, external-work handling and completion records.
Maintenance was limited to the master and isolated fixtures.

- Baseline: 112 tests passed before the changes. Eight initial redesign regressions
  failed against the old controller, demonstrating the admission, duplicate-review,
  external-fix, external-commit, provenance and idle defects.
- The suite exercises real Git repositories and subprocesses with deterministic
  Hermes fixtures: separate assessment, risk escalation, preserved checkpoints,
  external fixes, disjoint and overlapping commits, bounded idle behavior, worktree
  creation and merge crashes, operator-edit preservation, event cursors, report
  semantics, read-only queue lookup and schema migration interruptions.
- Legacy normalization is serialized so it cannot overwrite concurrent progress;
  table rebuilds roll back on interruption. Existing completion evidence is never
  invented during migration.
- No live provider request was run for this release. Fixture success verifies
  controller behavior, not model judgment.

## Release 1.2.4 (2.11.2026)

Findings stopped being filed as ideas. The release that added adjacent-finding
reports had produced fifty defect reports queued as `idea`, and selection orders
problems ahead of ideas at equal priority.

- `prompts.md` no longer sends speculative cleanup to proposed ideas. Polish without
  a demonstrated defect is a low-priority `problem`.
- The adjacent-finding rule names `kind: "problem"` explicitly.

## Release 1.2.3 (2.11.2026)

The verify prompt now defines what a coverage result means, after a worker recorded
the item's own blocking defect as an adjacent gap and deadlocked the report repair.

- `prompts.md` states that `result` describes the review, not the code: a defect
  that was found and demonstrated is `checked` plus a `blocks_current: true` finding
  with verdict `fail`, while `gap` means the area was not verified.
- The report-repair instruction in `runner.py` carries the same distinction, and a
  test pins both sentences.

## Release 1.2.2 (2.11.2026)

Time columns in an upgraded copy are rebuilt as INTEGER, so stored epochs are not
coerced back into text by column affinity.

- `_retime_columns` rewrites `items`, `completions` and `runs` from their stored DDL
  with the time columns typed INTEGER and copies rows with an explicit CAST. Column
  substitution is asserted per column.
- `PRAGMA user_version` moves to 2; versions 0, 1 and 2 are accepted.
- The regression test builds a legacy database with TEXT time columns and digit
  stamps, then asserts every time column is `integer` after a store open.

## Release 1.2.1 (2.11.2026)

Fixed the legacy-stamp conversion crashing on tables whose primary key shadows
`rowid`.

- `_normalize_stamps` selected `rowid` without an alias; on `items` (INTEGER PRIMARY
  KEY named `id`) SQLite reports that column as `id`, so `row["rowid"]` raised
  `IndexError` on an upgraded copy that still held text stamps. The query now selects
  `rowid AS rid` and updates by `rid`.
- The regression test seeds text stamps in `items`, `completions` and `runs`.

## Release 1.2.0 (2.11.2026)

Timestamps are no longer stored or displayed in ISO form anywhere in the controller.

- `now()` returns epoch milliseconds; `items.created/updated`, `completions.stamp`,
  `runs.started/finished` and every checkpoint stamp hold integers.
- `Store._normalize_stamps()` converts legacy text stamps to epoch integers on open,
  including the `current`, `last_audit`, `last_reconciliation` and `halted` payloads.
- One renderer, `agents.local_stamp`, produces local `d.m.yyyy HH:MM[:SS]`.
- `tests/test_portable.py` asserts epoch round-tripping, Finnish rendering with no
  `T` or `-`, empty output for invalid input, and legacy text conversion on open.

## Release 1.1.3 (2.11.2026)

Rendered views show local Finnish time instead of a bare ISO date, and the
`changelog.md` date column uses it.

## Release 1.1.2 (2.11.2026)

Added an explicit provider pin to phase agents.

- `agent` accepts `--provider`; `agents.py` passes it to Hermes ahead of `--model`;
  configuration validation accepts `provider` on the base agent and each phase agent;
  `status` reports it.
- Tests cover provider ordering on the built command line and end-to-end propagation
  through a phase pin; `tests/fixture_cli.py` asserts the value.
- Every pin in the release was probed with a live CLI call returning `PROBE_OK`.

## Release 1.1.1 (2.11.2026)

Documentation-only correction of phase model-pinning guidance.

- A `provider/model` pin without a matching `--provider` is routed by its prefix and
  can fail every dispatch while the same name works interactively in the profile.
  Observed: the same model name returned HTTP 400 with no provider and returned OK
  with `--provider` set.
- Each recorded pin was exercised with a live CLI call returning `PROBE_OK`.

## Release 1.1.0 (2.11.2026)

Verified recovery of adjacent review gaps, preservation of rejected evidence,
explicit reconciliation of external commits and per-phase profile and model pinning.

- 107 tests passed. Regressions were observed failing before correction for opaque
  identity errors, clarification that dropped findings, and HEAD drift between
  invocations.
- `tests/live_transport.py` with `--exercise-clarification`: PASS. The real worker
  returned the deliberate adjacent gap, resumed its exact session and returned the
  expected report with only the finding link added.
- The same live clarification probe with a second profile: PASS. These were isolated
  transport probes, not application audits or fixes.
- Reviewer and planner probes exposed missing provider credentials; the errors were
  categorized as `agent_failure` and retained with their responses. No credentials
  were changed to conceal them.
- A stopped project copy was upgraded to 1.1.0 after its goal, configuration, boards,
  database bytes, application HEAD, diff and untracked work were compared. A
  consistent SQLite backup was created before reconciliation. The rejected review was
  recovered from its identified session, and reconciliation archived the old
  checkpoint, refreshed the baseline, recorded the existing candidate fix and restored
  the adjacent finding as a candidate. No historical pass was accepted.

## Release 1.0.0 (1.11.2026)

The first numbered release adds `VERSION`, local version commands, release labels in
install, start, doctor and status output, and a release in the install receipt.

- 94 tests passed. New coverage exercises version queries before configuration,
  release metadata, legacy upgrades preserving editable files and database bytes,
  refusal to overwrite an untracked version file, interrupted upgrades between
  releases, and invalid release rejection before background launch.
- Missing version support and missing receipt metadata were reproduced with failing
  tests before implementation.

## Original commissioning (31.10.2026)

Verified on 31.10.2026 using isolated disposable projects. No live application was
used as a test target.

### Automated checks

`python3 -B -m unittest discover -s tests -q`: 74 tests passed in the final source
run. The suite covers phase transitions, rejected reports and false passes,
failure-driven reimplementation, unchanged-source verification, interruption
recovery, Git commit reconciliation, unrelated staged work, stop and start, workspace
locks, concurrent queueing, installation and partial upgrade recovery, template
integrity, and record limits.

Regressions were observed failing before correction for idle restart, acceptance
replacement, proposal promotion, queueing during a run, graceful stop between checks,
inherited native locks, controller scope overlap, incomplete integrity records,
timestamp-sensitive stall detection, worker cleanup after adapter exit, inherited
Hermes job context, and Git pattern interpretation of literal filenames.

### Real Hermes behavior

- Transport: the installed Hermes CLI and configured provider returned the exact
  requested structured report in an echo probe, not a coding test.
- Repair: a deliberately incorrect calculation failed five of six independent checks.
  Hermes repaired it, controller checks passed, a fresh session reviewed it, the
  controller committed it, and another fresh session completed discovery. The final
  independent test run passed and the item was `done` with no halted checkpoint.
- Background startup: a real calling session loaded `skill_view("steadyloop")`, ran
  `python3 loop/run.py start --watch`, inspected status and the PID, then exited. The
  controller remained alive, and the harness stopped it and observed its readiness
  receipt disappear.
- Skill discovery: the active runtime resolved Hermes home, its catalog contained
  `steadyloop`, `skill_view` loaded the instructions, and its system-prompt index
  included the skill.

## Background handoff regression (1.11.2026)

A reported project launch succeeded but the calling agent repeated status and log
polling before returning.

- The installed skill, bundled skill, README and startup response now define the
  confirmed readiness receipt as the handoff. `start` checks the controller process,
  lock and startup identity; the caller reports the receipt and ends its turn.
- Verification: 75 tests passed in 19.116s, including the paused-during-startup
  regression.
- `python3 -B tests/live_background.py`: PASS using the request "Use SteadyLoop on
  this project. Set it up, keep fixing and verifying problems within scope, and run
  it in the background." The real launcher loaded the installed skill, launched once,
  and made zero follow-up tool calls. The harness verified the controller survived the
  launcher's exit while its discovery worker was pending, then stopped it cleanly. The
  child worker was a deterministic lifetime fixture.

## Remaining architectural limits

Documented in DESIGN.md: meaningful check selection, model blind spots, permissions
outside the configured source, explicit resume after a machine restart, same-user
access to the master, and Hermes session-history retention. No claim is made that
every possible defect is covered.
