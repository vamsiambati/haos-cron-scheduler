"""Automated unit and integration tests for WatchAlert."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.cron_utils import CronSchedule, next_n_runs, slugify_name
from app.main import create_app
from app.scheduler_engine import JobExecutor, build_request_headers, find_node_binary

HAS_NODE = find_node_binary() is not None


class MockServerState:
    html_body = "<html><body><h1>Allu Cinemas</h1><p>Coming Soon</p></body></html>"
    html_status = 200
    json_payload: Dict[str, Any] = {"data": {"shows": [{"format": "DOLBY CINEMA", "available": False}]}}
    received_webhooks: List[Dict[str, Any]] = []
    received_ha_calls: List[Dict[str, Any]] = []
    received_ha_states: List[Dict[str, Any]] = []
    deleted_ha_states: List[str] = []
    received_ha_events: List[Dict[str, Any]] = []
    last_page_headers: Dict[str, str] = {}


class _MockHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/redirect-cross":
            # 127.0.0.1 -> localhost is a different origin, so credentials must be dropped on the hop.
            port = self.server.server_port
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{port}/page")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/page2":
            body = b"<html><body><p>Sold Out</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/page":
            MockServerState.last_page_headers = {k.lower(): v for k, v in self.headers.items()}
            body = MockServerState.html_body.encode("utf-8")
            self.send_response(MockServerState.html_status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/shows":
            body = json.dumps(MockServerState.json_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/core/api/services":
            body = json.dumps([
                {"domain": "notify", "services": {"notify": {}, "mobile_app_phone": {}}},
                {"domain": "persistent_notification", "services": {"create": {}}},
            ]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_DELETE(self) -> None:  # noqa: N802
        if self.path.startswith("/core/api/states/"):
            MockServerState.deleted_ha_states.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(raw)
        if self.path == "/webhook":
            MockServerState.received_webhooks.append(data)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
        elif self.path.startswith("/core/api/services/"):
            MockServerState.received_ha_calls.append({"path": self.path, "payload": data})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")
        elif self.path.startswith("/core/api/states/"):
            MockServerState.received_ha_states.append({"path": self.path, "payload": data})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        elif self.path.startswith("/core/api/events/"):
            MockServerState.received_ha_events.append({"path": self.path, "payload": data})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(404)
            self.end_headers()

    def do_DELETE(self) -> None:  # noqa: N802
        if self.path.startswith("/core/api/states/"):
            MockServerState.deleted_ha_states.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(404)
            self.end_headers()


class CronUtilsTests(unittest.TestCase):
    def test_parse_and_every_alias(self) -> None:
        sched = CronSchedule.parse("@every 5m")
        self.assertEqual(sched.minutes, {0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55})

        runs = next_n_runs("@every 5m", "Asia/Kolkata", count=3, start=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(len(runs), 3)
        self.assertEqual((runs[1] - runs[0]).total_seconds(), 300)
        self.assertEqual((runs[2] - runs[1]).total_seconds(), 300)

    def test_named_weekdays_and_slugs(self) -> None:
        runs = next_n_runs("0 9 * * mon-fri", "Asia/Kolkata", count=3, start=datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(len(runs), 3)
        for dt in runs:
            self.assertEqual(dt.hour, 9)
            self.assertEqual(dt.minute, 0)
            self.assertIn(dt.weekday(), {0, 1, 2, 3, 4})

        self.assertEqual(slugify_name("Avengers Doomsday - Dolby Cinema!"), "avengers_doomsday_dolby_cinema")

    def test_macros_and_validation(self) -> None:
        self.assertEqual(CronSchedule.parse("@hourly").minutes, {0})
        self.assertEqual(CronSchedule.parse("@daily").hours, {0})
        with self.assertRaises(ValueError):
            CronSchedule.parse("invalid cron")
        with self.assertRaises(ValueError):
            CronSchedule.parse("61 * * * *")
        with self.assertRaises(ValueError):
            CronSchedule.parse("@every 0m")


class SchedulerIntegrationTests(unittest.TestCase):
    server: HTTPServer
    thread: threading.Thread
    base_url: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), _MockHandler)
        port = cls.server.server_port
        cls.base_url = f"http://127.0.0.1:{port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        MockServerState.html_body = "<html><body><h1>Allu Cinemas</h1><p>Coming Soon</p></body></html>"
        MockServerState.html_status = 200
        MockServerState.json_payload = {"data": {"shows": [{"format": "DOLBY CINEMA", "available": False}]}}
        MockServerState.received_webhooks.clear()
        MockServerState.received_ha_calls.clear()
        MockServerState.received_ha_states.clear()
        MockServerState.received_ha_events.clear()

        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_scheduler.db")
        os.environ["HA_SUPERVISOR_URL"] = self.base_url
        os.environ["SUPERVISOR_TOKEN"] = "test-supervisor-token"

        app = create_app(db_path=self.db_path, start_scheduler=False)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        self.tmpdir.cleanup()
        os.environ.pop("HA_SUPERVISOR_URL", None)
        os.environ.pop("SUPERVISOR_TOKEN", None)

    def test_full_lifecycle_http_playwright_python_and_ha_triggers(self) -> None:
        # 1. Health, templates, HA service discovery, static UI serving
        health = self.client.get("/api/health").json()
        self.assertEqual(health["status"], "ok")
        self.assertTrue(health["supervisor_connected"])

        html_page = self.client.get("/")
        self.assertEqual(html_page.status_code, 200)
        self.assertIn("WatchAlert", html_page.text)

        tpls = self.client.get("/api/templates").json()
        self.assertGreaterEqual(len(tpls), 5)

        ha_svcs = self.client.get("/api/ha/services").json()
        self.assertTrue(ha_svcs["available"])
        self.assertIn("notify.mobile_app_phone", ha_svcs["services"])

        # 2. Add Webhook + HA Service channels
        wh_resp = self.client.post(
            "/api/channels",
            json={
                "name": "Local Webhook",
                "channel_type": "webhook",
                "enabled": True,
                "is_default": True,
                "config": {"url": f"{self.base_url}/webhook"},
            },
        )
        self.assertEqual(wh_resp.status_code, 201)
        wh_id = wh_resp.json()["id"]

        svc_resp = self.client.post(
            "/api/channels",
            json={
                "name": "HA Script Action",
                "channel_type": "ha_service",
                "enabled": True,
                "is_default": True,
                "config": {
                    "service": "script.cinema_alert",
                    "service_data": {"alert_title": "{{title}}", "alert_msg": "{{summary}}"},
                },
            },
        )
        self.assertEqual(svc_resp.status_code, 201)

        test_res = self.client.post(f"/api/channels/{wh_id}/test").json()
        self.assertTrue(test_res["ok"])
        MockServerState.received_webhooks.clear()

        # 3. Create HTTP monitor job (every 5 minutes)
        job_resp = self.client.post(
            "/api/jobs",
            json={
                "name": "Dolby Cinema Check",
                "description": "Watch for Avengers Doomsday Dolby Cinema",
                "enabled": True,
                "job_type": "http",
                "cron_expr": "*/5 * * * *",
                "timezone": "Asia/Kolkata",
                "config": {
                    "url": f"{self.base_url}/page",
                    "method": "GET",
                    "match_mode": "contains_all",
                    "match_value": "Avengers Doomsday, DOLBY CINEMA",
                },
                "notify_on": "match",
                "notify_on_error": False,
                "cooldown_minutes": 60,
                "publish_ha_entity": True,
                "fire_ha_event": True,
                "ha_event_name": "watchalert_triggered",
            },
        )
        self.assertEqual(job_resp.status_code, 201)
        job_data = job_resp.json()
        job_id = job_data["id"]
        self.assertEqual(job_data["ha_binary_sensor"], "binary_sensor.watchalert_dolby_cinema_check")

        # Run 1: No match -> updates HA entities to off/ok, does NOT notify or fire match event
        run1 = self.client.post(f"/api/jobs/{job_id}/run").json()
        self.assertEqual(run1["status"], "ok")
        self.assertFalse(run1["matched"])
        self.assertFalse(run1["notified"])
        self.assertEqual(len(MockServerState.received_ha_states), 2)
        self.assertEqual(MockServerState.received_ha_states[0]["payload"]["state"], "off")
        self.assertEqual(len(MockServerState.received_ha_events), 0)

        # Run 2: Keywords appear -> matches, notifies HA notify + script + webhook, sets HA binary_sensor=on & fires HA event!
        MockServerState.html_body = "<html><body>Avengers Doomsday - DOLBY CINEMA - Book Now</body></html>"
        run2 = self.client.post(f"/api/jobs/{job_id}/run").json()
        self.assertEqual(run2["status"], "matched")
        self.assertTrue(run2["matched"])
        self.assertTrue(run2["notified"])
        self.assertEqual(len(MockServerState.received_webhooks), 1)
        self.assertTrue(any(c["path"] == "/core/api/services/notify/notify" for c in MockServerState.received_ha_calls))
        self.assertTrue(any(c["path"] == "/core/api/services/script/cinema_alert" for c in MockServerState.received_ha_calls))
        self.assertEqual(len(MockServerState.received_ha_events), 1)
        self.assertEqual(MockServerState.received_ha_events[0]["path"], "/core/api/events/watchalert_triggered")
        self.assertEqual(MockServerState.received_ha_events[0]["payload"]["job_slug"], "dolby_cinema_check")

        # Run 3: Within 60m cooldown -> matches again, does NOT duplicate webhook notification
        run3 = self.client.post(f"/api/jobs/{job_id}/run").json()
        self.assertTrue(run3["matched"])
        self.assertFalse(run3["notified"])
        self.assertEqual(len(MockServerState.received_webhooks), 1)

        # Run 4: Anti-bot Cloudflare 403 -> flagged cleanly as 'blocked'
        MockServerState.html_status = 403
        MockServerState.html_body = "<title>Attention Required! | Cloudflare</title>"
        run4 = self.client.post(f"/api/jobs/{job_id}/run").json()
        self.assertEqual(run4["status"], "blocked")
        self.assertFalse(run4["matched"])
        self.assertFalse(run4["notified"])

        # 4. Playwright SSR render_js=True path (mocking _fetch_playwright to verify selector + condition pipeline)
        js_job = self.client.post(
            "/api/jobs",
            json={
                "name": "SSR Page Watch",
                "enabled": True,
                "job_type": "http",
                "cron_expr": "@every 5m",
                "timezone": "UTC",
                "config": {
                    "url": "https://example.com/ssr",
                    "render_js": True,
                    "css_selector": ".showtimes",
                    "match_mode": "contains_all",
                    "match_value": "DOLBY CINEMA",
                },
                "cooldown_minutes": 0,
            },
        ).json()
        with patch(
            "app.scheduler_engine.JobExecutor._fetch_playwright",
            new=AsyncMock(return_value=(200, {"content-type": "text/html"}, "<div class='showtimes'>Avengers Doomsday DOLBY CINEMA</div>")),
        ):
            js_run = self.client.post(f"/api/jobs/{js_job['id']}/run").json()
            self.assertEqual(js_run["status"], "matched")
            self.assertIn("[JS]", js_run["summary"])
            self.assertTrue(js_run["notified"])

        # 5. Inline Python Code Runner with structured JSON output contract
        py_job = self.client.post(
            "/api/jobs",
            json={
                "name": "Python JSON Script",
                "enabled": True,
                "job_type": "command",
                "cron_expr": "*/5 * * * *",
                "timezone": "UTC",
                "config": {
                    "runtime": "python",
                    "script": (
                        "import json, os\n"
                        "print(json.dumps({\n"
                        "  'matched': True,\n"
                        "  'summary': 'Custom Python detected ticket drop',\n"
                        "  'title': 'Python Custom Title',\n"
                        "  'message': 'Env job: ' + os.environ.get('SCHEDULER_JOB_NAME', '')\n"
                        "}))"
                    ),
                },
                "cooldown_minutes": 0,
            },
        ).json()
        MockServerState.received_webhooks.clear()
        py_run = self.client.post(f"/api/jobs/{py_job['id']}/run").json()
        self.assertEqual(py_run["status"], "matched")
        self.assertEqual(py_run["summary"], "Custom Python detected ticket drop")
        self.assertTrue(py_run["notified"])
        self.assertEqual(MockServerState.received_webhooks[0]["title"], "Python Custom Title")
        self.assertIn("Python JSON Script", MockServerState.received_webhooks[0]["message"])

        # 6. Inline Bash Code Runner
        bash_job = self.client.post(
            "/api/jobs",
            json={
                "name": "Bash Script Check",
                "enabled": True,
                "job_type": "command",
                "cron_expr": "0 * * * *",
                "timezone": "UTC",
                "config": {
                    "runtime": "bash",
                    "script": "echo 'haos-bash-ok'",
                    "match_mode": "stdout_contains",
                    "match_value": "haos-bash-ok",
                },
                "cooldown_minutes": 0,
            },
        ).json()
        bash_run = self.client.post(f"/api/jobs/{bash_job['id']}/run").json()
        self.assertEqual(bash_run["status"], "matched")
        self.assertTrue(bash_run["notified"])

        # 7. JSON API job
        api_job = self.client.post(
            "/api/jobs",
            json={
                "name": "API Availability",
                "enabled": True,
                "job_type": "api",
                "cron_expr": "*/10 * * * *",
                "timezone": "UTC",
                "config": {
                    "url": f"{self.base_url}/api/shows",
                    "json_path": "data.shows.0.available",
                    "match_mode": "equals",
                    "match_value": "True",
                },
                "cooldown_minutes": 0,
            },
        ).json()
        MockServerState.json_payload["data"]["shows"][0]["available"] = True
        api_run = self.client.post(f"/api/jobs/{api_job['id']}/run").json()
        self.assertEqual(api_run["status"], "matched")
        self.assertTrue(api_run["notified"])

        # 8. Toggle & run history
        toggled = self.client.post(f"/api/jobs/{bash_job['id']}/toggle").json()
        self.assertFalse(toggled["enabled"])
        self.assertIsNone(toggled["next_run_at"])

        runs = self.client.get(f"/api/jobs/{job_id}/runs").json()
        self.assertEqual(len(runs), 4)

    def test_plain_http_clients_send_api_client_headers(self) -> None:
        executor = JobExecutor(db=None, dispatcher=None)  # type: ignore[arg-type]
        for client in ("httpx", "node") if HAS_NODE else ("httpx",):
            with self.subTest(client=client):
                MockServerState.last_page_headers = {}
                job = {"config": {"url": f"{self.base_url}/page", "http_client": client,
                                  "match_mode": "contains_all", "match_value": "Coming Soon"}}
                result = asyncio.run(executor._run_http(job))
                self.assertEqual(result.status, "matched", result.summary)
                ua = MockServerState.last_page_headers.get("user-agent", "")
                self.assertTrue(ua.startswith("PostmanRuntime/"), ua)
                self.assertNotIn("python-httpx", ua)

        MockServerState.last_page_headers = {}
        job = {"config": {"url": f"{self.base_url}/page", "http_client": "node" if HAS_NODE else "httpx",
                          "headers": {"user-agent": "MyAgent/1.0", "X-Test": "yes"}}}
        asyncio.run(executor._run_http(job))
        self.assertEqual(MockServerState.last_page_headers.get("user-agent"), "MyAgent/1.0")
        self.assertEqual(MockServerState.last_page_headers.get("x-test"), "yes")

        merged = build_request_headers({"USER-AGENT": "X"})
        self.assertEqual([k for k in merged if k.lower() == "user-agent"], ["USER-AGENT"])

    def test_fetcher_fallbacks_and_summary_labels(self) -> None:
        executor = JobExecutor(db=None, dispatcher=None)  # type: ignore[arg-type]
        cf_page = "<html><title>Attention Required! | Cloudflare</title>Sorry, you have been blocked</html>"
        ok_page = "<html><body><p>Coming Soon</p></body></html>"
        base = {"url": f"{self.base_url}/page", "match_mode": "contains_all", "match_value": "Coming Soon"}

        def mocks():
            return (AsyncMock(return_value=(403, {"server": "cloudflare"}, cf_page)),
                    AsyncMock(return_value=(200, {"content-type": "text/html"}, ok_page)))

        with patch("app.scheduler_engine.find_node_binary", return_value="/fake/node"):
            # httpx blocked -> retried once with Node.js.
            blocked, ok = mocks()
            with patch.object(executor, "_fetch_httpx", blocked), patch.object(executor, "_fetch_node", ok):
                result = asyncio.run(executor._run_http({"config": {**base, "http_client": "httpx"}}))
            self.assertEqual(result.status, "matched", result.summary)
            self.assertTrue(result.summary.startswith("[node, after httpx was blocked] "), result.summary)

            # Render JS blocked -> stays blocked (no non-rendered substitute), with a hint; Node never called.
            blocked, ok = mocks()
            with patch.object(executor, "_fetch_playwright", blocked), patch.object(executor, "_fetch_node", ok):
                result = asyncio.run(executor._run_http({"config": {**base, "render_js": True}}))
            self.assertEqual(result.status, "blocked")
            self.assertTrue(result.summary.startswith("[JS] HTTP 403"), result.summary)
            self.assertIn("turn off Render JavaScript", result.summary)
            self.assertIsNone(result.content_hash)
            ok.assert_not_awaited()

            # Node blocked -> reported as blocked, no retry loop.
            blocked, ok = mocks()
            with patch.object(executor, "_fetch_node", blocked), patch.object(executor, "_fetch_httpx", ok):
                result = asyncio.run(executor._run_http({"config": {**base, "http_client": "node"}}))
            self.assertEqual(result.status, "blocked")
            self.assertTrue(result.summary.startswith("[node] HTTP 403"), result.summary)
            blocked.assert_awaited_once()
            ok.assert_not_awaited()

            # Auto picked Node and Node crashed -> falls back to httpx.
            failing = AsyncMock(side_effect=RuntimeError("Node fetch failed: boom"))
            _, ok = mocks()
            with patch.object(executor, "_fetch_node", failing), patch.object(executor, "_fetch_httpx", ok):
                result = asyncio.run(executor._run_http({"config": {**base}}))
            self.assertEqual(result.status, "matched", result.summary)
            self.assertTrue(result.summary.startswith("[httpx, after node failed] "), result.summary)

            # Explicit Node that crashes -> error surfaces (no silent switch).
            failing = AsyncMock(side_effect=RuntimeError("Node fetch failed: boom"))
            with patch.object(executor, "_fetch_node", failing):
                result = asyncio.run(executor._run_http({"config": {**base, "http_client": "node"}}))
            self.assertEqual(result.status, "error")
            self.assertIn("boom", result.summary)

    def test_runs_record_request_response_details(self) -> None:
        job = self.client.post("/api/jobs", json={
            "name": "Details check", "cron_expr": "*/15 * * * *", "job_type": "http",
            "publish_ha_entity": False, "fire_ha_event": False,
            "config": {"url": f"{self.base_url}/page", "http_client": "httpx", "match_mode": "contains_all",
                       "match_value": "Coming Soon", "headers": {"Authorization": "Bearer SECRET", "X-Trace": "1"}},
        }).json()
        run = self.client.post(f"/api/jobs/{job['id']}/run").json()
        self.assertEqual(run["status"], "matched", run["summary"])

        stored = self.client.get(f"/api/jobs/{job['id']}/runs").json()[0]
        details = stored["details"]
        self.assertEqual(details["request"]["method"], "GET")
        self.assertEqual(details["request"]["headers"]["Authorization"], "***")  # never stored in clear
        self.assertEqual(details["request"]["headers"]["X-Trace"], "1")
        self.assertEqual([a["fetcher"] for a in details["attempts"]], ["httpx"])
        self.assertEqual(details["attempts"][0]["status"], 200)
        self.assertEqual(details["response"]["status"], 200)
        self.assertEqual(details["response"]["final_url"], f"{self.base_url}/page")
        self.assertIn("text/html", details["response"]["content_type"])
        self.assertIn("Coming Soon", details["response"]["body_excerpt"])
        self.assertTrue(details["evaluation"]["matched"])
        self.assertNotIn("SECRET", json.dumps(stored))

    def test_head_request_with_keyword_condition_explains_instead_of_silent_miss(self) -> None:
        executor = JobExecutor(db=None, dispatcher=None)  # type: ignore[arg-type]
        cfg = {"url": f"{self.base_url}/page", "method": "HEAD", "http_client": "httpx",
               "match_mode": "contains_all", "match_value": "DOLBY CINEMA"}
        result = asyncio.run(executor._run_http({"config": cfg}))
        self.assertEqual(result.status, "error")
        self.assertIn("Set HTTP Method to GET", result.summary)
        result = asyncio.run(executor._run_http({"config": {**cfg, "match_mode": "status_code", "match_value": "200"}}))
        self.assertNotEqual(result.status, "error", result.summary)

    def test_command_runs_record_exit_code_and_streams(self) -> None:
        job = self.client.post("/api/jobs", json={
            "name": "Cmd details", "cron_expr": "*/15 * * * *", "job_type": "command",
            "publish_ha_entity": False, "fire_ha_event": False,
            "config": {"runtime": "python", "script": "import sys\nprint('out-line')\nprint('err-line', file=sys.stderr)",
                       "match_mode": "exit_zero"},
        }).json()
        self.client.post(f"/api/jobs/{job['id']}/run")
        details = self.client.get(f"/api/jobs/{job['id']}/runs").json()[0]["details"]
        self.assertEqual(details["command"]["exit_code"], 0)
        self.assertIn("out-line", details["command"]["stdout"])
        self.assertIn("err-line", details["command"]["stderr"])

    def test_existing_database_gains_run_details_column(self) -> None:
        import sqlite3

        from app.db import SchedulerDB

        legacy = os.path.join(self.tmpdir.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript("""
            CREATE TABLE job_runs (
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
                duration_ms INTEGER NOT NULL, status TEXT NOT NULL, matched INTEGER NOT NULL DEFAULT 0,
                notified INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT '',
                output_excerpt TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
            INSERT INTO job_runs (id, job_id, started_at, finished_at, duration_ms, status)
                VALUES ('r1', 'j1', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:01+00:00', 5, 'ok');
        """)
        conn.commit()
        conn.close()
        db = SchedulerDB(legacy)
        runs = db.list_runs()
        self.assertEqual(runs[0]["id"], "r1")
        self.assertFalse(runs[0]["has_details"])
        self.assertNotIn("details", runs[0])  # dashboard list stays lightweight
        self.assertEqual(db.get_run("r1")["details"], {})

    def test_multi_url_any_all_and_change_detection(self) -> None:
        executor = JobExecutor(db=None, dispatcher=None)  # type: ignore[arg-type]
        urls = [f"{self.base_url}/page", f"{self.base_url}/page2"]
        base = {"url": urls[0], "urls": urls, "http_client": "httpx", "match_mode": "contains_all", "match_value": "Coming Soon"}

        any_res = asyncio.run(executor._run_multi({"config": {**base, "multi_match": "any"}}, executor._run_http))
        self.assertEqual(any_res.status, "matched", any_res.summary)
        self.assertIn("1/2 URLs matched (trigger on ANY)", any_res.summary)
        self.assertIn("✓ page", any_res.summary)
        self.assertIn("✗ page2", any_res.summary)
        self.assertEqual(any_res.target, urls[0])  # notification links only to the matching page
        self.assertEqual([u["status"] for u in any_res.details["urls"]], ["matched", "ok"])
        self.assertEqual(any_res.details["urls"][0]["details"]["response"]["status"], 200)

        all_res = asyncio.run(executor._run_multi({"config": {**base, "multi_match": "all"}}, executor._run_http))
        self.assertEqual(all_res.status, "ok")
        self.assertFalse(all_res.matched)

        # A failing URL: ANY still matches on the healthy one and records the error; all failing -> error.
        broken = [urls[0], "http://127.0.0.1:9/down"]
        res = asyncio.run(executor._run_multi({"config": {**base, "urls": broken}}, executor._run_http))
        self.assertTrue(res.matched)
        self.assertIn("! down (error)", res.summary)
        self.assertTrue(res.error)
        res = asyncio.run(executor._run_multi(
            {"config": {**base, "urls": ["http://127.0.0.1:9/a", "http://127.0.0.1:9/b"]}}, executor._run_http))
        self.assertEqual(res.status, "error")

        # content_changed: combined baseline, unchanged on re-run, failures keep the old baseline.
        cc = {**base, "match_mode": "content_changed", "match_value": ""}
        first = asyncio.run(executor._run_multi({"config": cc, "last_hash": None}, executor._run_http))
        self.assertFalse(first.matched)
        self.assertIn("baseline captured across 2 URLs", first.summary)
        again = asyncio.run(executor._run_multi({"config": cc, "last_hash": first.content_hash}, executor._run_http))
        self.assertFalse(again.matched, again.summary)
        flaky = asyncio.run(executor._run_multi(
            {"config": {**cc, "urls": [urls[0], "http://127.0.0.1:9/down"]}, "last_hash": first.content_hash},
            executor._run_http))
        self.assertFalse(flaky.matched)
        self.assertEqual(flaky.content_hash, first.content_hash)

        # Single URL (or urls with one entry) keeps the old single-page behaviour and summary.
        single = asyncio.run(executor._run_multi({"config": {**base, "urls": [urls[0]]}}, executor._run_http))
        self.assertTrue(single.summary.startswith("[httpx] "), single.summary)

    def test_multi_url_targets_failures_and_per_url_changes(self) -> None:
        executor = JobExecutor(db=None, dispatcher=None)  # type: ignore[arg-type]
        page, page2 = f"{self.base_url}/page", f"{self.base_url}/page2"
        base = {"url": page, "http_client": "httpx", "match_mode": "contains_any", "match_value": "Coming Soon, Sold Out"}

        # Two matches: `target` stays ONE clickable URL, `targets` lists both.
        both = asyncio.run(executor._run_multi({"config": {**base, "urls": [page, page2]}}, executor._run_http))
        self.assertTrue(both.matched)
        self.assertEqual(both.target, page)
        self.assertEqual(both.targets, [page, page2])
        self.assertNotIn("\n", both.target)

        # Unmatched with a failed URL -> surfaced as an error (notify_on_error / HA state see it).
        no_match = {**base, "match_value": "Tickets Open"}
        res = asyncio.run(executor._run_multi(
            {"config": {**no_match, "urls": [page, "http://127.0.0.1:9/down"]}}, executor._run_http))
        self.assertEqual(res.status, "error")
        res = asyncio.run(executor._run_multi(
            {"config": {**base, "multi_match": "all", "urls": [page, "http://127.0.0.1:9/down"]}}, executor._run_http))
        self.assertEqual(res.status, "error")  # ALL can't be satisfied while a URL fails: say so

        # Change detection names the page that changed and links to it.
        cc = {**base, "urls": [page, page2], "match_mode": "content_changed", "match_value": ""}
        first = asyncio.run(executor._run_multi({"config": cc, "last_hash": None}, executor._run_http))
        self.assertIn("baseline captured across 2 URLs", first.summary)
        self.assertNotIn("baseline snapshot captured", json.dumps(first.details))
        MockServerState.html_body = "<html><body><h1>Allu Cinemas</h1><p>Tickets Open</p></body></html>"
        changed = asyncio.run(executor._run_multi({"config": cc, "last_hash": first.content_hash}, executor._run_http))
        self.assertTrue(changed.matched, changed.summary)
        self.assertIn("content changed on 1/2 URLs", changed.summary)
        self.assertIn("Δ page,", changed.summary)
        self.assertEqual(changed.target, page)

        # Editing the URL list starts a fresh baseline instead of a false "changed" alert.
        edited = asyncio.run(executor._run_multi(
            {"config": {**cc, "urls": [page2, page]}, "last_hash": changed.content_hash}, executor._run_http))
        self.assertFalse(edited.matched, edited.summary)  # same set, reordered: no change
        grown = asyncio.run(executor._run_multi(
            {"config": {**cc, "urls": [page, page2, f"{self.base_url}/page?x=1"]}, "last_hash": changed.content_hash},
            executor._run_http))
        self.assertFalse(grown.matched)
        self.assertIn("baseline captured across 3 URLs", grown.summary)
        back_to_one = asyncio.run(executor._run_multi(
            {"config": {**cc, "urls": [page]}, "last_hash": grown.content_hash}, executor._run_http))
        self.assertFalse(back_to_one.matched, back_to_one.summary)
        self.assertIn("baseline", back_to_one.summary)

    def test_bms_showtime_script_reads_structured_show_data(self) -> None:
        import importlib.util

        path = Path(__file__).resolve().parents[1] / "app" / "scripts" / "bms_showtime_watch.py"
        spec = importlib.util.spec_from_file_location("bms_watch", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]

        def page(requested: str, served: str, events: list) -> str:
            state = {"venueShowtimesFunctionalApi": {"queries": {
                f"getShowtimesByVenue-ALUC-{served}": {
                    "originalArgs": {"dateCode": served},
                    "data": {"showDetailsTransformed": {"Date": served, "Event": events},
                             "ShowDatesArray": [{"DateCode": served, "isDisabled": False}]},
                }}}}
            terms = "<p>Dolby Cinema Format is subject to availability. DOLBY CINEMA terms apply.</p>"
            return f"<html>{terms}<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script></html>"

        def event(title, dimension, shows):
            return {"EventTitle": title, "ChildEvents": [{"EventName": f"{title} ({dimension})", "EventDimension": dimension,
                    "EventLanguage": "English", "ShowTimes": [
                        {"ShowTime": t, "Attributes": attr, "ScreenName": "SCREEN 1", "AvailStatus": a} for t, attr, a in shows]}]}

        dolby_open = event("Avengers: Doomsday", "DOLBY CINEMA 3D", [("09:00 PM", "DOLBY CINEMA", "3")])
        dolby_sold = event("Avengers: Doomsday", "DOLBY CINEMA 3D", [("09:00 PM", "DOLBY CINEMA", "0")])
        imax_only = event("Avengers: Doomsday", "MS-Infinity Vsn 3D", [("10:00 AM", "LASER 4K ATMOS", "3")])
        other_dolby = event("Some Other Film", "DOLBY CINEMA 2D", [("08:10 PM", "DOLBY CINEMA", "2")])
        pages = {
            "20261217": page("20261217", "20261217", [dolby_open]),          # bookable Dolby show
            "20261218": page("20261218", "20261218", [dolby_sold]),          # Dolby listed but greyed out
            "20261219": page("20261219", "20261219", [imax_only]),           # movie open, other formats only
            "20261220": page("20261220", "20261128", [dolby_open]),          # redirected to another day
            "20261221": page("20261221", "20261221", [other_dolby]),         # Dolby exists for a different film
        }
        mod.fetch = lambda url: (200, pages[url.rsplit("/", 1)[-1]])
        mod.MOVIE, mod.FORMAT = "Doomsday", "DOLBY CINEMA"

        found = {d: mod.check_date(d) for d in pages}
        self.assertEqual([s["bookable"] for s in found["20261217"]["shows"]], [True])
        self.assertEqual([s["bookable"] for s in found["20261218"]["shows"]], [False])
        self.assertEqual(found["20261219"]["shows"], [])
        self.assertEqual(found["20261219"]["movie_formats"], ["MS-Infinity Vsn 3D (English)"])
        self.assertEqual(found["20261220"]["served_date"], "20261128")
        self.assertEqual(found["20261220"]["shows"], [])  # never counts the redirected day's shows
        self.assertEqual(found["20261221"]["shows"], [])  # terms text / other film's Dolby show don't count

        import contextlib
        import io

        def run(dates):
            mod.DATES = dates
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                mod.main()
            return json.loads(out.getvalue().strip().splitlines()[-1])

        opened = run(["20261217", "20261219"])
        self.assertTrue(opened["matched"])
        self.assertIsNone(opened["title"])
        self.assertIsNone(opened["message"])
        self.assertIn("\n17 Dec: 09:00 PM English", opened["summary"])

        verdict = run(["20261218", "20261219", "20261220", "20261221"])
        self.assertFalse(verdict["matched"])
        self.assertIsNone(verdict["title"])
        self.assertIsNone(verdict["message"])
        self.assertEqual(
            verdict["summary"],
            "No DOLBY CINEMA shows for Doomsday yet.\n"
            "18 Dec: DOLBY CINEMA sold out\n"
            "19 Dec: Doomsday only in MS-Infinity Vsn 3D (English)\n"
            "20 Dec: date not open\n"
            "21 Dec: Doomsday not listed",
        )

        # Out of time: remaining dates are skipped but a verdict is still printed.
        mod.TIME_BUDGET_S = 0
        late = run(["20261218", "20261217"])
        self.assertFalse(late["matched"])  # 17 Dec (open) was never fetched
        self.assertIn("\nFailed: 20261217: skipped (time budget)", late["summary"])
        self.assertIn("18 Dec: DOLBY CINEMA sold out", late["summary"])

    def test_default_http_client_prefers_node(self) -> None:
        with patch("app.scheduler_engine.find_node_binary", return_value="/fake/node"):
            self.assertEqual(JobExecutor._plain_client({}), "node")
            self.assertEqual(JobExecutor._plain_client({"http_client": "auto"}), "node")
            self.assertEqual(JobExecutor._plain_client({"http_client": "curl"}), "node")  # retired 1.1.8 option
            self.assertEqual(JobExecutor._plain_client({"http_client": "httpx"}), "httpx")
        with patch("app.scheduler_engine.find_node_binary", return_value=None):
            self.assertEqual(JobExecutor._plain_client({}), "httpx")

    @unittest.skipUnless(HAS_NODE, "requires a Node.js binary")
    def test_node_fetch_drops_credentials_on_cross_origin_redirect(self) -> None:
        executor = JobExecutor(db=None, dispatcher=None)  # type: ignore[arg-type]
        MockServerState.last_page_headers = {}
        cfg = {"url": f"{self.base_url}/redirect-cross", "http_client": "node",
               "headers": {"Authorization": "Bearer SECRET", "Cookie": "a=b", "X-Keep": "1"}}
        status, _headers, text = asyncio.run(executor._fetch_node(cfg))
        self.assertEqual(status, 200)
        self.assertIn("Coming Soon", text)
        self.assertNotIn("authorization", MockServerState.last_page_headers)
        self.assertNotIn("cookie", MockServerState.last_page_headers)
        self.assertEqual(MockServerState.last_page_headers.get("x-keep"), "1")

    def test_index_versions_assets_and_disables_cache(self) -> None:
        from app import __version__

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("cache-control"), "no-cache")
        self.assertIn(f'static/app.js?v={__version__}"', resp.text)
        self.assertIn(f'static/styles.css?v={__version__}"', resp.text)


class NotificationTemplateTests(unittest.TestCase):
    def test_render_template_conditionals(self) -> None:
        from app.notifiers import render_template

        tpl = "{{#if matched}}Tickets Opened{{else}}Tickets Not Opened{{/if}}: {{job_name}}"
        self.assertEqual(
            render_template(tpl, {"matched": True, "job_name": "Doomsday"}),
            "Tickets Opened: Doomsday",
        )
        self.assertEqual(
            render_template(tpl, {"matched": False, "job_name": "Doomsday"}),
            "Tickets Not Opened: Doomsday",
        )
        self.assertEqual(
            render_template("{{#if error}}Err: {{error}}{{/if}}", {"error": ""}),
            "",
        )
        # Literal braces inside context values must not be evaluated as template blocks.
        self.assertEqual(
            render_template(
                "{{#if matched}}{{summary}}{{else}}nope{{/if}}",
                {"matched": True, "summary": "{{else}}literal{{/if}}"},
            ),
            "{{else}}literal{{/if}}",
        )

    def test_bms_template_renders_title_and_body_without_override(self) -> None:
        from app.notifiers import render_template
        from app.templates import get_job_templates

        bms_tpl = next(t for t in get_job_templates("Asia/Kolkata") if t["id"] == "bms_showtime_script")
        payload = bms_tpl["payload"]
        ctx_closed = {
            "job_name": payload["name"],
            "matched": False,
            "summary": "No DOLBY CINEMA shows for Doomsday yet.\n17 Dec: date not open",
            "target": "https://in.bookmyshow.com/cinemas/hyderabad/allu-cinemas-kokapet/buytickets/ALUC/20261217",
        }
        self.assertEqual(
            render_template(payload["message_title"], ctx_closed),
            "Tickets Not Opened: Avengers Doomsday - DOLBY CINEMA (17-20 Dec)",
        )
        self.assertEqual(
            render_template(payload["message_template"], ctx_closed),
            "No DOLBY CINEMA shows for Doomsday yet.\n17 Dec: date not open\n\n"
            "Book here: https://in.bookmyshow.com/cinemas/hyderabad/allu-cinemas-kokapet/buytickets/ALUC/20261217",
        )


class HAEntityCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = HTTPServer(("127.0.0.1", 0), _MockHandler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "cleanup_test.db")
        os.environ["HA_SUPERVISOR_URL"] = self.base_url
        os.environ["SUPERVISOR_TOKEN"] = "test-supervisor-token"
        MockServerState.deleted_ha_states.clear()
        try:
            asyncio.get_event_loop()
        except RuntimeError:
            asyncio.set_event_loop(asyncio.new_event_loop())
        self.client = TestClient(create_app(db_path=self.db_path, start_scheduler=False))

    def tearDown(self) -> None:
        self.client.close()
        self.tmpdir.cleanup()
        self.server.shutdown()
        self.server.server_close()

    def test_delete_job_and_disable_sync_remove_ha_entities(self) -> None:
        payload = {
            "name": "Cleanup Watch",
            "job_type": "reminder",
            "cron_expr": "0 9 * * *",
            "config": {"reminder_message": "hi"},
            "publish_ha_entity": True,
        }
        created = self.client.post("/api/jobs", json=payload).json()
        job_id = created["id"]
        expected_paths = [
            f"/core/api/states/{created['ha_binary_sensor']}",
            f"/core/api/states/{created['ha_sensor']}",
        ]

        # Turning off Sync HA entities on update removes existing entities.
        MockServerState.deleted_ha_states.clear()
        upd = self.client.put(f"/api/jobs/{job_id}", json={**payload, "publish_ha_entity": False})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(MockServerState.deleted_ha_states, expected_paths)

        # Deleting the job removes its entities as well.
        MockServerState.deleted_ha_states.clear()
        deleted = self.client.delete(f"/api/jobs/{job_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(MockServerState.deleted_ha_states, expected_paths)


class WebhookCustomizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.captured: List[Dict[str, Any]] = []
        outer = self

        class _HookHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _record(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                outer.captured.append({
                    "method": method,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw": raw,
                })
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def do_GET(self) -> None:  # noqa: N802
                self._record("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._record("POST")

        self.server = HTTPServer(("127.0.0.1", 0), _HookHandler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_webhook_renders_headers_json_and_text_bodies(self) -> None:
        from app.notifiers import NotificationDispatcher

        dispatcher = NotificationDispatcher()
        ctx = {
            "job_id": "j1",
            "job_name": "Doomsday",
            "job_slug": "doomsday",
            "status": "matched",
            "matched": True,
            "summary": "Line 1\nLine \"2\"",
            "target": "https://example.com/book",
            "timestamp": "2026-11-29T00:00:00Z",
        }

        # Valid JSON body with {{...}} inside strings and headers
        ok, detail = asyncio.run(dispatcher.send_to_channel(
            {
                "channel_type": "webhook",
                "config": {
                    "url": self.url,
                    "headers": {"Authorization": "Bearer tok", "X-Job": "{{job_slug}}", "X-Title": "{{title}}"},
                    "body": '{"movie": "{{job_name}}", "notes": "{{summary}}", "link": "{{target}}"}',
                },
            },
            title="Tickets Opened",
            message="Body msg",
            context=ctx,
        ))
        self.assertTrue(ok, detail)
        req1 = self.captured[-1]
        self.assertEqual(req1["headers"]["authorization"], "Bearer tok")
        self.assertEqual(req1["headers"]["x-job"], "doomsday")
        self.assertEqual(req1["headers"]["x-title"], "Tickets Opened")
        self.assertIn("application/json", req1["headers"]["content-type"])
        self.assertEqual(
            json.loads(req1["raw"]),
            {"movie": "Doomsday", "notes": 'Line 1\nLine "2"', "link": "https://example.com/book"},
        )

        # JSON template with unquoted {{matched}} boolean and {{#if}} conditional
        ok, detail = asyncio.run(dispatcher.send_to_channel(
            {
                "channel_type": "webhook",
                "config": {
                    "url": self.url,
                    "body": '{"open": {{matched}}, "label": "{{#if matched}}OPEN{{else}}WAIT{{/if}}", "summary": "{{summary}}"}',
                },
            },
            title="T",
            message="M",
            context=ctx,
        ))
        self.assertTrue(ok, detail)
        self.assertEqual(
            json.loads(self.captured[-1]["raw"]),
            {"open": True, "label": "OPEN", "summary": 'Line 1\nLine "2"'},
        )

        # Plain text body
        ok, detail = asyncio.run(dispatcher.send_to_channel(
            {
                "channel_type": "webhook",
                "config": {"url": self.url, "body": "{{title}}: {{summary}}"},
            },
            title="Alert",
            message="M",
            context=ctx,
        ))
        self.assertTrue(ok, detail)
        self.assertIn("text/plain", self.captured[-1]["headers"]["content-type"])
        self.assertEqual(self.captured[-1]["raw"], 'Alert: Line 1\nLine "2"')

        # GET webhook sends rendered headers and no body
        ok, detail = asyncio.run(dispatcher.send_to_channel(
            {
                "channel_type": "webhook",
                "config": {
                    "url": self.url,
                    "method": "GET",
                    "headers": {"X-Job": "{{job_slug}}"},
                    "body": '{"ignored": true}',
                },
            },
            title="Alert",
            message="M",
            context=ctx,
        ))
        self.assertTrue(ok, detail)
        get_req = self.captured[-1]
        self.assertEqual(get_req["method"], "GET")
        self.assertEqual(get_req["headers"]["x-job"], "doomsday")
        self.assertEqual(get_req["raw"], "")
        self.assertNotIn("content-type", get_req["headers"])

        # Pure placeholder body ({{message}}) whose value is JSON sends as application/json
        ok, detail = asyncio.run(dispatcher.send_to_channel(
            {
                "channel_type": "webhook",
                "config": {
                    "url": self.url,
                    "method": "POST",
                    "headers": {"x-webhook-secret": "sec"},
                    "body": "{{message}}",
                },
            },
            title="Bullion",
            message='{"city": "India", "gold": {"24k": 14300}}',
            context=ctx,
        ))
        self.assertTrue(ok, detail)
        json_msg_req = self.captured[-1]
        self.assertEqual(json_msg_req["headers"]["x-webhook-secret"], "sec")
        self.assertIn("application/json", json_msg_req["headers"]["content-type"])
        self.assertEqual(json.loads(json_msg_req["raw"]), {"city": "India", "gold": {"24k": 14300}})

    def test_bullions_rate_watch_parses_both_payload_formats(self) -> None:
        import contextlib
        import importlib.util
        import io

        path = Path(__file__).resolve().parents[1] / "app" / "scripts" / "bullions_rate_watch.py"
        spec = importlib.util.spec_from_file_location("bullions_watch", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]

        sample_html = """
        <html><body>
          <div class="cert" aria-label="Silver 999 rate card: 95,000 rupees per kilogram, up 500 rupees today, India"></div>
          <p>Updated - 29 Nov 2026, 00:45 IST</p>
          <table>
            <tr><th>Karat and hallmark</th><th>1 g</th><th>10 g</th></tr>
            <tr><td>Gold 24 Karat Hallmark 999</td><td>14,300</td><td>1,43,000</td></tr>
            <tr><td>Gold 22 Karat Hallmark 916</td><td>13,110</td><td>1,31,100</td></tr>
            <tr><td>Gold 18 Karat Hallmark 750</td><td>10,725</td><td>1,07,250</td></tr>
          </table>
        </body></html>
        """
        fetched_urls: List[str] = []

        def fake_fetch(url: str):
            fetched_urls.append(url)
            return 200, sample_html

        mod.fetch = fake_fetch

        def run(city: str, fmt: str) -> Dict[str, Any]:
            mod.CITY = city
            mod.PAYLOAD_FORMAT = fmt
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                mod.main()
            return json.loads(out.getvalue().strip().splitlines()[-1])

        india_res = run("India", "per_gram")
        self.assertEqual(fetched_urls[-1], "https://bullions.co.in/")
        self.assertTrue(india_res["matched"])
        self.assertIsNone(india_res["title"])
        self.assertIsNone(india_res["message"])
        self.assertEqual(
            india_res["summary"],
            "India Bullion Rates (2026-11-29)\n"
            "Gold 24K: ₹14,300/g (₹1,43,000/10g)\n"
            "Gold 22K: ₹13,110/g (₹1,31,100/10g)\n"
            "Gold 18K: ₹10,725/g (₹1,07,250/10g)\n"
            "Silver 999: ₹95/g (₹95,000/kg)",
        )
        self.assertEqual(
            india_res["payload"],
            {
                "date": "2026-11-29",
                "city": "India",
                "source": "bullions.co.in",
                "currency": "INR",
                "gold": {"24k": 14300, "22k": 13110, "18k": 10725, "unit": "per_gram"},
                "silver": {"999": 95, "unit": "per_gram"},
            },
        )

        hyd_res = run("Hyderabad", "per_10g")
        self.assertEqual(fetched_urls[-1], "https://bullions.co.in/location/hyderabad/")
        self.assertIsNone(hyd_res["title"])
        self.assertIsNone(hyd_res["message"])
        self.assertEqual(
            hyd_res["payload"],
            {
                "city": "Hyderabad",
                "source": "bullions.co.in",
                "gold": {"unit": "per_10g", "24k": "₹1,43,000", "22k": "₹1,31,100"},
                "silver": {"unit": "per_kg", "999": "₹95,000"},
            },
        )

        # Dispatching one run sends friendly summary to Telegram-style body and JSON {{payload}} to Webhook
        from app.db import SchedulerDB
        from app.models import ChannelPayload, JobPayload
        from app.notifiers import NotificationDispatcher
        from app.scheduler_engine import ExecutionResult

        with tempfile.TemporaryDirectory() as tmpdir:
            db = SchedulerDB(os.path.join(tmpdir, "bullion_dispatch.db"))
            ch_hook = db.create_channel(ChannelPayload(
                name="Bullion Hook",
                channel_type="webhook",
                is_default=False,
                config={"url": self.url, "method": "POST", "body": "{{payload}}"},
            ))
            ch_text = db.create_channel(ChannelPayload(
                name="Text Hook",
                channel_type="webhook",
                is_default=False,
                config={"url": self.url, "method": "POST", "body": "{{title}}\n\n{{message}}"},
            ))
            job = db.create_job(JobPayload(
                name="India Gold Watch",
                job_type="command",
                cron_expr="0 9 * * *",
                channel_ids=[ch_hook["id"], ch_text["id"]],
                message_title="{{job_name}}",
                message_template="{{summary}}",
                config={"runtime": "python", "script": "pass"},
            ))
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                asyncio.set_event_loop(asyncio.new_event_loop())
            executor = JobExecutor(db, NotificationDispatcher())
            sent = asyncio.run(executor._dispatch_notifications(
                job,
                ExecutionResult(
                    status="matched",
                    matched=True,
                    summary=india_res["summary"],
                    target=india_res["target"],
                    custom_title=india_res["title"],
                    custom_message=india_res["message"],
                    custom_payload=india_res["payload"],
                ),
                "2026-11-29T01:20:00Z",
            ))
            self.assertTrue(sent)
            self.assertEqual(json.loads(self.captured[-2]["raw"]), india_res["payload"])
            self.assertEqual(self.captured[-1]["raw"], f"India Gold Watch\n\n{india_res['summary']}")

    def test_job_webhook_override_merges_headers_and_overrides_body(self) -> None:
        from app.db import SchedulerDB
        from app.models import ChannelPayload, JobPayload
        from app.notifiers import NotificationDispatcher
        from app.scheduler_engine import ExecutionResult

        with tempfile.TemporaryDirectory() as tmpdir:
            db = SchedulerDB(os.path.join(tmpdir, "wh.db"))
            ch = db.create_channel(ChannelPayload(
                name="My Hook",
                channel_type="webhook",
                is_default=False,
                config={
                    "url": self.url,
                    "headers": {"Authorization": "Bearer base", "X-Base": "1"},
                    "body": '{"default": "{{summary}}"}',
                },
            ))
            job = db.create_job(JobPayload(
                name="Movie Watch",
                job_type="reminder",
                cron_expr="0 9 * * *",
                channel_ids=[ch["id"]],
                config={
                    "reminder_message": "hi",
                    "webhook_overrides": {
                        ch["id"]: {
                            "headers": {"X-Job": "{{job_slug}}", "X-Base": "2"},
                            "body": '{"custom": "{{job_name}}", "open": {{matched}}}',
                        }
                    },
                },
            ))
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                asyncio.set_event_loop(asyncio.new_event_loop())
            executor = JobExecutor(db, NotificationDispatcher())
            sent = asyncio.run(executor._dispatch_notifications(
                job,
                ExecutionResult(status="matched", matched=True, summary="Found", target="https://bms"),
                "2026-11-29T00:00:00Z",
            ))
            self.assertTrue(sent)
            req = self.captured[-1]
            self.assertEqual(req["headers"]["authorization"], "Bearer base")
            self.assertEqual(req["headers"]["x-base"], "2")
            self.assertEqual(req["headers"]["x-job"], "movie_watch")
            self.assertEqual(json.loads(req["raw"]), {"custom": "Movie Watch", "open": True})

    def test_webhook_request_response_recorded_in_run_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "wh_logs.db")
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                asyncio.set_event_loop(asyncio.new_event_loop())
            client = TestClient(create_app(db_path=db_path, start_scheduler=False))
            try:
                ch = client.post("/api/channels", json={
                    "name": "Audit Hook",
                    "channel_type": "webhook",
                    "is_default": False,
                    "config": {
                        "url": self.url,
                        "method": "POST",
                        "headers": {"x-webhook-secret": "super-secret", "X-Job": "{{job_slug}}"},
                        "body": '{"summary": "{{summary}}"}',
                    },
                }).json()
                job = client.post("/api/jobs", json={
                    "name": "Audit Job",
                    "job_type": "reminder",
                    "cron_expr": "0 9 * * *",
                    "channel_ids": [ch["id"]],
                    "notify_on": "always",
                    "cooldown_minutes": 0,
                    "config": {"reminder_message": "Rate 123"},
                }).json()

                run = client.post(f"/api/jobs/{job['id']}/run").json()
                self.assertTrue(run["notified"])
                self.assertTrue(run["has_details"])

                run_detail = client.get(f"/api/runs/{run['id']}").json()["details"]
                self.assertIn("webhooks", run_detail)
                wh = run_detail["webhooks"][0]
                self.assertEqual(wh["channel_name"], "Audit Hook")
                self.assertTrue(wh["ok"])
                self.assertEqual(wh["request"]["method"], "POST")
                self.assertEqual(wh["request"]["url"], self.url)
                self.assertEqual(wh["request"]["headers"]["x-webhook-secret"], "***")
                self.assertEqual(wh["request"]["headers"]["X-Job"], "audit_job")
                self.assertEqual(json.loads(wh["request"]["body"]), {"summary": "Rate 123"})
                self.assertEqual(wh["response"]["status"], 200)
                self.assertEqual(wh["response"]["body_excerpt"], "ok")

                # Also present in job Logs endpoint (/api/jobs/{id}/runs)
                job_runs = client.get(f"/api/jobs/{job['id']}/runs").json()
                self.assertEqual(job_runs[0]["details"]["webhooks"][0]["response"]["status"], 200)
            finally:
                client.close()

    def test_delete_single_and_clear_run_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "runs_del.db")
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                asyncio.set_event_loop(asyncio.new_event_loop())
            client = TestClient(create_app(db_path=db_path, start_scheduler=False))
            try:
                j1 = client.post("/api/jobs", json={
                    "name": "Job One", "job_type": "reminder", "cron_expr": "0 9 * * *",
                    "config": {"reminder_message": "one"},
                }).json()
                j2 = client.post("/api/jobs", json={
                    "name": "Job Two", "job_type": "reminder", "cron_expr": "0 9 * * *",
                    "config": {"reminder_message": "two"},
                }).json()

                r1 = client.post(f"/api/jobs/{j1['id']}/run").json()
                client.post(f"/api/jobs/{j1['id']}/run")
                client.post(f"/api/jobs/{j2['id']}/run")
                self.assertEqual(len(client.get("/api/runs").json()), 3)

                # Delete single run
                del_one = client.delete(f"/api/runs/{r1['id']}")
                self.assertEqual(del_one.status_code, 200)
                self.assertEqual(del_one.json(), {"deleted": True})
                self.assertEqual(client.delete(f"/api/runs/{r1['id']}").status_code, 404)
                self.assertEqual(len(client.get("/api/runs").json()), 2)

                # Clear runs for one job only
                del_j1 = client.delete(f"/api/runs?job_id={j1['id']}")
                self.assertEqual(del_j1.status_code, 200)
                self.assertEqual(del_j1.json(), {"deleted": 1})
                remaining = client.get("/api/runs").json()
                self.assertEqual(len(remaining), 1)
                self.assertEqual(remaining[0]["job_id"], j2["id"])

                # Clear all remaining runs
                del_all = client.delete("/api/runs")
                self.assertEqual(del_all.status_code, 200)
                self.assertEqual(del_all.json(), {"deleted": 1})
                self.assertEqual(client.get("/api/runs").json(), [])
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
