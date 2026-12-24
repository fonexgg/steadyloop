# SteadyLoop

SteadyLoop is a standalone, Python standard-library controller for autonomous coding
loops, with a central Web Cockpit and a verified ship-to-live release pipeline. It
runs fresh coding-agent workers through discovery, assessment, implementation,
executable checks, independent review and commit, keeps durable queue and
verification state in SQLite, and never treats a model claim as proof without real
checks.

SteadyLoop installs cleanly as a skill for Codex, Claude Code, Hermes, OpenClaw, or
any other skill-capable coding agent. Workers can be any CLI agent wired through
`agent.command` and `stdio_adapter.py`, or the built-in `hermes` driver integration
created for SteadyLoop.

## Design properties

- **Fresh worker per phase.** Every phase of an item (`discover`, `assess`,
  `implement`, `checks`, `verify`, `commit`) runs in its own worker session, so
  context never rots between planning and review. A fix always faces a fresh
  adversarial verifier plus the real configured commands.
- **Paired discovery rounds.** One discovery round files at most one concrete
  problem and one improvement or quality-of-life idea, and drains both before the
  next round starts. A persistent `ledger.md` and read-only `ledger` command feed
  completed, dismissed and blocked work back into discovery so finished items are
  not re-filed.
- **Fault isolation.** Item-scoped faults (stalls, oscillation, repeated failures,
  timeouts, worker blockers, exhausted report repair) save a quarantine patch under
  `.runtime/quarantine/`, restore a clean baseline in Git repositories, mark only
  that item blocked and continue with the remaining queue. Phases enforce both
  inactivity and wall-clock timeouts, transient provider errors back off
  exponentially, and repeated failures can escalate to a separate retry model.
- **Pluggable CLI workers + built-in Hermes integration.** Any CLI coding agent can
  run phases through `agent.command` (using `$LOOP_REPORT` directly or via
  `stdio_adapter.py`). SteadyLoop also ships a built-in `hermes` driver (`agents.py`)
  with per-phase profile/provider/model pinning, streaming tool telemetry, gateway
  session cancellation on timeout or `stop --now`, read-only report repair, and
  `doctor --probe`.
- **Isolated worktree mode.** `workspace create` places the loop in its own Git
  worktree and branch, so the live checkout and any running service pointed at it
  are never mutated mid-run. Verified commits accumulate there until an explicit
  `workspace integrate` fast-forwards the operator checkout.
- **Central Web Cockpit.** `web/server.py` serves one dashboard for every installed
  project with no npm dependencies and no build step: paginated queues, ledger,
  events, coverage and commits, deep worker/controller/deploy/service logs, an
  in-UI repository installer, in-UI upgrades, a reconcile flow, service controls,
  and a declarative ship-to-live deploy driven by `loop/deploy.json` (pre-checks,
  migration detection, online SQLite backups, rollback snapshots, build, restart,
  health, schema and asset verification).

## Quickstart for AI agents

Paste this into Codex, Claude Code, Hermes, OpenClaw, or any other coding agent on
the machine where you want SteadyLoop set up. Replace `<TARGET_REPO>` with the
repository the loop should work on.

```text
Set up SteadyLoop on this machine and prepare an autonomous loop for <TARGET_REPO>.

Clone SteadyLoop into ~/steadyloop (skip if ~/steadyloop/run.py already exists) and
read ~/steadyloop/AGENT_GUIDE.md first; follow it end to end.

1. Verify the master: run python3 -B ~/steadyloop/run.py version --json, check the
   template seal, and run python3 -B -m unittest web/test_web.py from ~/steadyloop.
2. Install the bundled skill from ~/steadyloop/skills/steadyloop/ into your agent's
   skill directory (Codex, Claude Code, Hermes, OpenClaw, or .agents/skills/) and
   replace <STEADYLOOP_DIR> in the installed copy with the real clone path.
3. Configure the worker transport (either a custom CLI command via agent.command /
   stdio_adapter.py, or the built-in hermes driver with per-phase provider/model
   pins and credentials).
4. Install the project copy: python3 -B ~/steadyloop/run.py install <TARGET_REPO>,
   add /loop/ to .git/info/exclude, optionally create an isolated worktree, and
   configure real scope, check commands and a concrete goal.
5. Verify end to end before launching: run checks directly in the active workspace,
   run doctor (and doctor --probe when using the built-in hermes driver), start the
   Web Cockpit and check /api/health, and report exact commands and observed outputs.
```

