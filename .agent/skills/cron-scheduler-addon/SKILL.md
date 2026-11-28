---
name: cron-scheduler-addon
description: >-
  Repository guide and workflow for the HAOS Cron Scheduler & Notifier add-on.
  Use when modifying the Home Assistant add-on, writing custom Python/Bash cron job
  scripts, debugging Playwright or Supervisor API integration, or preparing a release.
---

# HAOS Cron Scheduler & Notifier — Repo Skill

This workspace (`/Users/vamsiambati/Documents/projects/HAOS Addons/scheduler`) is a Home Assistant OS add-on repository providing a cron scheduler with an Ingress Web UI, Playwright Chromium rendering, inline Python/Bash execution, Home Assistant entity/event triggers, and multi-channel notifications.

## Repository Map

- [repository.yaml](../../../repository.yaml): Home Assistant add-on repository metadata.
- [cron_scheduler/config.yaml](../../../cron_scheduler/config.yaml): Add-on manifest (`slug: cron_scheduler`, `ingress: true`, `ingress_port: 8099`, `homeassistant_api: true`, `hassio_api: true`, `arch: [aarch64, amd64]`).
- [cron_scheduler/Dockerfile](../../../cron_scheduler/Dockerfile): Based on `mcr.microsoft.com/playwright/python:v1.57.0-noble` (pinned to match `playwright==1.57.0` in [requirements.txt](../../../cron_scheduler/requirements.txt)) with `tini`, `bash`, `curl`, `jq`, and `tzdata`.
- [cron_scheduler/run.sh](../../../cron_scheduler/run.sh): Reads `/data/options.json`, configures `TZ` and `SCHEDULER_*` env vars, and starts `uvicorn app.main:app --loop asyncio` on port `8099`.
- [cron_scheduler/app/cron_utils.py](../../../cron_scheduler/app/cron_utils.py): Pure-Python 5-field cron parser, `@every <N>m|h` alias expander, `slugify_name`, and `ZoneInfo` timezone lookup (optional `pytz` lazy fallback).
- [cron_scheduler/app/models.py](../../../cron_scheduler/app/models.py): Pydantic schemas (`JobPayload`, `ChannelPayload`, `JobOut`, `JobRunOut`).
- [cron_scheduler/app/db.py](../../../cron_scheduler/app/db.py): SQLite (`SchedulerDB`, `/data/scheduler.db` in HAOS) with WAL mode, thread lock, and auto-seeded default `ha_notify` channel.
- [cron_scheduler/app/notifiers.py](../../../cron_scheduler/app/notifiers.py): Supervisor API integration (`publish_ha_job_state`, `fire_ha_job_event`, `discover_ha_notify_services`) and dispatchers (`ha_notify`, `ha_persistent`, `ha_service`, `ha_event`, `webhook`, `ntfy`, `discord`, `slack`, `telegram`).
- [cron_scheduler/app/scheduler_engine.py](../../../cron_scheduler/app/scheduler_engine.py): `SchedulerEngine` (1s tick loop) and `JobExecutor` (`http`, `api`, `command`, `reminder`). Playwright runs via `sync_playwright` inside `asyncio.to_thread` bounded by `asyncio.Semaphore(2)`.
- [cron_scheduler/app/templates.py](../../../cron_scheduler/app/templates.py): Built-in UI templates.
- [cron_scheduler/app/static/](../../../cron_scheduler/app/static/index.html): Ingress-safe relative-URL frontend (`index.html`, `styles.css`, `app.js`).
- [cron_scheduler/tests/test_scheduler.py](../../../cron_scheduler/tests/test_scheduler.py): Unit & FastAPI integration tests with local mock HTTP/Supervisor servers.

## Writing Custom Cron Job Scripts

When creating or updating a **`command`** job (`Runtime: Python 3` or `Bash`):

1. **Available Environment Variables**:
   - `SCHEDULER_JOB_ID`, `SCHEDULER_JOB_NAME`, `SCHEDULER_JOB_SLUG`
   - `SCHEDULER_PREV_HASH` (SHA-256 prefix of previous stdout)
   - `SUPERVISOR_TOKEN`, `HA_SUPERVISOR_URL` (available when running in HAOS)
2. **Structured JSON Stdout Contract** (when exit code is `0` and stdout's full text or last line is JSON with `"matched"`):
   ```json
   {
     "matched": true,
     "summary": "Short status shown in UI and sensor",
     "title": "Optional notification title override",
     "message": "Optional notification body override",
     "target": "Optional URL or target label"
   }
   ```
3. **Home Assistant Triggers**:
   - Entity state synced every run: `binary_sensor.cron_scheduler_<slug>` (`on`/`off`) and `sensor.cron_scheduler_<slug>`.
   - Event fired on match: `cron_scheduler_triggered` (or custom `ha_event_name`) with `job_id`, `job_name`, `job_slug`, `status`, `matched`, `summary`, `target`, `excerpt`, and `timestamp`.
4. **Example Script**: See [showtime_playwright_watch.py](./examples/showtime_playwright_watch.py) for a ready-to-paste Playwright + JSON-contract script. Never add CAPTCHA solving. For Cloudflare 403s on pages that load in Postman (e.g. BookMyShow), use an `http` job with `render_js: false` (the default `http_client` "auto" uses Node.js, and blocked httpx fetches retry with Node.js; render_js fetches are not retried); otherwise detect challenge pages and return `matched: false` with a clear status summary.

## Development & Verification Workflow

1. **Always bump & sync versions for new changes**: Whenever making new changes under `cron_scheduler/`, check `git diff HEAD -- cron_scheduler/config.yaml cron_scheduler/app/__init__.py` first: if there is **no** uncommitted version change yet, bump `version` (patch increment) in **both** [cron_scheduler/config.yaml](../../../cron_scheduler/config.yaml) and [cron_scheduler/app/\_\_init\_\_.py](../../../cron_scheduler/app/__init__.py); if an uncommitted version change already exists, leave it as-is and do **not** bump again.
2. **Keep Docker & Playwright pinned**: Keep the tag in [cron_scheduler/Dockerfile](../../../cron_scheduler/Dockerfile) (`mcr.microsoft.com/playwright/python:vX.Y.Z-noble`) aligned with `playwright==X.Y.Z` in [cron_scheduler/requirements.txt](../../../cron_scheduler/requirements.txt), and keep `--loop asyncio` in [cron_scheduler/run.sh](../../../cron_scheduler/run.sh).
3. **Verify locally before committing**:
   ```sh
   python3 -c "import yaml; yaml.safe_load(open('repository.yaml')); yaml.safe_load(open('cron_scheduler/config.yaml')); print('YAML valid')"
   node --check cron_scheduler/app/static/app.js
   python3 -m unittest discover -s cron_scheduler/tests -v
   ```
4. **Git Policy**: Do **not** auto-push changes; let the user review `git diff` and push manually.
