"""Starter cron job templates for quick setup in the UI."""

from __future__ import annotations

from typing import Any, Dict, List
from pathlib import Path

# Ready-to-edit scripts used by built-in templates (kept as real files so they can be tested directly).
_BMS_SHOWTIME_SCRIPT = (Path(__file__).resolve().parent / "scripts" / "bms_showtime_watch.py").read_text(encoding="utf-8")
_BULLIONS_RATE_SCRIPT = (Path(__file__).resolve().parent / "scripts" / "bullions_rate_watch.py").read_text(encoding="utf-8")


def get_job_templates(default_tz: str = "UTC") -> List[Dict[str, Any]]:
    return [
        {
            "id": "webpage_js_monitor",
            "name": "Webpage Keyword Monitor (with JS/SSR Rendering)",
            "badge": "Playwright Chromium",
            "summary": "Check a JS-rendered or SSR webpage every 5 minutes using headless Chromium and notify when keywords appear.",
            "payload": {
                "name": "Ticket / Restock Watch",
                "description": "Renders webpage with Chromium every 5 minutes and checks for availability keywords.",
                "enabled": True,
                "job_type": "http",
                "cron_expr": "*/5 * * * *",
                "timezone": default_tz,
                "config": {
                    "url": "https://example.com/events/showtimes",
                    "method": "GET",
                    "render_js": True,
                    "wait_ms": 2000,
                    "css_selector": "",
                    "match_mode": "contains_all",
                    "match_value": "Available, Book Now",
                    "case_sensitive": False,
                },
                "notify_on": "match",
                "notify_on_error": False,
                "cooldown_minutes": 60,
                "channel_ids": [],
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "cron_scheduler_triggered",
                "message_title": "Available: {{job_name}}",
                "message_template": "{{summary}}\nOpen: {{target}}\nChecked at: {{timestamp}}",
            },
        },
        {
            "id": "bms_showtime_script",
            "name": "Movie Showtime Watch (BookMyShow, Python)",
            "badge": "Python 3",
            "summary": "Alerts when a movie opens for booking in a chosen format (e.g. Avengers: Doomsday in DOLBY CINEMA) on chosen dates. Reads BookMyShow's show data per date, so it is not fooled by format names in the page's terms text.",
            "payload": {
                "name": "Avengers Doomsday - DOLBY CINEMA (17-20 Dec)",
                "description": "Checks ALLU Cinemas Kokapet for bookable Doomsday DOLBY CINEMA shows on 17-20 Dec. Edit the settings at the top of the script.",
                "enabled": False,
                "job_type": "command",
                "cron_expr": "*/10 * * * *",
                "timezone": default_tz,
                "config": {
                    "runtime": "python",
                    "script": _BMS_SHOWTIME_SCRIPT,
                    "match_mode": "exit_zero",
                    "match_value": "",
                    "timeout_seconds": 300,
                },
                "notify_on": "match",
                "notify_on_error": False,
                "cooldown_minutes": 60,
                "channel_ids": [],
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "cron_scheduler_triggered",
                "message_title": "{{#if matched}}Tickets Opened{{else}}Tickets Not Opened{{/if}}: {{job_name}}",
                "message_template": "{{summary}}\n\nBook here: {{target}}",
            },
        },
        {
            "id": "bullions_rate_script",
            "name": "Bullions.co.in Gold & Silver Scraper (Python)",
            "badge": "Python 3",
            "summary": "Scrapes daily 24K/22K/18K gold and 999 silver rates from bullions.co.in (India or any city) and emits a JSON payload for a POST webhook.",
            "payload": {
                "name": "Bullions Gold & Silver Rates (India)",
                "description": "Scrapes bullions.co.in rates and prepares a friendly summary for Telegram plus {{payload}} JSON for a POST webhook.",
                "enabled": False,
                "job_type": "command",
                "cron_expr": "0 9 * * *",
                "timezone": default_tz,
                "config": {
                    "runtime": "python",
                    "script": _BULLIONS_RATE_SCRIPT,
                    "match_mode": "exit_zero",
                    "match_value": "",
                    "timeout_seconds": 60,
                },
                "notify_on": "match",
                "notify_on_error": True,
                "cooldown_minutes": 0,
                "channel_ids": [],
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "cron_scheduler_triggered",
                "message_title": "{{job_name}}",
                "message_template": "{{summary}}\n\nSource: {{target}}",
            },
        },
        {
            "id": "inline_python_code",
            "name": "Custom Python Script (Generic Code Runner)",
            "badge": "Python 3",
            "summary": "Run any Python code on a cron schedule. Return JSON {\"matched\": true, \"summary\": \"...\"} to trigger HA events & notifications.",
            "payload": {
                "name": "Custom Python Monitor",
                "description": "Runs inline Python code every 5 minutes and emits structured match results.",
                "enabled": True,
                "job_type": "command",
                "cron_expr": "*/5 * * * *",
                "timezone": default_tz,
                "config": {
                    "runtime": "python",
                    "script": (
                        "import json, os, urllib.request\n\n"
                        "# Replace with any logic, API call, or local /config check\n"
                        "with urllib.request.urlopen('https://httpbin.org/json', timeout=10) as resp:\n"
                        "    data = json.loads(resp.read().decode())\n\n"
                        "title = data.get('slideshow', {}).get('title', '')\n"
                        "print(json.dumps({\n"
                        "    'matched': bool(title),\n"
                        "    'summary': f'Fetched title: {title}',\n"
                        "    'title': 'Python Job Alert',\n"
                        "    'message': f'Result from {os.environ.get(\"SCHEDULER_JOB_NAME\")}: {title}'\n"
                        "}))"
                    ),
                    "match_mode": "exit_zero",
                    "match_value": "",
                    "timeout_seconds": 30,
                },
                "notify_on": "match",
                "notify_on_error": True,
                "cooldown_minutes": 30,
                "channel_ids": [],
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "cron_scheduler_triggered",
                "message_title": "{{job_name}}",
                "message_template": "{{summary}}\n{{excerpt}}",
            },
        },
        {
            "id": "json_api_poller",
            "name": "JSON / REST API Poller",
            "badge": "JSON API",
            "summary": "Poll a JSON endpoint every 15 minutes and trigger when a nested field changes or matches.",
            "payload": {
                "name": "HA Release Watcher",
                "description": "Polls GitHub releases API and alerts when a new tag appears.",
                "enabled": True,
                "job_type": "api",
                "cron_expr": "*/15 * * * *",
                "timezone": default_tz,
                "config": {
                    "url": "https://api.github.com/repos/home-assistant/core/releases/latest",
                    "method": "GET",
                    "json_path": "tag_name",
                    "match_mode": "content_changed",
                    "match_value": "",
                    "case_sensitive": False,
                },
                "notify_on": "match",
                "notify_on_error": False,
                "cooldown_minutes": 60,
                "channel_ids": [],
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "cron_scheduler_triggered",
                "message_title": "API Update: {{job_name}}",
                "message_template": "{{summary}}\nEndpoint: {{target}}",
            },
        },
        {
            "id": "ha_daily_reminder",
            "name": "Recurring Home Assistant Reminder",
            "badge": "Reminder",
            "summary": "Send a scheduled notification & trigger an HA event (e.g. every Tuesday at 8 PM).",
            "payload": {
                "name": "Bin Night Reminder",
                "description": "Reminds you every Tuesday at 20:00.",
                "enabled": True,
                "job_type": "reminder",
                "cron_expr": "0 20 * * 2",
                "timezone": default_tz,
                "config": {
                    "reminder_message": "Reminder: Take out the bins tonight!",
                },
                "notify_on": "always",
                "notify_on_error": False,
                "cooldown_minutes": 0,
                "channel_ids": [],
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "cron_scheduler_triggered",
                "message_title": "{{job_name}}",
                "message_template": "{{summary}}",
            },
        },
    ]
