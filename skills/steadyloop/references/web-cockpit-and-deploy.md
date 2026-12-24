# Web Cockpit and ship-to-live deploy

`web/server.py` is the central dashboard for every installed SteadyLoop copy. It
uses only the Python standard library: no npm install, no build step, no frontend
toolchain.

## Run the Cockpit

```bash
python3 -B <STEADYLOOP_DIR>/web/server.py --host 127.0.0.1 --port 8780
curl -s http://127.0.0.1:8780/api/health
curl -s http://127.0.0.1:8780/api/projects
```

- `DEFAULT_HOST` is `0.0.0.0` and `DEFAULT_PORT` is `8780`; override with `--host`
  and `--port` or with the environment variables below.
- `GET /api/health` returns `{"status": "ok", "version": ..., "build": ...}`.
- `GET /api/projects` lists discovered copies with their version, run state, queue
  counts, workspace mode and worktree ahead count.
- `GET /api/projects/<id>/state` is the per-project telemetry payload; `/items`,
  `/events`, `/coverage`, `/commits`, `/logs`, `/deploy`, `/service`, `/upgrade`
  and `/doctor` back the Cockpit controls and paginated views.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `STEADYLOOP_WEB_HOST` | Bind address, overridden by `--host` |
| `STEADYLOOP_WEB_PORT` | Port, overridden by `--port` |
| `STEADYLOOP_SCAN_ROOTS` | Colon-separated directories scanned for installed SteadyLoop copies |
| `STEADYLOOP_SERVICES_JSON` | Optional path to a `services.json` whose `services` entries match a project to a live systemd or Docker unit for service logs and restart controls |

`STEADYLOOP_SERVICES_JSON` is checked on every request through a cache keyed on the
resolved path and mtime, so editing the file or changing the variable takes effect
without a restart. When unset, the server checks `~/dashboard/services.json` only
if that file exists; otherwise service matching is inactive and the rest of the
Cockpit works normally.

A `services.json` entry matches a project when its `id` or `title` equals the
project slug (case-insensitive). Example entry:

```json
{
  "id": "my-app",
  "title": "My App",
  "url": "http://127.0.0.1:8099",
  "status": {"type": "systemd-user", "unit": "my-app.service"},
  "actions": ["restart", "stop", "start"]
}
```

`status.type` may be `systemd-user`, `systemd-system` (restarted through `sudo -n`)
or `docker` (with `container`).

## User unit template

`~/.config/systemd/user/steadyloop-web.service`:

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

Add `Environment=STEADYLOOP_SERVICES_JSON=...` if you maintain a `services.json`.

```bash
systemctl --user daemon-reload
systemctl --user enable --now steadyloop-web.service
systemctl --user status steadyloop-web.service
```

After editing `web/` files in the master, re-seal the master and restart the unit
so the served JavaScript and HTML are current. The UI sends `no-store` on the shell
and `no-cache` on static assets.

## Install repo modal

The `Install repo` button lists candidate repositories discovered under the scan
roots (`GET /api/install/repos`) along with auto-detected scope directories,
suggested check commands, and any matched service. Submitting (`POST /api/install`)
runs the full CLI setup pipeline:

1. `run.py install <project_path> --directory <name>`
2. `run.py setup` with the selected scope paths, check commands, goal, and optional
   `--no-commit`
3. Optional `.git/info/exclude` entry for `/<name>/`
4. Optional `run.py workspace create` for an isolated Git worktree
5. Optional per-phase worker pinning (`run.py agent`) and starter `loop/deploy.json`
6. Final `run.py doctor` verification

On failure it returns the exact step and output without hiding partial state.

## Authoring `loop/deploy.json`

Ship-to-live is declarative. Create `PROJECT/loop/deploy.json` inside the installed
loop directory, next to `config.json`:

