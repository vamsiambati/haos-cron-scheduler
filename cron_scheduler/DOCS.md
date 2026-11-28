# Cron Scheduler & Notifier

Schedule cron jobs every 5 minutes (or any cron schedule), render JS/SSR webpages with headless Chromium (Playwright), run arbitrary Python/Bash code, and trigger native Home Assistant events, entities, and notifications.

## Configuration

| Option | Default | Description |
| --- | --- | --- |
| `timezone` | `Asia/Kolkata` | IANA timezone used when evaluating cron expressions (unless overridden per job). |
| `log_level` | `info` | Uvicorn & scheduler log verbosity (`debug`, `info`, `warning`, `error`). |
| `default_ha_notify_service` | `notify.notify` | Default Home Assistant notification service (e.g., `notify.mobile_app_pixel_8`). |
| `publish_ha_entities` | `true` | Automatically update `binary_sensor.cron_scheduler_<slug>` and `sensor.cron_scheduler_<slug>` in Home Assistant. |
| `fire_ha_events` | `true` | Automatically fire `cron_scheduler_triggered` events in Home Assistant when a job matches. |
| `request_timeout_seconds` | `25` | Default HTTP/Playwright timeout for webpage/API checks. |
| `command_timeout_seconds` | `60` | Default execution timeout for Python/Bash/shell jobs. |

## Job Types

1. **Webpage / HTTP + Playwright JS/SSR Monitor (`http`)**
   - Supports fast HTTP polling OR **Headless Chromium (Playwright)** (`render_js: true`) for client-rendered / SSR-hydrated sites.
   - Optional CSS selector (`css_selector`), `wait_for_selector`, and `wait_ms` post-load delay.
   - Evaluates `contains_all`, `contains_any`, `not_contains`, `regex`, `status_code`, or `content_changed`.

2. **JSON / REST API Poller (`api`)**
   - Fetches JSON and extracts a dot/index path such as `data.shows.0.status` or `items.length`.
   - Evaluates `truthy`, `equals`, `not_equals`, `contains`, `regex`, `gt`, `lt`, `len_gt`, or `content_changed`.

3. **Generic Code / Script Runner (`command`)**
   - Paste **any Python 3 or Bash script** directly in the UI, or run a shell command/file in `/config` or `/share`.
   - **Smart JSON Contract**: If your script prints a JSON line containing `"matched": true|false` (plus optional `"summary"`, `"title"`, `"message"`), the scheduler uses those fields directly!
   - Otherwise evaluates exit code (`exit_zero`, `exit_nonzero`), `stdout_contains`, `stdout_regex`, or `output_changed`.

4. **Reminder (`reminder`)**
   - Fires on the cron schedule—ideal for recurring alerts and HA automation triggers.

## Home Assistant Triggers & Entities

Every job automatically integrates with Home Assistant (when `homeassistant_api: true` is active):

- **Binary Sensor & Sensor Entities**:
  - `binary_sensor.cron_scheduler_<job_slug>` (`on` when matched, `off` otherwise)
  - `sensor.cron_scheduler_<job_slug>` (`matched`, `ok`, `blocked`, or `error` with `summary`, `target`, `last_run`, and `excerpt` attributes)
- **Home Assistant Event Trigger**:
  ```yaml
  trigger:
    - platform: event
      event_type: cron_scheduler_triggered
      event_data:
        job_slug: avengers_doomsday_dolby_cinema
        matched: true
  ```
- **Action Channels**: `ha_notify`, `ha_persistent`, `ha_service` (call any script/light/TTS service), `ha_event`, `webhook`, `ntfy`, `discord`, `slack`, and `telegram`.

## Debugging Runs

Every run keeps a **Request & response details** record, shown under each run in the Runs tab and in a job's **Logs** dialog:

- **HTTP / API jobs:** the request (method, URL, HTTP client, headers sent, with `Authorization`/`Cookie`/API-key values masked), each fetch attempt with its status, size and timing (including Node.js retries), the final response (status, final URL after redirects, all response headers, and the first 4,000 characters of the body), and how the condition was evaluated (mode, keywords, CSS selector matches, extracted text length).
- **Code / command jobs:** the exit code plus stdout and stderr (up to 8,000 characters each).

Keyword conditions need a body, so a `HEAD` request with a keyword condition is reported as an error telling you to switch to `GET`.

## Cron Expression Syntax

Supports standard 5-field cron expressions (`minute hour dom month dow`) plus macros and `@every` intervals:
- `*/5 * * * *` or `@every 5m` — Every 5 minutes
- `0 9 * * 1-5` — Weekdays at 09:00
- `@hourly`, `@daily`, `@weekly`, `@monthly`

## Important Note on Cloudflare / Anti-Bot Websites

Playwright Chromium renders JavaScript-heavy pages, but Cloudflare commonly blocks headless Chromium (for example `in.bookmyshow.com` answers it with `HTTP 403 Attention Required! | Cloudflare`). Interactive CAPTCHA / Turnstile challenges are never solved; such runs are recorded as `blocked` and can notify you or trigger an HA error automation when `notify_on_error` is enabled.

Plain (non-JS) HTTP and API jobs identify like a regular API client (`User-Agent: PostmanRuntime/...`, `Accept: */*`) rather than the `python-httpx` library default, which many WAFs reject outright. Some Cloudflare-protected sites (including `in.bookmyshow.com`) also reject Python's TLS fingerprint and headless Chromium while accepting Node.js's, which is why a page can load in Postman but return 403 from Python. So the default **HTTP Client** (`Auto`) sends plain requests through Node's built-in HTTPS stack (the Playwright driver's bundled Node binary, or `NODE_BINARY`), falling back to httpx if Node itself fails, and an httpx fetch that comes back as a Cloudflare block page is retried once with Node.js. **Render JavaScript** fetches are not retried (a non-rendered page would confuse change detection). Run summaries start with the fetcher used, e.g. `[node]`, `[JS]` or `[node, after httpx was blocked]`. For server-rendered pages like BookMyShow, leave Render JavaScript off. Any header you set in **Custom Headers** (including `User-Agent`) overrides the defaults. Interactive CAPTCHA / JavaScript challenge pages are not solved; those runs are still reported as `blocked`.
