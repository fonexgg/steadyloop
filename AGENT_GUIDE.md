# SteadyLoop AI Agent Guide

This guide is designed to be pasted straight into any AI coding agent (Codex,
Claude Code, Hermes, OpenClaw, or another CLI agent). Section A is the prompt you
paste. Section B gives the agent the full operational reference: cloning and
verifying the master, installing SteadyLoop as a reusable skill, wiring workers
(custom CLI commands or the built-in Hermes integration), adding model providers,
installing into a project, running the Web Cockpit, and verifying everything end to
end.

Conventions used below:

- `<STEADYLOOP_DIR>` is the absolute path of your SteadyLoop clone (default
  `~/steadyloop`).
- `<TARGET_REPO>` is the repository the loop will work on.
- `<PROJECT>` is the project copy directory (`<TARGET_REPO>/loop` unless
  `--directory NAME` was passed). In isolated worktree mode, configuration and
  state stay in `<TARGET_REPO>/loop`, while the active Git checkout lives in
  `<parent>/.steadyloop-worktrees/<id>`.

## Section A: copy-paste prompt

```text
Set up SteadyLoop on this machine and prepare an autonomous loop for <TARGET_REPO>.

Work through these steps in order and stop at the first real blocker instead of
guessing.

1. Install and verify the master:
   - Clone SteadyLoop to <STEADYLOOP_DIR> (default ~/steadyloop). Skip cloning if
     ~/steadyloop/run.py already exists.
   - Read <STEADYLOOP_DIR>/AGENT_GUIDE.md and <STEADYLOOP_DIR>/AGENTS.md.
   - Verify template integrity:
     python3 -B -c "import pathlib, sys; sys.path.insert(0, '<STEADYLOOP_DIR>'); import install; print(install.verify_template(pathlib.Path('<STEADYLOOP_DIR>')))"
   - Run the Cockpit tests from <STEADYLOOP_DIR>:
     python3 -B -m unittest web/test_web.py

2. Install SteadyLoop as a permanent skill for yourself:
   - Copy <STEADYLOOP_DIR>/skills/steadyloop/ (SKILL.md and references/) into your
     agent's skill directory:
       - Codex:       ~/.codex/skills/steadyloop/ (or .agents/skills/steadyloop/)
       - Claude Code: ~/.claude/skills/steadyloop/
       - OpenClaw:    ~/.openclaw/skills/steadyloop/
       - Hermes:      ~/.hermes/skills/steadyloop/
   - Replace every <STEADYLOOP_DIR> placeholder in the installed skill copy (never
     in the master clone) with the real absolute clone path.
   - Verify the installed skill is readable in your skill directory or catalog.

3. Install the project copy for <TARGET_REPO>:
   - python3 -B <STEADYLOOP_DIR>/run.py install <TARGET_REPO>
   - Add /loop/ (or your chosen --directory) to .git/info/exclude when Git is used.
   - If the live checkout or a running service must stay untouched during loop runs,
     create an isolated worktree: python3 loop/run.py workspace create
   - Configure real scope paths, real check commands, and a concrete goal with
     python3 loop/run.py setup ...

4. Configure worker execution, models, and providers:
   - Option A (any CLI agent: Codex, Claude Code, OpenClaw, custom script): wire
     agent.command (and optional phase_agents.<phase>.command) via loop/config.json
     or loop/stdio_adapter.py so each phase receives the prompt on stdin and writes
     one validated JSON report to $LOOP_REPORT.
   - Option B (built-in Hermes driver integration): inspect or create a coding
     profile, configure its model provider and mode-600 .env key (never print or
     commit secrets), and pin discover, assess, implement, verify, and optional
     escalation phases with python3 loop/run.py agent --phase ...

5. Verify end to end before launching:
   - Run python3 loop/run.py validate (and python3 loop/run.py doctor --probe when
     using the built-in hermes driver).
   - Run every configured check command directly in the active workspace/worktree
     and confirm exit 0.
   - Start the Web Cockpit (python3 -B <STEADYLOOP_DIR>/web/server.py) and verify
     GET /api/health returns status ok and GET /api/projects lists the project.
   - Report the installed version, worker/model configuration, check outputs, probe
     results, and Cockpit URL. Do not start an autonomous loop until every check
     above passes.
```

## Section B: step-by-step agent instructions

### 1. Clone and verify the master

