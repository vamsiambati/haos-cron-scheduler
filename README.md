# Cron Scheduler & Notifier — Home Assistant Add-on

A generic Home Assistant OS add-on to schedule cron jobs (every 5 minutes or any cron schedule), run arbitrary Python/Bash code, monitor HTTP or Playwright-rendered JS/SSR pages, publish Home Assistant entity states & event triggers, and dispatch multi-channel notifications.

## Highlights

- **Home Assistant Ingress UI**: Manage jobs, code scripts, notification channels, and trigger snippets directly in the HA sidebar.
- **Native Home Assistant Triggers & Entities**:
  - Automatically syncs `binary_sensor.cron_scheduler_<slug>` and `sensor.cron_scheduler_<slug>` via Supervisor API.
  - Fires `cron_scheduler_triggered` (or custom) HA events so you can build any Home Assistant Automation around a job match.
  - Call any HA service (`notify.*`, `script.*`, `tts.*`, `light.*`) or external webhook/ntfy/Discord/Slack/Telegram.
- **Playwright Chromium Rendering + HTTP/JSON**: Toggle **Render JavaScript / SSR with Headless Chromium** on webpage monitors for client-rendered/SSR-hydrated sites.
- **Generic Python / Bash / Shell Code Runner**: Paste any Python 3 or Bash script directly in the UI. Return JSON `{"matched": true, "summary": "...", "title": "...", "message": "..."}` or use exit codes / stdout rules.
- **Every-5-Minutes & Standard Cron**: Supports `*/5 * * * *`, `@every 5m`, `@hourly`, `@daily`, and full 5-field cron with timezone support.

## Installation in Home Assistant

1. Push this repository to GitHub (or copy `cron_scheduler/` into `/addons/local/cron_scheduler` on Home Assistant).
2. In Home Assistant, go to **Settings → Add-ons → Add-on Store** → **⋮ → Repositories** and add this repo URL (or pick from **Local add-ons**).
3. Click **Install**, configure `timezone` (default `Asia/Kolkata`) and `default_ha_notify_service`, then click **Start**.
4. Open **Cron Scheduler** from your sidebar.

## Note on Cloudflare / Bot-Protected Websites

Playwright Chromium renders JavaScript and SSR pages cleanly, **but** sites protected by Cloudflare anti-bot challenges or CAPTCHAs (such as `in.bookmyshow.com`, which responds with `HTTP 403 Attention Required! | Cloudflare`) cannot be fetched automatically without passing an interactive challenge. This add-on does not bypass CAPTCHAs or anti-bot gates—it detects them cleanly and marks the run as `blocked`.

Plain (non-JS) HTTP and API jobs identify like a regular API client (`User-Agent: PostmanRuntime/...`, `Accept: */*`) rather than the `python-httpx` library default, which many WAFs reject outright. If a page loads in Postman or Insomnia but the job still gets a 403, set the job's **HTTP Client** to `curl`, which uses the same libcurl network stack as Insomnia. Any header you set in **Custom Headers** (including `User-Agent`) overrides the defaults. This is not a challenge bypass: a page that sends a real browser/CAPTCHA challenge is still reported as `blocked`.
