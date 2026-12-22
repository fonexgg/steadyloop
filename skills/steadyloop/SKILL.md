---
name: steadyloop
description: "Use when operating SteadyLoop continuous coding loops: install, configure, edit workers/models, run, inspect, recover, deploy."
---

# SteadyLoop

This bundled skill describes SteadyLoop release 3.1.7. It installs cleanly for
Codex, Claude Code, Hermes, OpenClaw, or any other skill-capable coding agent. It
ships with a `<STEADYLOOP_DIR>` placeholder for the clone path: replace that
placeholder in the installed skill copy with the real absolute clone path, and
never edit the master clone during a project task.

Project workers must not edit or unlock this skill. Only explicitly authorized
SteadyLoop maintenance may update it.

The reusable master is `<STEADYLOOP_DIR>` (for example `~/steadyloop`). Its source
is sealed read-only and checksummed. Project work belongs in a writable
project-local copy, normally `PROJECT/loop/`. The controller supplies `prompts.md`
to phase workers. Workers can be any CLI agent wired through `agent.command` and
`stdio_adapter.py`, or the built-in `hermes` driver integration (`driver: "hermes"`).

If `LOOP_PHASE` and `LOOP_RUN_ID` are set, you are already a loop worker. Perform
only that assigned phase and return its report. Do not install, start, retry or
supervise another loop from inside a worker. Put required policy reviews inside the
report's JSON strings; prose alone is not an accepted worker result.

Never change permissions, unseal, patch or run project work in the master as part
of a project task. Only an explicit request to maintain SteadyLoop itself
authorizes master changes. If integrity checking fails, report the exact failure
instead of bypassing it or replacing the template with a hand-written shell loop.

## Install and configure

1. Establish the actual project directory from the task. Read its `AGENTS.md`,
   durable context, architecture and verification instructions. Inspect changes
   before using Git. Preserve unrelated work and production data. Do not
   recursively search home directories, parent directories or mounted media.
2. Look for an existing project copy and check `status` before installing again.
   Identify the installed release with `python3 PROJECT/loop/run.py version --json`
   and the master with `python3 <STEADYLOOP_DIR>/run.py version --json`. These are
   local queries and invoke no model. A managed copy must report state `ready` with
   no `modified_files`; state `installing` means an interrupted upgrade. Reuse the
   existing queue, checkpoint and configuration instead of installing a second copy.
   Report the installed version whenever you report a setup, launch or upgrade.
3. For a new copy:

   ```bash
   python3 <STEADYLOOP_DIR>/run.py install /absolute/project/path
   ```

   If `loop/` is unrelated or unmanaged, preserve it and choose `--directory NAME`.
   Keep the control directory out of project commits by adding `/loop/` (or the
   chosen directory name) to `.git/info/exclude` when project policy permits local
   tooling to be ignored.
4. Derive a concrete goal, acceptance criteria, named source paths and real
   verification commands from the project. Every directory a legitimate fix can
   touch belongs in the scope, including `docs/` when the goal requires documented
   evidence. Do not scope the project root, controller files, secrets, dependencies,
   runtime databases, media or builds. Scope entries are prefix matches on one path;
   root configuration files are listed individually, and generated output
   directories belong in `excluded_names`.
5. Configure the local copy. This is syntax, not a universal test command:

   ```bash
   python3 loop/run.py setup \
     --scope src --scope tests \
     --check-json '["python3","-m","unittest","discover","-s","tests"]' \
     --goal 'The actual requested outcome, acceptance criteria, and constraints.'
   ```

   Repeat `--scope` and `--check-json` as needed. Checks run from the configured
   project root as literal argument arrays without shell expansion, and accept an
   argv array or `{"name":"tests","command":["npm","test"],"timeout_seconds":0}`.
   Prefer the project's existing test entry point. Never register an always-success
   command or rely on an empty suite. Use `--no-commit` only when the project
   permits uncommitted verified changes.
6. Configure worker execution and per-phase models (read
   `references/providers-and-models.md` for both modes and adding providers):
   - **Custom CLI agent (`agent.command` / `stdio_adapter.py`)**: set
     `"command": [...]` in `loop/config.json` (removing `"driver"`) to invoke Codex,
     Claude Code, OpenClaw, or any wrapper reading stdin and writing `$LOOP_REPORT`.
     You can assign separate commands per phase under `phase_agents` and
     `escalation_agent`.
   - **Built-in Hermes driver (`driver: "hermes"`)**: pin profile, provider, model,
     reasoning and bounds per phase without resetting setup:

     ```bash
     python3 loop/run.py agent --phase implement --profile coder \
       --provider PROVIDER --model MODEL --reasoning max \
       --max-turns 100 --timeout 1800 --inactivity-timeout 900
     python3 loop/run.py agent --phase verify --profile reviewer \
       --provider PROVIDER --model MODEL --reasoning max --max-turns 50
     python3 loop/run.py agent --phase discover --profile coder \
       --provider PROVIDER --model MODEL --reasoning max --max-turns 55
     ```

     `assess` inherits the `verify` selection unless pinned separately; `escalation`
     is an optional retry model used after repeated failures. Always pass
     `--provider` when a model name contains a slash. Keep `--inactivity-timeout`
     at 900 seconds or more for high-reasoning workers.