```bash
git clone <STEADYLOOP_REPO_URL> ~/steadyloop
cd ~/steadyloop
python3 -B run.py version --json
python3 -B -c "import pathlib, install; print(install.verify_template(pathlib.Path('.')))"
python3 -B -m unittest web/test_web.py
```

`install.verify_template` checks every file listed in `.template-lock.json` against
its SHA-256 hash. Project work never runs inside the master directory; each target
project gets its own writable copy (`<TARGET_REPO>/loop/`) holding its queue,
checkpoint, configuration and ledger.

If the seal check reports a mismatch, stop and report the exact file. Do not bypass
the check or install from a tampered master.

### 2. Install SteadyLoop as a permanent skill

Installing SteadyLoop's bundled `skills/steadyloop/` directory lets future agent
sessions install, configure, edit models, debug blockers, and operate the Web
Cockpit without re-reading the codebase.

Pick the skill directory your coding agent reads:

```bash
# Example destinations (pick the one matching your agent):
#   Codex:       ~/.codex/skills/steadyloop   (or .agents/skills/steadyloop)
#   Claude Code: ~/.claude/skills/steadyloop
#   OpenClaw:    ~/.openclaw/skills/steadyloop
#   Hermes:      ~/.hermes/skills/steadyloop

SKILL_DST="$HOME/.agents/skills/steadyloop"
mkdir -p "$SKILL_DST"
cp -r ~/steadyloop/skills/steadyloop/SKILL.md \
      ~/steadyloop/skills/steadyloop/references \
      "$SKILL_DST/"
```

Replace `<STEADYLOOP_DIR>` inside the installed copy only (never edit the master):

```bash
sed -i "s|<STEADYLOOP_DIR>|$HOME/steadyloop|g" \
  "$SKILL_DST/SKILL.md" \
  "$SKILL_DST/references/web-cockpit-and-deploy.md"
```

Confirm the skill files are present and contain your real absolute clone path.

### 3. How SteadyLoop works (mental model)

- **Phase pipeline.** Each queued item moves through `assess`, `implement`,
  `checks`, `verify` and `commit`. Every phase spawns a fresh worker process so
  context never degrades across steps. When the queue has no ready items, discovery
  runs paired rounds (`discovery_round: {"problems": 1, "ideas": 1}`) and finishes
  admitted items before starting the next round. Large items can return `decompose`
  to split into 2 to 6 ordered `depends_on` subtasks.
- **Strict report contract.** Every worker emits one JSON report validated by
  `protocol.py` (findings, coverage, verdict). Prose alone is refused. A `pass`
  verdict is rejected while any current-scope acceptance area is `unknown`.
- **Real executable checks.** Configured checks run from the active workspace root
  as literal argument arrays without shell expansion. A completion requires passing
  checks and a fresh independent review on the exact same source revision.
- **Durable SQLite state and ledger.** `.runtime/state.sqlite3` (schema 4) is the
  single source of truth. `problems.md`, `ideas.md`, `changelog.md` and `ledger.md`
  are generated views, not editable input files. Inspect via `run.py status`,
  `run.py ledger`, `run.py show <ID>` and `run.py search <TEXT>`; mutate only via
  CLI verbs (`add`, `dismiss`, `defer`, `duplicate`, `reopen`, `resolve`, `sync`,
  `reconcile`, `abandon`).
- **Isolated worktrees.** `workspace create` creates
  `<parent>/.steadyloop-worktrees/<id>` on branch `steadyloop/<id>` while keeping
  state in `<TARGET_REPO>/loop/`. Live checkouts stay clean until an explicit
  `workspace integrate --expect-head <sha>` or a Web Cockpit release fast-forwards
  the target branch.
- **Web Cockpit and ship-to-live deploy.** `web/server.py` discovers installed
  copies under `STEADYLOOP_SCAN_ROOTS` and provides paginated queue/ledger/event/
  coverage/commit views, worker/controller/deploy/service logs, an `Install repo`
  modal, in-UI upgrades, reconcile preview/apply, service restarts, and declarative
  `loop/deploy.json` releases.

### 4. Configure worker execution, models, and providers

SteadyLoop runs workers through two supported transports in `loop/config.json`:

#### Option A: Any CLI coding agent (`agent.command` + `stdio_adapter.py`)

Any CLI coding tool (Codex, Claude Code, OpenClaw, Aider, or a custom wrapper
script) can execute phases. The controller passes the phase prompt on `stdin` and
exports:

