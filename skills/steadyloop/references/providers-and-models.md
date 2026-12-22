# Workers, providers, and models

Per-phase worker and model selection lives only in each project's
`loop/config.json`. The template ships `phase_agents: {}` and the installer writes
no profile or model names. Inspect live settings first:

```bash
python3 loop/run.py config show
python3 loop/run.py status
```

SteadyLoop supports two worker transports in `config.json`:

1. **Custom CLI commands (`agent.command` / `stdio_adapter.py`)** — works with
   Codex, Claude Code, OpenClaw, Aider, or any custom wrapper script.
2. **Built-in Hermes driver (`driver: "hermes"`)** — native integration shipped in
   `agents.py` with per-phase CLI pinning, streaming telemetry, gateway session
   cancellation, session-resume repair, and `doctor --probe`.

Each agent block (`agent`, `phase_agents.<phase>`, `escalation_agent`) uses either
`command` or `driver`, never both.

---

## Mode 1: Custom CLI agent (`agent.command` and `stdio_adapter.py`)

When running phases through Codex, Claude Code, OpenClaw, or another CLI agent, set
`"command"` (an argv array, no shell expansion) and omit `"driver"`.

The controller supplies:
- Phase prompt on `stdin`
- Environment variables:
  - `LOOP_REPORT` — absolute path where the worker must write one JSON report
  - `LOOP_SCHEMA` — absolute path to the active phase's JSON Schema
  - `LOOP_PHASE` — `discover`, `assess`, `implement`, or `verify`
  - `LOOP_RUN_ID`, `LOOP_ITEM_ID` — identity fields required inside the report
  - `LOOP_CLARIFICATION` — original report path during clarification retries

If your CLI reads a prompt on stdin and prints one JSON object on stdout, wrap it
with the bundled `loop/stdio_adapter.py`:

```json
{
  "agent": {
    "command": ["python3", "loop/stdio_adapter.py", "my-agent-cli", "--json"],
    "timeout_seconds": 1800,
    "inactivity_timeout_seconds": 900
  },
  "phase_agents": {
    "verify": {
      "command": ["python3", "loop/stdio_adapter.py", "my-reviewer-cli", "--json"],
      "timeout_seconds": 1800,
      "inactivity_timeout_seconds": 900
    }
  },
  "escalation_agent": {
    "command": ["python3", "loop/stdio_adapter.py", "my-strong-model-cli", "--json"],
    "timeout_seconds": 2400,
    "inactivity_timeout_seconds": 900
  }
}
```

If your CLI outputs JSONL events or writes prose around the JSON, wrap it in a
small executable script that extracts the final JSON report object and writes it
atomically to `$LOOP_REPORT`.

Verify configuration without calling a model:

```bash
python3 loop/run.py validate
```

---

## Mode 2: Built-in Hermes driver integration (`driver: "hermes"`)

SteadyLoop includes a native Hermes driver in `agents.py` created for SteadyLoop.
It invokes `hermes [-p PROFILE] chat --query-file - --format stream-json --oneshot`
with optional `--provider`, `--model`, `--reasoning`, `--max-turns`, and `--resume`.

### Inspect or create a coding profile

```bash
hermes profile list
hermes -p PROFILE config get model.provider
hermes -p PROFILE config get model.default
hermes -p PROFILE config get model.reasoning_effort

# Create a dedicated coding profile (no messaging setup needed):
hermes profile create coder
hermes -p coder config set model.provider PROVIDER
hermes -p coder config set model.default MODEL
hermes -p coder config set model.reasoning_effort high
```

Read real values from the active profile and pin those exact strings; never copy
stale model names from notes.

### Add a built-in or custom OpenAI-compatible provider

Catalog providers (OpenRouter, Anthropic, OpenAI, DeepSeek, and other registered
providers) need only `model.provider` and `model.default`. A self-hosted or
third-party OpenAI-compatible endpoint also needs `model.base_url` and
`model.api_mode`:

```bash
hermes -p coder config set model.provider my-endpoint
hermes -p coder config set model.default my-model-name
hermes -p coder config set model.base_url https://api.example.com/v1
hermes -p coder config set model.api_mode chat_completions
hermes -p coder config set model.reasoning_effort high
```

Settings live in `~/.hermes/profiles/<profile>/config.yaml`; prefer the CLI over
hand-editing YAML.

### Per-profile API key isolation

Each named profile reads its own `~/.hermes/profiles/<profile>/.env`; the root
`~/.hermes/.env` does not automatically satisfy named profiles. Missing keys fail
with `No usable credentials` or a missing access token.

```bash
touch ~/.hermes/profiles/coder/.env
chmod 600 ~/.hermes/profiles/coder/.env
# Add the provider API key variable without printing or committing the secret.
```

### The slash-prefix routing pitfall

When a model name contains a slash (`provider/model`), the Hermes CLI routes by
that prefix. A pin without a matching `--provider` is sent to whichever provider
the prefix names, which can fail with HTTP 400 even though the same model works
interactively in the profile.

- Always pass `--provider` when the model name contains a slash.
- Never silently substitute a different provider because its pin happens to resolve.

### Pin each phase

```bash
python3 loop/run.py agent --phase discover --profile coder \
  --provider PROVIDER --model MODEL --reasoning max --max-turns 55 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase assess --profile reviewer \
  --provider PROVIDER --model MODEL --reasoning high --max-turns 35 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase implement --profile coder \
  --provider PROVIDER --model MODEL --reasoning max --max-turns 100 \
  --timeout 1800 --inactivity-timeout 900
python3 loop/run.py agent --phase verify --profile reviewer \
  --provider PROVIDER --model MODEL --reasoning max --max-turns 50 \
  --timeout 1800 --inactivity-timeout 900
```

- `assess` inherits `verify` unless pinned separately.
- Give `implement` and `verify` independent models or profiles where possible;
  `doctor --probe` warns when they are identical.
- `agent` preserves scope, checks, goal, queue and other phase settings.

### Escalation retries

`escalation_agent` is the optional retry model used after repeated failures of one
item (`clean_slate_after_attempt`). It inherits base agent timeouts unless pinned:

```bash
python3 loop/run.py agent --phase escalation --profile coder \
  --provider PROVIDER --model MODEL --reasoning max --max-turns 60
```

### Verify pins live

```bash
python3 loop/run.py doctor --probe
```

This checks every check binary on the controller `PATH` and runs one live zero-tool
`PROBE_OK` request per distinct pinned phase. For a single pin directly:

```bash
printf 'Reply with exactly: PROBE_OK\n' | hermes -p PROFILE chat --query-file - \
  --format stream-json --oneshot --provider PROVIDER --model MODEL \
  --reasoning LEVEL --max-turns 5
```

Confirm the recorded selection in `python3 loop/run.py status` matches the intended
profile, provider, model and reasoning level.

---

## Timeout and turn tuning (all transports)

- Keep `inactivity_timeout_seconds` at `900` seconds or higher for deep-reasoning
  workers so long thinking or test runs do not false-timeout.
- `timeout_seconds` is the wall-clock cap per phase (`0` means no wall-clock cap).
- `max_turns` caps worker turns (hitting it exits 68 `budget_exhausted`, triggering
  clean quarantine/halt rather than pointless report repair).
- Update bounds live without invalidating verified checkpoints:

```bash
python3 loop/run.py config set agent.timeout_seconds 1800
python3 loop/run.py config set agent.inactivity_timeout_seconds 900
python3 loop/run.py config set phase_agents.implement.timeout_seconds 2400
```