```json
{
  "name": "my-app",
  "pre_checks": [
    {"name": "no open sessions", "command": ["sh", "-c", "test -z \"$(ps -eo args | grep -c [m]y-app-session)\""], "timeout_seconds": 30}
  ],
  "migration_glob": "migrations/*.sql",
  "always_backup": false,
  "backup_on_migration": {
    "name": "sqlite backup",
    "command": [
      "python3", "<STEADYLOOP_DIR>/web/sqlite_backup.py",
      "--db", "/var/lib/my-app/app.db",
      "--out-dir", "/var/backups/my-app",
      "--tag", "{target_short}",
      "--keep", "20"
    ],
    "timeout_seconds": 120
  },
  "snapshot_paths": ["dist"],
  "build_artifact_paths": ["dist/index.html"],
  "build": {"name": "build", "command": ["npm", "run", "build"], "timeout_seconds": 600},
  "restart": {"name": "restart", "command": ["systemctl", "--user", "restart", "my-app.service"], "timeout_seconds": 60},
  "health": {
    "url": "http://127.0.0.1:8099/api/health",
    "expect_status": [200],
    "expect_json": {"status": "ok"},
    "timeout_seconds": 10,
    "retries": 12,
    "retry_delay_seconds": 1.5,
    "schema_version_field": "schema_version",
    "verify_migrations_dir": "migrations",
    "verify_web_index_url": "http://127.0.0.1:8099/",
    "insecure_tls": false
  },
  "post_checks": []
}
```

Field notes:

- Every command step is an object with `command` (non-empty list of strings),
  optional `name`, optional `cwd` and optional `timeout_seconds` (1 to 1800).
- Tokens `{target_short}`, `{from_short}`, `{origin_root}` and `{project_id}` are
  substituted in command arguments.
- `web/sqlite_backup.py` lives in `<STEADYLOOP_DIR>/web/` (not inside `PROJECT/loop/`).
- `migration_glob` is a string or list of strings, matched between the origin HEAD
  and the verified target commit. `always_backup: true` runs the backup even
  without detected migrations.
- `snapshot_paths` are relative paths copied before the build and restored when the
  build fails. `build_artifact_paths` extend build-artifact freshness checks.
- `health.expect_json` checks fields of the JSON health response;
  `schema_version_field` names the field compared against the highest migration
  number in `verify_migrations_dir`; `verify_web_index_url` fetches the page and
  checks every referenced hashed asset returns HTTP 200.
- `insecure_tls` accepts a self-signed certificate on LAN or loopback health URLs.

## What a release run does

1. Refuses while a blocker exists: dirty isolated worktree, blocking tracked origin
   changes during fast-forward, a stale verification receipt, or a pending
   combined-tree review.
2. In `stop_and_ship` mode, stops the project controller and waits for clean exit.
3. Re-validates the receipt and re-runs preflight (`force_refresh=True`) before
   mutating anything.
4. Runs `pre_checks`.
5. Runs `backup_on_migration` when migrations are detected or `always_backup` is
   set. `web/sqlite_backup.py` performs an online SQLite backup, switches the copy
   to `journal_mode=DELETE`, verifies `PRAGMA integrity_check`, cleans sidecars,
   and writes a Finnish-stamped filename. Any subsequent failure includes the
   saved `backup_path`.
6. Integrates or fast-forwards verified commits into the origin checkout.
7. Snapshots `snapshot_paths`, runs `build`, and restores snapshots on build
   failure without restarting the live service.
8. Runs `restart`, then verifies health, schema version and hashed assets. When a
   health failure happens on a release with no schema migrations and snapshots
   exist, it restores the snapshots and restarts the previous build.

Deploy history is recorded under `loop/.runtime/deploys.jsonl` and surfaced in the
Cockpit `/deploy` payload with per-step output.

## Safe service restarts

- Restart the Cockpit unit itself only after the master is sealed and the web tests
  pass: `python3 -B -m unittest -v web/test_web.py`.
- The Cockpit's service controls run `systemctl --user restart|stop|start <unit>`,
  `sudo -n systemctl ...` for system units, or `docker restart|stop|start <container>`.
  They refuse a project whose service entry does not match.
- Read service logs from Live logs (`source=service`) instead of guessing: it
  streams `journalctl` or `docker logs` with search and older/newer paging.
- After a restart, confirm the unit state and one health request before reporting
  success:

  ```bash
  systemctl --user is-active my-app.service
  curl -s http://127.0.0.1:8099/api/health
  ```

- Never restart a live service to test SteadyLoop itself. Use an isolated worktree
  and the unit fixtures in `web/test_web.py`.

## DeepSeek peak check and graceful pause guard