- `LOOP_REPORT` — target file path where the worker writes one JSON report object
- `LOOP_SCHEMA` — path to the JSON Schema for the active phase
- `LOOP_PHASE` — `discover`, `assess`, `implement`, or `verify`
- `LOOP_RUN_ID`, `LOOP_ITEM_ID` — exact run and item identity required in the report
- `LOOP_CLARIFICATION` — set during report-only repair turns

If your CLI reads a prompt from stdin and prints one JSON object to stdout, wrap it
with the bundled `loop/stdio_adapter.py`:

```json
{
  "agent": {
    "command": ["python3", "loop/stdio_adapter.py", "your-agent-cli", "--json-flag"],
    "timeout_seconds": 1800,
    "inactivity_timeout_seconds": 900
  },
  "phase_agents": {
    "verify": {
      "command": ["python3", "loop/stdio_adapter.py", "your-reviewer-cli", "--json-flag"],
      "timeout_seconds": 1800,
      "inactivity_timeout_seconds": 900
    }
  }
}
```

Use a wrapper script when your CLI needs extra flags (for example extracting the
final assistant text from a JSONL stream and writing `$LOOP_REPORT`). Remove the
`"driver"` key whenever `"command"` is set; a config entry uses either `command` or
`driver`, never both. Verify with `python3 loop/run.py validate`.

#### Option B: Built-in Hermes driver integration (`driver: "hermes"`)

SteadyLoop ships a built-in native integration for Hermes in `agents.py`
(`driver: "hermes"`), adding streaming tool telemetry, gateway session cancellation
on timeout or `stop --now`, read-only `--resume` report repair, per-phase CLI
pinning via `run.py agent`, and live `doctor --probe` checks.

Inspect or create a coding profile and configure a built-in or custom
OpenAI-compatible provider:

```bash
hermes profile list
hermes profile create coder
hermes -p coder config set model.provider <provider>
hermes -p coder config set model.default <model>
hermes -p coder config set model.reasoning_effort high

# Custom OpenAI-compatible endpoint (add base_url and api_mode):
hermes -p coder config set model.base_url https://api.example.com/v1
hermes -p coder config set model.api_mode chat_completions
```

Store the API key in that profile's own `.env` (named profiles do not inherit the
root `.env`), kept at mode `600` and never printed or committed:

```bash
touch ~/.hermes/profiles/coder/.env && chmod 600 ~/.hermes/profiles/coder/.env
```

Pin each phase with `run.py agent` (preserves scope, checks, goal and queue):

```bash
cd <TARGET_REPO>
python3 loop/run.py agent --phase discover --profile coder \
  --provider <provider> --model <model> --reasoning max --max-turns 55 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase assess --profile reviewer \
  --provider <provider> --model <model> --reasoning high --max-turns 35 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase implement --profile coder \
  --provider <provider> --model <model> --reasoning max --max-turns 100 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase verify --profile reviewer \
  --provider <provider> --model <model> --reasoning max --max-turns 50 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase escalation --profile coder \
  --provider <provider> --model <model> --reasoning max --max-turns 60
```

Key pinning rules:

- Always pass `--provider` whenever `<model>` contains a slash (`provider/model`).
- Use independent models or profiles for `implement` and `verify` where possible.
- Keep `--inactivity-timeout` at `900` seconds or higher for high-reasoning models.
- Full provider/model troubleshooting lives in
  `skills/steadyloop/references/providers-and-models.md`.

#### Tuning operational knobs

Edit operational settings live without invalidating verified checkpoints:

```bash
python3 loop/run.py config show
python3 loop/run.py config set agent.timeout_seconds 1800
python3 loop/run.py config set agent.inactivity_timeout_seconds 900
python3 loop/run.py config set discovery_round '{"problems": 1, "ideas": 1}'
python3 loop/run.py config set quarantine_policy auto
python3 loop/run.py config set idle_seconds 300
```

When a check binary is only in your login shell `PATH` (for example `~/.cargo/bin`),
set `path_prepend` (`python3 loop/run.py config set path_prepend '["~/.cargo/bin"]'`).
Note that `path_prepend` and `env` are part of the verification policy signature, so
changing them on an active checkpoint requires `retry --reason ...`.

### 5. Pause, resume, or stop a controller

```bash
python3 loop/run.py pause    # finish the current phase, save, and wait alive
python3 loop/run.py status   # pausing -> paused -> running after resume
python3 loop/run.py resume   # continue the same PID and run ID
python3 loop/run.py stop     # exit after the current phase, including while paused
```

