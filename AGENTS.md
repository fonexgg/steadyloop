# SteadyLoop development

When `.template-lock.json` is present, this directory is the shared read-only
master. The lock prevents project workers from accidentally changing the loop for
every project. For project tasks, run `python3 run.py install /absolute/project`
and work in that writable copy. Never chmod, unseal, or patch the master during
project work. Only an explicit request to maintain SteadyLoop itself authorizes
changes here. See README.md for the distinction and the same-user permission limit.

SteadyLoop is a standalone, standard-library Python controller for fresh agent
implementation, verification, and discovery passes, paired with a central Web
Cockpit (`web/`) and a declarative ship-to-live deploy pipeline (`web/deploy.py`).
Read `README.md`, `AGENT_GUIDE.md`, and `prompts.md` before changing its contracts.
Do not execute an autonomous loop against a real project merely to test this
controller.

## Layout
- Core controller: `run.py`, `runner.py`, `state.py`, `protocol.py`, `agents.py`,
  `install.py`, `lifecycle.py`, `workspace.py`, `stdio_adapter.py`, `prompts.md`.
- Web Cockpit and deploy: `web/server.py`, `web/deploy.py`, `web/sqlite_backup.py`,
  `web/index.html`, `web/app.js`, `web/app.css`, `web/test_web.py`.
- Bundled agent skill: `skills/steadyloop/SKILL.md` and `skills/steadyloop/references/`.
- Tests: `tests/` (isolated fixtures over temporary Git repositories).

## Engineering and verification rules
- Preserve project requirements, unrelated work, and acceptance criteria. Reproduce
  defects with meaningful regressions before fixing them. Run the standalone tests
  against isolated fixtures:
  - `python3 -B -m unittest discover -s tests -q`
  - `python3 -B -m unittest -v web/test_web.py`
- Never claim model-backed verification from fake workers. Keep runtime databases,
  transcripts, credentials, personal home paths, and project copies out of this repo.
- Timestamps: store integer epoch milliseconds in SQLite and API payloads, and render
  human dates in Finnish format (`DD.MM.YYYY HH.mm`); never emit ISO 8601 date
  strings in code, docs, payloads, logs, or tests.
- UI and code hygiene: keep changes minimal, verify accessibility, contrast, and
  responsive layout when editing `web/`, avoid boilerplate or decorative slop, and
  re-seal `.template-lock.json` via `install.seal()` after the final master edit so
  `python3 -B run.py doctor` verifies every sealed file with zero mismatches.
