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

   **Several URLs in one job (HTTP and API):** enter one URL per line in **Target URL(s)**. Each URL is checked in turn
   with the same condition, and the job triggers when **ANY** (default) or **ALL** of them match. The summary shows a
   verdict per URL (for example `2/4 URLs matched (trigger on ANY): ✓ 20261217, ✗ 20261218, …`) and each URL's full
   result is in the run details. In notification templates `{{target}}` is the first matching URL (a single link, so
   it works as the tap/click action) and `{{targets}}` lists every matching URL, one per line. If a URL fails and the
   job did not match, the run is reported as `error`/`blocked`, so *notify on error* and the HA entity show it. With
   *Content Changed*, each page is fingerprinted separately: the summary marks the page(s) that changed (`Δ`), editing
   the URL list starts a fresh baseline instead of alerting, and a run where any URL failed keeps the previous baseline.

3. **Generic Code / Script Runner (`command`)**
   - Paste **any Python 3 or Bash script** directly in the UI, or run a shell command/file in `/config` or `/share`.
   - **Smart JSON Contract**: If your script prints a JSON line containing `"matched": true|false` (plus optional `"summary"`, `"title"`, `"message"`), the scheduler uses those fields directly!
   - Otherwise evaluates exit code (`exit_zero`, `exit_nonzero`), `stdout_contains`, `stdout_regex`, or `output_changed`.
   - Scripts get `SCHEDULER_NODE_BINARY` and `SCHEDULER_NODE_FETCH` in their environment, so they can fetch
     Cloudflare-protected pages through the same Node.js client as HTTP jobs (see the BookMyShow template's `fetch()`).
   - **Movie Showtime Watch (BookMyShow, Python)** template: alerts when a movie opens for booking in a given format on
     given dates (default: *Avengers: Doomsday* in DOLBY CINEMA at ALLU Cinemas Kokapet, 17–20 Dec). It reads the show
     list BookMyShow embeds in each date's page rather than the page text (format names like "DOLBY CINEMA" also appear
     in the cinema's terms on every page, and unknown pages redirect to a homepage full of promotions), ignores dates
     BookMyShow redirects away from, and only counts shows that are not greyed out. Edit `VENUE_URL`, `DATES`, `MOVIE`,
     `FORMAT` and `REQUIRE_SEATS` at the top of the script.

4. **Reminder (`reminder`)**
   - Fires on the cron schedule—ideal for recurring alerts and HA automation triggers.

## Home Assistant Triggers & Entities

Each job has its own **Home Assistant Triggers & Entities** settings (active when `homeassistant_api: true` and the global `publish_ha_entities` / `fire_ha_events` add-on options are enabled). They are separate from notification channels such as Telegram—disabling them does not stop the job or its notifications.

### 1. Sync HA entities (`binary_sensor.cron_scheduler_*` & `sensor.cron_scheduler_*`)
When enabled, every run creates or updates two live entities in Home Assistant (**Settings → Devices & services → Entities** / **Developer tools → States**):
- **`binary_sensor.cron_scheduler_<job_slug>`**: `on` when `matched` is true, `off` otherwise (`device_class` is `problem` on `error`/`blocked`, otherwise `running`).
- **`sensor.cron_scheduler_<job_slug>`**: `matched`, `ok`, `blocked`, or `error`.
- **Attributes on both entities**: `friendly_name`, `job_id`, `job_type`, `cron_expr`, `status`, `matched`, `summary` (up to 255 chars), `target` (up to 255 chars), `last_run`, and `excerpt` (up to 500 chars).
- **Automatic cleanup**: Unchecking **Sync HA entities** or deleting the job automatically removes both entities from Home Assistant (`DELETE /core/api/states/...`).
- **When to use it**: Leave it **on** to show job status on Home Assistant dashboards or trigger automations when a state changes (e.g. `binary_sensor.cron_scheduler_<slug>` changing from `off` to `on`). Turn it **off** if you only want Telegram/notification alerts and no extra entities in Home Assistant.

### 2. Fire HA Automation Event on match & HA Event Type
When enabled, the add-on emits an event on the Home Assistant event bus (default event type: `cron_scheduler_triggered`, customizable per job via **HA Event Type**) **only when**:
- the job matches (`matched: true`), **or**
- the run ends in `error`/`blocked` and **Also notify if check errors or gets blocked** is enabled, **or**
- you click **Test** on the job.

- **Event payload**: `job_id`, `job_name`, `job_slug`, `job_type`, `status`, `matched`, `notified`, `summary`, `target`, `excerpt` (up to 500 chars), and `timestamp`.
- **Difference from Sync HA entities**: **Sync HA entities** updates sensor entities on **every run** (`off`/`on`/`ok`/`matched`), whereas **Fire HA Automation Event on match** creates no entities and fires only when a match occurs—so HA Automations can react on every matching run (not just `off` → `on` transitions).
- **Automation trigger examples**:
  ```yaml
  # Option A: Event trigger (fires on every match)
  trigger:
    - platform: event
      event_type: cron_scheduler_triggered
      event_data:
        job_slug: avengers_doomsday_dolby_cinema
        matched: true

  # Option B: Binary sensor state trigger (fires when Sync HA entities changes off -> on)
  trigger:
    - platform: state
      entity_id: binary_sensor.cron_scheduler_avengers_doomsday_dolby_cinema
      to: "on"
  ```

### 3. Notification Channels & Conditional Templates
- **Action Channels**: `ha_notify`, `ha_persistent`, `ha_service` (call any script/light/TTS service), `ha_event`, `webhook`, `ntfy`, `discord`, `slack`, and `telegram`.
- **Custom Webhook Headers & Body**: `webhook` channels support `GET` or `POST` and accept optional default **Headers (JSON)** (and **Body (JSON or Text)** for `POST`) when created; checking a `webhook` channel in a job's **Notification Settings** reveals per-job **Headers** (and **Body** for `POST`) overrides. Both support `{{...}}` placeholders (`{{title}}`, `{{message}}`, `{{summary}}`, `{{payload}}`, `{{matched}}`, `{{target}}`, `{{job_name}}`, `{{job_slug}}`, `{{timestamp}}`, and `{{#if matched}}...{{/if}}`), including JSON bodies with unquoted `{{matched}}` booleans or multiline `{{summary}}` values. `GET` webhooks send headers only and no request body.
- **Conditional Notification Templates**: Notification Title and Body support `{{#if matched}}...{{else}}...{{/if}}` (or any context key such as `error`, `target`) alongside `{{job_name}}`, `{{summary}}`, `{{target}}`, `{{status}}`, and `{{timestamp}}` (e.g. `{{#if matched}}Tickets Opened{{else}}Tickets Not Opened{{/if}}: {{job_name}}`). Press **Enter** in the UI Notification Body box for line breaks (actual `\n` newline characters emitted by scripts are also preserved in Telegram).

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