[AGENT_GUIDE.md](AGENT_GUIDE.md) expands every step: skill installation across
agents, wiring custom CLI workers or the built-in Hermes integration, adding model
providers, launching the Web Cockpit, `loop/deploy.json`, and end-to-end
verification.

## Manual quickstart

### Requirements

- Python 3.10 or newer (standard library only, no third-party Python packages).
- Git for commits, diffs, isolated worktrees and reconciliation.
- A CLI coding agent wired via `agent.command` / `stdio_adapter.py`, or the
  built-in `hermes` integration CLI on `PATH`.

### Clone and verify the master

```bash
git clone <STEADYLOOP_REPO_URL> ~/steadyloop
cd ~/steadyloop
python3 -B run.py version --json
python3 -B -c "import pathlib, install; print(install.verify_template(pathlib.Path('.')))"
python3 -B -m unittest discover -s tests -q
python3 -B -m unittest -v web/test_web.py
```

The master directory is sealed with `.template-lock.json` on purpose: project work
always happens in a writable `PROJECT/loop/` copy, and only SteadyLoop maintenance
edits the master.

### Install into a project

```bash
python3 -B ~/steadyloop/run.py install /path/to/repo
cd /path/to/repo
# keep the control directory out of project commits
printf '/loop/\n' >> .git/info/exclude
python3 loop/run.py workspace create      # optional isolated worktree
```

`install` copies the controller modules, docs (`README.md`, `DESIGN.md`, `AGENTS.md`,
`prompts.md`, `VERSION`) and initial editable files (`config.json`, `goal.md`,
`problems.md`, `ideas.md`, `changelog.md`, `ledger.md`) into `repo/loop/`. Use
`--directory NAME` when `loop/` is taken by unrelated content. The Web Cockpit
(`web/`) and bundled agent skill (`skills/steadyloop/`) stay in `~/steadyloop`.

### Configure scope, checks and goal

```bash
python3 loop/run.py setup \
  --scope src --scope tests \
  --check-json '["python3","-m","unittest","discover","-s","tests"]' \
  --goal 'Repair the specified behavior; state the observable acceptance criteria here.'
```

Repeat `--scope` and `--check-json` for each area and command. Checks accept an argv
array or `{"name":"tests","command":["npm","test"],"timeout_seconds":0}`. Commands
run from the active workspace as literal argument arrays, without shell expansion.

### Configure workers and models

SteadyLoop supports two worker modes in `loop/config.json`:

1. **Custom CLI agent (`agent.command` / `stdio_adapter.py`).** Point `agent` (and
   optionally `phase_agents.<phase>` or `escalation_agent`) at any CLI command or
   wrapper script that reads the phase prompt on stdin and writes one JSON report to
   `$LOOP_REPORT`, or wrap a stdin-to-JSON-stdout CLI with `loop/stdio_adapter.py`:

   ```json
   {
     "agent": {
       "command": ["python3", "loop/stdio_adapter.py", "my-agent-cli", "--json"],
       "timeout_seconds": 1800,
       "inactivity_timeout_seconds": 900
     }
   }
   ```

2. **Built-in Hermes integration (`driver: "hermes"`).** SteadyLoop ships a native
   driver in `agents.py` supporting per-phase profile, provider, model, reasoning
   and turn limits without resetting setup:

   ```bash
   python3 loop/run.py agent --phase implement --profile coder \
     --provider PROVIDER --model MODEL --reasoning high \
     --max-turns 100 --timeout 1800 --inactivity-timeout 900
   python3 loop/run.py agent --phase verify --profile reviewer \
     --provider PROVIDER --model MODEL --reasoning high --max-turns 50
   python3 loop/run.py agent --phase discover --profile coder \
     --provider PROVIDER --model MODEL --reasoning high --max-turns 55
   ```

   `assess` inherits the `verify` selection unless pinned separately; `escalation`
   is an optional retry model used after repeated failures. Always pass `--provider`
   when a model name contains a slash. See [AGENT_GUIDE.md](AGENT_GUIDE.md) and
   `skills/steadyloop/references/providers-and-models.md` for both modes and provider
   setup.

### Verify and start