The topbar `DeepSeek check` button toggles a guard that defaults to enabled. `GET
/api/deepseek/peak` returns `now_ms`, `peak`, `next_change_ms`, `guard_enabled` and
the guard-owned paused project ids; `POST /api/deepseek/guard` with
`{"enabled": true|false}` persists the toggle.

- Peak hours are Monday-Friday 01:00-04:00 and 06:00-10:00 UTC, excluding Chinese
  public holidays (a static date table in `web/server.py`, extended yearly from
  the State Council notice). Evaluation is pure UTC, so DST never shifts the
  window; the UI renders the countdown in local time.
- Guard state lives outside the repo at
  `~/.local/state/steadyloop-web/deepseek-guard.json` (directory 0700, file
  0600); override the path with `STEADYLOOP_DEEPSEEK_GUARD_STATE`.
- A guard thread ticks every 10 s. Five minutes before peak and during peak it
  calls `run.py pause --owner deepseek-guard`. The controller finishes the current
  phase, saves its checkpoint, records itself paused in `active.json`, and stays
  alive with the same PID, run ID and locks. Off-peak the guard calls
  `run.py resume --owner deepseek-guard` only for that matching active run. Both
  commands also pass `--expect-run-id`; a changed active run is refused.
- The guard never issues `stop --now` or `start`. It does not resume manual pauses,
  legacy markers, run-ID mismatches or inactive controllers. Disabling the guard
  stops further actions but leaves existing pause requests for explicit operator
  resume; re-enabling resumes only markers that still match the live guard-owned run.
- Manual Cockpit pause/resume/stop/restart actions also pin the displayed run ID.
  The CLI accepts `--expect-run-id` on pause/resume/stop, and run-scoped STOP cleanup
  cannot erase a replacement run's request. Legacy STOP files remain supported.
- Intent is journaled before each CLI call and reconciled with the live receipt on
  the next tick, so a Cockpit crash cannot duplicate an accepted action or strand a
  replacement start. Older project copies without `pause`/`resume` are reported as
  unsupported; never fall back to stop/start. Disable the guard before upgrading
  the Cockpit and installed copies.

## Master release update check

The Cockpit header is two rows: brand/version plus the sync meta and action
buttons on the first, project tabs plus the update area on the second (the
project dropdown on phones). Project tabs mark copies that are behind master so
the existing per-project Upgrade stays visible. The update area compares
`VERSION` with the latest GitHub Release tag (numeric semantic comparison,
prereleases ignored) and never auto-applies.

- `GET /api/update/status` returns the cached payload: `current_version`,
  `latest_version`, `update_available`, `release_url`, `release_title`,
  `published_ms`, `checked_ms`, `error`, `checking`, `state` (`idle`,
  `checking`, `applying`, `restarting`), `job`, `blocked_reason` and
  `active_projects`. It never calls GitHub while fresh and kicks a background
  refresh when older than 6 hours.
- `POST /api/update/check` forces a refresh (minimum 30 s between checks unless
  `force` is true). Requests use `User-Agent: SteadyLoop/<version>`, `Accept:
  application/vnd.github+json`, a 5 s timeout and ETag/If-None-Match; `git
  ls-remote --tags origin` is the fallback when the API is unreachable. Failures
  keep the last good release and expose the error text. State is cached in
  `~/.local/state/steadyloop-web/update-state.json` (directory 0700, file 0600),
  override with `STEADYLOOP_UPDATE_STATE`.
- `POST /api/update/apply` with `{"version": "x.y.z"}` returns 202 and applies
  only for the cached latest release, with no active project controllers, a
  clean git work tree at its repository root, and an origin remote, and while no
  other job is running; otherwise 409 with `blocked_reason` / `error` (invalid
  version is 400). The worker fetches origin tags, checks out the exact release
  tag detached, verifies the tag's `.template-lock.json`, re-seals with
  `install.seal`, confirms `run.py version --json` matches the target with no
  modified files, then restarts `systemctl --user restart
  steadyloop-web.service` detached. A pre-restart failure checks out the recorded
  previous HEAD, re-seals, and marks the job failed. Startup reconciliation marks
  a `restarting` job done when `VERSION` equals the target and failed otherwise.
- The frontend polls `/api/health` every 1.5 s for up to 60 s after applying and
  reloads once the reported version reaches the target; otherwise it shows an
  error with retry via `Check now`. Project copies are not upgraded automatically.