7. Verify before starting:
   - Run `python3 loop/run.py validate` (works for every worker transport).
   - With the built-in Hermes driver, run `python3 loop/run.py doctor --probe` to
     verify check binaries on the controller `PATH` and run a live zero-tool
     `PROBE_OK` request per pinned phase, then confirm the recorded pins in
     `python3 loop/run.py status`.
   - Run the configured check commands directly inside the active workspace or
     worktree and confirm exit 0. Checks are spawned with the controller's own
     `PATH`, which lacks login-shell additions; configure `path_prepend` or `env`
     when a check binary resolves only interactively.

## Operational vs policy knobs

Edit operational knobs live with `config show|set` without invalidating verified
checkpoints:

```bash
python3 loop/run.py config show
python3 loop/run.py config set agent.timeout_seconds 1800
python3 loop/run.py config set agent.inactivity_timeout_seconds 900
python3 loop/run.py config set discovery_round '{"problems": 1, "ideas": 1}'
python3 loop/run.py config set quarantine_policy auto
python3 loop/run.py config set idle_seconds 300
```

`agent.timeout_seconds: 0` means no wall-clock bound. `quarantine_policy` is
`auto|always|never`. `discovery_round` caps a paired round at one problem and one
improvement idea. Note that `path_prepend` and `env` ARE part of the verification
policy signature, so updating them (`config set path_prepend '["~/.cargo/bin"]'`)
on an existing checkpoint requires `retry --reason ...`.

## Isolated worktrees

When the live checkout is served or edited concurrently, use the isolated checkout:

```bash
python3 loop/run.py workspace create
python3 loop/run.py workspace status
python3 loop/run.py workspace sync
python3 loop/run.py workspace integrate --expect-head OPERATOR_HEAD_FROM_STATUS
python3 loop/run.py workspace remove
```

`create` puts the loop in `<parent>/.steadyloop-worktrees/<id>` on branch
`steadyloop/<id>`; the queue and control files stay in `PROJECT/loop/`. Install
dependencies inside the new root and run the configured checks there before
starting. `sync` advances the loop base when the operator checkout fast-forwarded
along verified worker history. `integrate` requires a stopped controller (or clean
`discover` checkpoint), clean worker checkout, no tracked or colliding untracked
files in origin, a current verification receipt, and the expected target HEAD.
`remove` detaches a clean checkout and refuses unintegrated commits unless
`--force` is passed. Combined code needs a fresh checks and review pass; a merge
conflict stays in the isolated tree for inspection.

## Start and hand off

For a specific requested fix or feature, queue it first with `add problem` or
`add idea`, including its scoped location, evidence and acceptance criteria.
Ongoing bug hunting may start with an empty queue and let discovery supply
evidenced findings.

- Finite requested outcome: `python3 loop/run.py start`.
- Explicitly ongoing maintenance: `python3 loop/run.py start --watch`.
- Foreground debugging: `python3 loop/run.py run`.
- Completion limit: `--max-items N`.

`start` without `--agent` preserves the configured worker command and model and
does not rerun setup or reset the queue. It detaches the controller and prints its
PID, version and exact run ID; treat that receipt as startup verification. Do not
wrap it in another restart loop or put it behind `nohup` or `&`. This is not a boot
service: after a machine restart, inspect `status` and start again to recover the
checkpoint.

For background exit notifications:

1. Run `start` as a normal foreground command.
2. Register `python3 PROJECT/loop/run.py wait --run-id EXACT_RUN_ID` in your
   agent's background/notification runner (in agents exposing explicit flags, set
   background execution, completion notification, and session-release persistence).
3. Inspect the actual returned registration receipt before promising notifications;
   if your agent runtime does not support completion notifications, say so plainly.
4. Report the project copy, version, controller PID, run ID, watcher receipt (if
   armed), and status/stop commands, then stop polling. When `wait --run-id` exits
   (0 for clean terminal outcome, 2 for `blocked`, `error` or `lost`), report the
   real outcome from `status`. `stopped` honored a phase boundary; `interrupted`
   landed inside a phase and left the item parked and uncommitted.

## Queue and ledger operations