```bash
python3 loop/run.py validate            # validates config without invoking a driver
python3 loop/run.py doctor --probe      # checks binaries + live probes (hermes driver)
python3 loop/run.py start --watch
python3 loop/run.py wait --run-id RUN_ID
python3 loop/run.py status
python3 loop/run.py pause       # finish the current phase, then wait alive
python3 loop/run.py resume      # continue the same PID and run ID
python3 loop/run.py stop        # exit after the current phase instead
```

`start --watch` detaches the controller and prints its PID, version and run ID;
`wait --run-id` consumes no model calls and exits when that run ends. `pause` saves
the checkpoint at a phase boundary and keeps the controller, run and workspace locks
alive while idle, so a second start is refused. `resume` continues that same run; it
never starts a replacement process. `stop` exits cleanly at the next phase boundary,
including while paused, and `stop --now` interrupts the active worker and preserves
its checkpoint. Pause, resume and stop accept `--expect-run-id RUN_ID`; STOP records
the run identity so a delayed action cannot affect a replacement. Cockpit lifecycle
and restart actions pin the displayed run automatically. Stop the controller before
upgrades, workspace mutations or deploys that require an inactive controller.

### Start the Web Cockpit

```bash
python3 -B ~/steadyloop/web/server.py --host 127.0.0.1 --port 8780
curl -s http://127.0.0.1:8780/api/health
```

Environment variables:

| Variable | Meaning |
| --- | --- |
| `STEADYLOOP_WEB_HOST` | Bind address, default `0.0.0.0` |
| `STEADYLOOP_WEB_PORT` | Port, default `8780` |
| `STEADYLOOP_SCAN_ROOTS` | Colon-separated directories scanned for installed projects |
| `STEADYLOOP_SERVICES_JSON` | Optional path to a `services.json` mapping projects to live systemd or Docker services |
| `STEADYLOOP_DEEPSEEK_GUARD_STATE` | Optional path to the DeepSeek peak-guard JSON state; defaults to `~/.local/state/steadyloop-web/deepseek-guard.json` |
| `STEADYLOOP_UPDATE_STATE` | Optional path to the master update-check state JSON; defaults to `~/.local/state/steadyloop-web/update-state.json` |

The DeepSeek guard defaults to enabled. Near and during peak windows it requests a
graceful controller pause; off-peak it resumes only the same guard-owned run. Every
guard call pins the planned identity with `--expect-run-id`; a replacement run is
refused rather than paused or resumed. The guard never issues `stop --now` or starts
a replacement controller, and it does not resume manual pauses, stale runs or legacy
markers. Project copies need the graceful `pause` and `resume` commands; older copies
are reported as unsupported instead of falling back to stop/start. Disable the guard before upgrading the Cockpit and project copies.

Example user unit, `~/.config/systemd/user/steadyloop-web.service`:

```ini
[Unit]
Description=SteadyLoop Web Cockpit
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/steadyloop/web
ExecStart=/usr/bin/python3 -B %h/steadyloop/web/server.py --host 127.0.0.1 --port 8780
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=STEADYLOOP_SCAN_ROOTS=%h/code

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now steadyloop-web.service
```

You can also install SteadyLoop into new repositories directly from the Cockpit
using the `Install repo` button (which configures scope, checks, goal, optional
worktree, `.git/info/exclude`, worker pins, and optional starter `deploy.json`).

The second header row shows the master release status next to the project tabs.
When a newer GitHub Release exists, the Update button checks out that release
tag, re-seals the master, and restarts the Cockpit service; it refuses while any
project controller is active or the master working tree has uncommitted changes.
Project copies still upgrade through the per-project Upgrade action.

## Configuration and deploy reference

### Operational vs policy knobs

```bash
python3 loop/run.py config show
python3 loop/run.py config set agent.timeout_seconds 1800
python3 loop/run.py config set agent.inactivity_timeout_seconds 900
python3 loop/run.py config set discovery_round '{"problems": 1, "ideas": 1}'
python3 loop/run.py config set quarantine_policy auto
python3 loop/run.py config set idle_seconds 300
```

Timeouts (`agent.timeout_seconds`, `agent.inactivity_timeout_seconds`, `max_turns`),
`discovery_round`, `ideation`, `quarantine_policy`, `assess_mode` and `idle_seconds`
are outside the verification policy signature, so editing them live never
invalidates a verified checkpoint.

