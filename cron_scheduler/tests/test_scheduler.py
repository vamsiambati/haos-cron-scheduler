"""Automated unit and integration tests for Cron Scheduler & Notifier."""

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
        self.assertIn("Cron Scheduler", html_page.text)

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
                "ha_event_name": "cron_scheduler_triggered",
            },
        )
        self.assertEqual(job_resp.status_code, 201)
        job_data = job_resp.json()
        job_id = job_data["id"]
        self.assertEqual(job_data["ha_binary_sensor"], "binary_sensor.cron_scheduler_dolby_cinema_check")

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
        self.assertEqual(MockServerState.received_ha_events[0]["path"], "/core/api/events/cron_scheduler_triggered")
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
        self.assertEqual(runs[0]["details"], {})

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


if __name__ == "__main__":
    unittest.main()