Pause keeps the run and workspace locks alive, so start, upgrades and workspace
mutations remain refused until the controller is stopped. Resume never starts a
replacement process. Pause, resume and stop accept `--expect-run-id RUN_ID`; STOP
records that identity so a delayed action cannot affect a replacement run. Cockpit
lifecycle and restart actions pin the displayed run ID automatically. Legacy STOP
files without a run ID keep their original meaning. The DeepSeek Cockpit guard uses
owner-scoped pause/resume with `--expect-run-id`, and never issues stop/start; older
project copies must be upgraded before enabling it.

### 6. Install into a project and launch the Web Cockpit

#### CLI path

```bash
python3 -B <STEADYLOOP_DIR>/run.py install <TARGET_REPO>
cd <TARGET_REPO>
printf '/loop/\n' >> .git/info/exclude
python3 loop/run.py workspace create   # recommended when a service uses the repo
python3 loop/run.py setup \
  --scope src --scope tests \
  --check-json '["python3","-m","unittest","discover","-s","tests"]' \
  --goal 'Concrete goal, observable acceptance criteria, and constraints.'
```

If you are using a custom CLI agent (`Option A`), replace `"driver": "hermes"` in
`loop/config.json` with `"command": [...]` after `setup`. If you are using the
built-in Hermes driver (`Option B`), run `run.py agent --phase ...` next.

#### Web Cockpit path

1. Start the Cockpit server:

   ```bash
   python3 -B <STEADYLOOP_DIR>/web/server.py --host 127.0.0.1 --port 8780
   ```

2. Open `http://127.0.0.1:8780`, click `Install repo`, select a discovered
   repository (or enter a custom path), review the auto-detected scope and checks,
   set a goal, optionally enable isolated worktree, `.git/info/exclude`, worker
   pins, and starter `loop/deploy.json`, and submit.
3. Optional `systemd --user` unit (`~/.config/systemd/user/steadyloop-web.service`):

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

   Set `STEADYLOOP_SERVICES_JSON` if you maintain a `services.json` file mapping
   projects to systemd or Docker units for service restarts and live journal logs.

### 7. End-to-end verification checklist

Run every step and quote the actual command output. Never assume a step passed.

**Step 1: Master integrity and web tests**

```bash
python3 -B -c "import pathlib, sys; sys.path.insert(0, '<STEADYLOOP_DIR>'); import install; print(install.verify_template(pathlib.Path('<STEADYLOOP_DIR>')))"
cd <STEADYLOOP_DIR> && python3 -B -m unittest web/test_web.py
```

Expected: `sealed template: N files verified` and all Cockpit tests OK.

**Step 2: Skill installed**

Confirm `<SKILL_DST>/SKILL.md` and `<SKILL_DST>/references/` exist, contain your
real `<STEADYLOOP_DIR>` path (zero remaining `<STEADYLOOP_DIR>` placeholders), and
appear in your agent's skill catalog.

**Step 3: Configuration and worker probe**

```bash
cd <TARGET_REPO>
python3 loop/run.py validate
```

- With the built-in Hermes driver: run `python3 loop/run.py doctor --probe` to
  verify check executables on the controller `PATH` and run a live zero-tool
  `PROBE_OK` check against every pinned phase, then confirm the recorded pins in
  `python3 loop/run.py status`.
- With a custom `agent.command`: test your wrapper directly with a sample JSON
  response and verify it writes valid JSON to `$LOOP_REPORT` and exits `0`.

**Step 4: Real checks in the active workspace**

Run every check registered in `loop/config.json` directly inside the active
workspace (or isolated worktree root from `python3 loop/run.py workspace status`).
Every check must exit `0` with real test output.

**Step 5: Web Cockpit live endpoints**

```bash
curl -fsS http://127.0.0.1:8780/api/health
curl -fsS http://127.0.0.1:8780/api/projects
```

`/api/health` must return `{"status": "ok", ...}` and `/api/projects` must list
`<TARGET_REPO>` with its installed version and loop path.

**Step 6: Optional bounded smoke run**

```bash
cd <TARGET_REPO>
python3 loop/run.py start --max-items 1
python3 loop/run.py wait --run-id <RUN_ID>
python3 loop/run.py status
python3 loop/run.py ledger --limit 20
```

Run `wait --run-id <RUN_ID>` in your agent's background/notification runner if
available, wait for exit, and report the actual terminal outcome (`done`, `idle`,
`blocked`, `stopped`, or `interrupted`) along with `status` and `ledger` output.
