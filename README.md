# Cron Scheduler & Notifier — Home Assistant Add-on

A generic Home Assistant OS add-on to schedule cron jobs (every 5 minutes or any cron schedule), run arbitrary Python/Bash code, monitor HTTP or Playwright-rendered JS/SSR pages, publish Home Assistant entity states & event triggers, and dispatch multi-channel notifications.

## Highlights

- **Home Assistant Ingress UI**: Manage jobs, code scripts, notification channels, and trigger snippets directly in the HA sidebar.
- **Native Home Assistant Triggers & Entities**:
  - Automatically syncs `binary_sensor.cron_scheduler_<slug>` and `sensor.cron_scheduler_<slug>` via Supervisor API.
  - Fires `cron_scheduler_triggered` (or custom) HA events so you can build any Home Assistant Automation around a job match.
  - Call any HA service (`notify.*`, `script.*`, `tts.*`, `light.*`) or external webhook/ntfy/Discord/Slack/Telegram.
- **Playwright Chromium Rendering + HTTP/JSON**: Toggle **Render JavaScript / SSR with Headless Chromium** on webpage monitors for client-rendered/SSR-hydrated sites.
- **Several URLs per job**: put one URL per line in an HTTP/API job and trigger when ANY or ALL of them match, with a per-URL verdict in the summary.
- **Debuggable runs**: every run stores the request, each fetch attempt, the response (status, headers, body excerpt) and how the condition was evaluated.
- **Movie Showtime Watch template**: a ready-to-edit Python job that alerts when a movie opens on BookMyShow in a chosen format (e.g. DOLBY CINEMA) on chosen dates.
- **Generic Python / Bash / Shell Code Runner**: Paste any Python 3 or Bash script directly in the UI. Return JSON `{"matched": true, "summary": "...", "title": "...", "message": "..."}` or use exit codes / stdout rules.
- **Every-5-Minutes & Standard Cron**: Supports `*/5 * * * *`, `@every 5m`, `@hourly`, `@daily`, and full 5-field cron with timezone support.

## Installation in Home Assistant

1. Push this repository to GitHub (or copy `cron_scheduler/` into `/addons/local/cron_scheduler` on Home Assistant).
2. In Home Assistant, go to **Settings → Add-ons → Add-on Store** → **⋮ → Repositories** and add this repo URL (or pick from **Local add-ons**).
3. Click **Install**, configure `timezone` (default `Asia/Kolkata`) and `default_ha_notify_service`, then click **Start**.
4. Open **Cron Scheduler** from your sidebar.

## Note on Cloudflare / Bot-Protected Websites

Playwright Chromium renders JavaScript-heavy pages, but Cloudflare commonly blocks headless Chromium (for example `in.bookmyshow.com` answers it with `HTTP 403 Attention Required! | Cloudflare`). Interactive CAPTCHA / Turnstile challenges are never solved; such runs are recorded as `blocked` and can notify you or trigger an HA error automation when `notify_on_error` is enabled.

Plain (non-JS) HTTP and API jobs identify like a regular API client (`User-Agent: PostmanRuntime/...`, `Accept: */*`) rather than the `python-httpx` library default, which many WAFs reject outright. Some Cloudflare-protected sites (including `in.bookmyshow.com`) also reject Python's TLS fingerprint and headless Chromium while accepting Node.js's, which is why a page can load in Postman but return 403 from Python. So the default **HTTP Client** (`Auto`) sends plain requests through Node's built-in HTTPS stack (the Playwright driver's bundled Node binary, or `NODE_BINARY`), falling back to httpx if Node itself fails, and an httpx fetch that comes back as a Cloudflare block page is retried once with Node.js. **Render JavaScript** fetches are not retried (a non-rendered page would confuse change detection). Run summaries start with the fetcher used, e.g. `[node]`, `[JS]` or `[node, after httpx was blocked]`. For server-rendered pages like BookMyShow, leave Render JavaScript off. Any header you set in **Custom Headers** (including `User-Agent`) overrides the defaults. Interactive CAPTCHA / JavaScript challenge pages are not solved; those runs are still reported as `blocked`.