```bash
python3 loop/run.py add problem --title 'Observed failure' --area src/example.py \
  --key stable-contract-key --evidence 'Actual observation' --acceptance 'Correct outcome'
python3 loop/run.py add idea --title 'Requested improvement' --area src/example.py \
  --evidence 'Why it matters' --acceptance 'Observable result'
python3 loop/run.py ledger --status done --limit 50
python3 loop/run.py show P-00001
python3 loop/run.py search 'example.py'
python3 loop/run.py dismiss P-00001 --reason 'Counterevidence or explicit decision'
python3 loop/run.py defer P-00001 --reason 'Waiting for a product decision'
python3 loop/run.py duplicate P-00002 --of P-00001 --reason 'Same behavior and acceptance'
python3 loop/run.py reopen P-00001
python3 loop/run.py resolve P-00001 --reason 'Fixed externally; verify current behavior' \
  --commit FIX_SHA
python3 loop/run.py sync --reason 'Reassess open items against current source'
python3 loop/run.py abandon --reason 'Clear a stopped discover or blocked checkpoint'
python3 loop/run.py events
```

`problems.md`, `ideas.md`, `changelog.md` and `ledger.md` are generated views.
Editing them closes nothing; the next render restores the queue truth. `resolve`
and `sync` schedule verification and never mark an item done. Active items cannot
be disposed of underneath a running worker. With a stopped `blocked` checkpoint
that holds preserved edits, either fix the cause and `retry --reason`, or revert
the preserved files and then `dismiss`, `defer` or `duplicate` to abandon cleanly.

For external commits or a stale baseline, preview first and apply only what you
inspected:

```bash
python3 loop/run.py reconcile --reason 'What was reviewed' --commit FIX_SHA
python3 loop/run.py reconcile --reason 'What was reviewed' --commit FIX_SHA \
  --apply --expect-head HEAD_FROM_PREVIEW
```

Reconciliation archives the old checkpoint, refreshes the baseline and prepares
fresh checks and review; it never marks the item done. Never update SQLite fields,
patch checkpoint JSON, delete the queue or weaken a guard to force progress.

## Web Cockpit and ship-to-live deploy

`web/server.py` serves one central dashboard for all installed copies, with no npm
dependencies and no build step:

```bash
python3 -B <STEADYLOOP_DIR>/web/server.py --host 127.0.0.1 --port 8780
curl -s http://127.0.0.1:8780/api/health
```

Environment variables: `STEADYLOOP_WEB_HOST`, `STEADYLOOP_WEB_PORT`,
`STEADYLOOP_SCAN_ROOTS` (colon-separated roots scanned for installed projects), and
`STEADYLOOP_SERVICES_JSON` (optional `services.json` mapping projects to live
systemd or Docker units for service logs and restart controls).

The Cockpit pages queue, ledger, events, coverage, commits and logs server-side,
and provides the `Install repo` modal (full install + setup + optional worktree,
worker pin and starter `deploy.json`), in-UI upgrades with SQLite backup, reconcile
preview/apply, workspace creation, `doctor`, service restarts, and the Ship-to-live
drawer driven by `loop/deploy.json`. Read `references/web-cockpit-and-deploy.md`
for the unit template, deploy schema and safe restart procedure.

## Upgrades

```bash
python3 loop/run.py version --json
python3 -B <STEADYLOOP_DIR>/run.py install /absolute/project --upgrade
```

Upgrade only a stopped managed copy. Configuration, goal, queue, ledger and logs
survive, and local controller edits are never overwritten silently. Before a major
upgrade that advances the SQLite schema, stop the copy and take a consistent backup
of `PROJECT/loop/.runtime/state.sqlite3` (mode 600). After a policy-file upgrade,
clear the policy gate with `retry --reason` naming the new release, then `start`.

## Non-negotiable verification rules

- Never accept a prose claim or a worker summary as proof. Passing configured
  checks and a fresh independent review over the same source revision are the only
  acceptable evidence.
- Never mark an item done by hand, weaken its acceptance criteria, delete a test,
  skip a check or edit a board to escape a failure.
- Report only what you ran or observed in this session. Quote the real command and
  its real result; a skipped suite, an empty glob or a cache hit also exits 0.
- Diagnose from artifacts: `status`, `show ID`, the bounded excerpt of the worker
  or check log, and `.runtime/rejections/`. Read `references/blocker-recovery.md`
  for error categories and recovery commands.
- A diagnose-only request authorizes inspection and a report, not retries, state
  reconciliation or source edits.
- Times are epoch-millisecond integers in storage and local Finnish
  `d.m.yyyy HH:MM[:SS]` in output. Never write, store or quote an ISO date anywhere.
- Never promise notifications without a confirming watcher receipt, and never claim
  the loop is running from an earlier observation; measure it at that moment.
- Do not promise the loop finds every bug. Report ongoing work, passed checks,
  unresolved findings and limits separately.