Keys that affect check execution or verification (`scope`, `excluded_names`,
`checks`, `fast_checks`, `commit_on_pass`, worker `driver`/`command`/`model`/
`provider`, `env`, and `path_prepend`) are part of the policy signature; changing
them requires `retry --reason ...` before resuming an existing checkpoint. Use
`path_prepend` (for example `config set path_prepend '["~/.cargo/bin"]'`) when a
check binary is missing from the detached controller's `PATH`.

### `loop/deploy.json`

The Cockpit's ship-to-live flow reads an optional `loop/deploy.json` inside the
project's installed loop directory. Every step is declarative; placeholders
`{target_short}`, `{from_short}`, `{origin_root}` and `{project_id}` are substituted
in command arguments.

```json
{
  "name": "my-app",
  "pre_checks": [
    {"name": "worktree clean", "command": ["git", "diff", "--quiet"], "timeout_seconds": 30}
  ],
  "migration_glob": "migrations/*.sql",
  "always_backup": false,
  "backup_on_migration": {
    "name": "sqlite backup",
    "command": [
      "python3", "<STEADYLOOP_DIR>/web/sqlite_backup.py",
      "--db", "/var/lib/my-app/app.db",
      "--out-dir", "/var/backups/my-app",
      "--tag", "{target_short}"
    ],
    "timeout_seconds": 120
  },
  "snapshot_paths": ["dist"],
  "build_artifact_paths": ["dist/index.html"],
  "build": {"name": "build", "command": ["npm", "run", "build"], "timeout_seconds": 600},
  "restart": {"name": "restart service", "command": ["systemctl", "--user", "restart", "my-app.service"]},
  "health": {
    "url": "http://127.0.0.1:8099/api/health",
    "expect_status": [200],
    "retries": 12,
    "retry_delay_seconds": 1.5,
    "expect_json": {"status": "ok"},
    "verify_web_index_url": "http://127.0.0.1:8099/",
    "verify_migrations_dir": "migrations"
  },
  "post_checks": []
}
```

The release run re-validates the verification receipt, runs `pre_checks`, detects
migration files between the origin HEAD and verified target, runs the backup
command, fast-forwards the target branch, snapshots `snapshot_paths`, builds
(restoring snapshots on build failure), restarts the service, and verifies health,
schema version and live hashed assets. `web/sqlite_backup.py` lives in
`<STEADYLOOP_DIR>/web/` and produces an integrity-checked standalone SQLite backup
with a Finnish timestamp in its filename.

### Upgrades

```bash
python3 loop/run.py version --json
python3 -B ~/steadyloop/run.py install /path/to/repo --upgrade
```

Upgrade only a stopped managed copy. Configuration, goal, queue, ledger and logs
survive; local controller edits are never overwritten silently. Before a major
release that changes the SQLite schema, take a consistent backup of
`loop/.runtime/state.sqlite3` while the copy is stopped. The Cockpit also exposes an
upgrade button that performs the same backup-then-upgrade sequence.

### Security model and integrity seal

`.template-lock.json` records a SHA-256 hash for every sealed template file.
`install.verify_template` and `run.py doctor` refuse to install from a master whose
files no longer match, and `install.seal` rewrites the record and restores
`0444`/`0555` modes. The seal protects against accidental edits by the same
operating-system user; it is not a sandbox against a hostile process with those
permissions. Runtime state, transcripts, credentials and backups stay in
`.runtime/`, outside the installed template files and outside version control.

### Testing

```bash
python3 -B -m unittest discover -s tests -q
python3 -B -m unittest -v web/test_web.py
# Optional browser regressions; skips cleanly without Playwright/Chromium:
python3 -B -m unittest -v web/test_frontend.py
```

The suite uses isolated temporary repositories, deterministic CLI worker fixtures and
real Git operations. It never touches production data. The optional browser suite
uses synthetic HTTP payloads and does not change the standard-library-only runtime.
Optional live probes (`tests/live_*.py`) consume provider usage and are not part of
the gate.

### License

MIT. See [LICENSE](LICENSE).

### Further reading

- [AGENT_GUIDE.md](AGENT_GUIDE.md): copy-paste agent setup, skill installation,
  worker/provider configuration and verification guide.
- [DESIGN.md](DESIGN.md): architecture, protocol contracts and limits.
- [VERIFICATION.md](VERIFICATION.md): release verification history.
- [AGENTS.md](AGENTS.md): contributor rules for this repository.
