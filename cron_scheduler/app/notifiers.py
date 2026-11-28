"""Notification dispatchers, Home Assistant entity state sync, and HA event triggers."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("scheduler.notifiers")

TEMPLATE_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
IF_BLOCK_PATTERN = re.compile(
    r"\{\{#if\s+([a-zA-Z0-9_]+)\s*\}\}((?:(?!\{\{#if\b).)*?)\{\{/if\}\}",
    re.DOTALL,
)
_SENSITIVE_HEADER_KEYS = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-webhook-secret",
}


def _redact_headers(headers: Dict[str, str]) -> Dict[str, str]:
    """Return a copy of headers safe for run history (masks auth/secret/token values)."""
    masked: Dict[str, str] = {}
    for k, v in headers.items():
        lk = str(k).lower()
        if lk in _SENSITIVE_HEADER_KEYS or "secret" in lk or "token" in lk:
            masked[str(k)] = "***"
        else:
            masked[str(k)] = str(v)
    return masked


def render_template(template: str, context: Dict[str, Any]) -> str:
    """Safely render {{#if key}}...{{else}}...{{/if}} conditionals and {{key}} placeholders."""
    if not template:
        return ""
    rendered = template
    while True:
        updated = IF_BLOCK_PATTERN.sub(
            lambda m: (
                m.group(2).split("{{else}}", 1)[0]
                if context.get(m.group(1))
                else (m.group(2).split("{{else}}", 1)[1] if "{{else}}" in m.group(2) else "")
            ),
            rendered,
        )
        if updated == rendered:
            break
        rendered = updated
    return TEMPLATE_PATTERN.sub(
        lambda m: str(context.get(m.group(1), "")),
        rendered,
    )


def render_nested_templates(obj: Any, context: Dict[str, Any]) -> Any:
    """Recursively render {{key}} placeholders in nested dicts/lists."""
    if isinstance(obj, str):
        return render_template(obj, context)
    if isinstance(obj, list):
        return [render_nested_templates(item, context) for item in obj]
    if isinstance(obj, dict):
        return {k: render_nested_templates(v, context) for k, v in obj.items()}
    return obj


def _json_escape_context(context: Dict[str, Any]) -> Dict[str, Any]:
    """Return a context whose values are safe inside JSON templates (booleans unquoted, strings escaped)."""
    escaped: Dict[str, Any] = {}
    for k, v in context.items():
        if isinstance(v, bool):
            escaped[k] = "true" if v else "false"
        elif v is None:
            escaped[k] = "null"
        elif isinstance(v, (int, float)):
            escaped[k] = v
        else:
            escaped[k] = json.dumps(str(v))[1:-1]
    return escaped


def _render_webhook_body(raw_body: Any, full_ctx: Dict[str, Any], default_payload: Dict[str, Any]) -> Tuple[str, Any]:
    """Render a webhook body as ('json', obj) or ('text', str)."""
    if raw_body is None or (isinstance(raw_body, str) and not raw_body.strip()):
        return "json", default_payload
    if isinstance(raw_body, (dict, list)):
        return "json", render_nested_templates(raw_body, full_ctx)

    raw_str = str(raw_body)
    try:
        parsed = json.loads(raw_str)
        if isinstance(parsed, (dict, list)):
            return "json", render_nested_templates(parsed, full_ctx)
    except json.JSONDecodeError:
        pass

    json_candidate = render_template(raw_str, _json_escape_context(full_ctx))
    if json_candidate.lstrip().startswith(("{", "[")):
        try:
            parsed_candidate = json.loads(json_candidate)
            if isinstance(parsed_candidate, (dict, list)):
                return "json", parsed_candidate
        except json.JSONDecodeError:
            pass

    plain_rendered = render_template(raw_str, full_ctx)
    if plain_rendered.lstrip().startswith(("{", "[")):
        try:
            parsed_plain = json.loads(plain_rendered)
            if isinstance(parsed_plain, (dict, list)):
                return "json", parsed_plain
        except json.JSONDecodeError:
            pass

    return "text", plain_rendered


def get_supervisor_settings() -> Tuple[str, str]:
    base_url = os.environ.get("HA_SUPERVISOR_URL", "http://supervisor").rstrip("/")
    token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    return base_url, token


def ha_entities_enabled() -> bool:
    return os.environ.get("SCHEDULER_PUBLISH_HA_ENTITIES", "true").lower() not in ("0", "false", "no")


def ha_events_enabled() -> bool:
    return os.environ.get("SCHEDULER_FIRE_HA_EVENTS", "true").lower() not in ("0", "false", "no")


async def discover_ha_notify_services(timeout: float = 10.0) -> Dict[str, Any]:
    """Query Home Assistant Core API via Supervisor for notify.* and actionable services."""
    base_url, token = get_supervisor_settings()
    if not token:
        return {
            "available": False,
            "services": [],
            "error": "SUPERVISOR_TOKEN not found (normal outside Home Assistant OS).",
        }

    url = f"{base_url}/core/api/services"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            domains = resp.json()
    except Exception as exc:
        logger.warning("Failed to discover HA services: %s", exc)
        return {"available": False, "services": [], "error": str(exc)}

    services: List[str] = []
    for entry in domains:
        domain = entry.get("domain")
        svc_map = entry.get("services") or {}
        if domain == "notify":
            for svc_name in sorted(svc_map.keys()):
                services.append(f"notify.{svc_name}")
        elif domain == "persistent_notification" and "create" in svc_map:
            services.append("persistent_notification.create")

    return {"available": True, "services": services, "error": None}


async def publish_ha_job_state(
    job: Dict[str, Any],
    status: str,
    matched: bool,
    summary: str,
    target: str,
    excerpt: str,
    timestamp: str,
    timeout: float = 10.0,
) -> bool:
    """Update Home Assistant binary_sensor & sensor entities for the job."""
    if not job.get("publish_ha_entity", True) or not ha_entities_enabled():
        return False
    base_url, token = get_supervisor_settings()
    if not token:
        return False

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    attrs = {
        "friendly_name": job["name"],
        "job_id": job["id"],
        "job_type": job["job_type"],
        "cron_expr": job["cron_expr"],
        "status": status,
        "matched": matched,
        "summary": summary[:255],
        "target": target[:255],
        "last_run": timestamp,
        "excerpt": excerpt[:500],
    }

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            await client.post(
                f"{base_url}/core/api/states/{job['ha_binary_sensor']}",
                headers=headers,
                json={"state": "on" if matched else "off", "attributes": {**attrs, "device_class": "problem" if status in ("error", "blocked") else "running"}},
            )
            await client.post(
                f"{base_url}/core/api/states/{job['ha_sensor']}",
                headers=headers,
                json={"state": status, "attributes": {**attrs, "icon": "mdi:calendar-clock"}},
            )
        return True
    except Exception as exc:
        logger.warning("Failed publishing HA entity states for %s: %s", job["name"], exc)
        return False


async def remove_ha_job_state(job: Dict[str, Any], timeout: float = 10.0) -> bool:
    """Remove Home Assistant binary_sensor & sensor entities for a deleted/disabled-sync job."""
    if not ha_entities_enabled():
        return False
    base_url, token = get_supervisor_settings()
    if not token:
        return False

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    entity_ids = [eid for eid in (job.get("ha_binary_sensor"), job.get("ha_sensor")) if eid]
    if not entity_ids:
        return False

    ok = True
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for entity_id in entity_ids:
                resp = await client.delete(f"{base_url}/core/api/states/{entity_id}", headers=headers)
                if resp.status_code not in (200, 204, 404):
                    logger.warning("Failed removing HA entity %s: HTTP %s", entity_id, resp.status_code)
                    ok = False
        return ok
    except Exception as exc:
        logger.warning("Failed removing HA entity states for %s: %s", job.get("name"), exc)
        return False


async def fire_ha_job_event(
    job: Dict[str, Any],
    event_name: str,
    event_data: Dict[str, Any],
    timeout: float = 10.0,
) -> bool:
    """Fire a Home Assistant event so users can trigger HA Automations directly."""
    if not job.get("fire_ha_event", True) or not ha_events_enabled():
        return False
    base_url, token = get_supervisor_settings()
    if not token:
        return False

    ev_name = (event_name or "cron_scheduler_triggered").strip()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{base_url}/core/api/events/{ev_name}", headers=headers, json=event_data)
            return resp.status_code < 400
    except Exception as exc:
        logger.warning("Failed firing HA event %s: %s", ev_name, exc)
        return False


class NotificationDispatcher:
    """Dispatches formatted notifications and HA service/event triggers."""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    async def send_to_channel(
        self,
        channel: Dict[str, Any],
        title: str,
        message: str,
        context: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """Send a notification or action to a single channel. Returns (ok, detail)."""
        ok, detail, _trace = await self.send_to_channel_with_trace(channel, title, message, context)
        return ok, detail

    async def send_to_channel_with_trace(
        self,
        channel: Dict[str, Any],
        title: str,
        message: str,
        context: Dict[str, Any],
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Send a notification or action to a single channel. Returns (ok, detail, trace)."""
        ctype = channel.get("channel_type", "")
        cfg = channel.get("config") or {}

        try:
            if ctype == "ha_notify":
                ok, detail = await self._send_ha_service(
                    service=cfg.get("service") or os.environ.get("SCHEDULER_DEFAULT_NOTIFY", "notify.notify"),
                    title=title,
                    message=message,
                    extra_data=cfg.get("data") if isinstance(cfg.get("data"), dict) else None,
                    target_url=str(context.get("target") or ""),
                )
                return ok, detail, None
            if ctype == "ha_persistent":
                ok, detail = await self._send_ha_persistent(
                    title=title,
                    message=message,
                    notification_id=cfg.get("notification_id") or f"cron_{context.get('job_id', 'alert')}",
                )
                return ok, detail, None
            if ctype == "ha_service":
                ok, detail = await self._send_arbitrary_ha_service(cfg, title, message, context)
                return ok, detail, None
            if ctype == "ha_event":
                ok, detail = await self._send_arbitrary_ha_event(cfg, title, message, context)
                return ok, detail, None
            if ctype == "webhook":
                ok, detail, trace = await self._send_webhook_with_trace(cfg, title, message, context)
                trace["channel_id"] = channel.get("id")
                trace["channel_name"] = channel.get("name") or "Webhook"
                return ok, detail, trace
            if ctype == "ntfy":
                ok, detail = await self._send_ntfy(cfg, title, message, context)
                return ok, detail, None
            if ctype == "discord":
                ok, detail = await self._send_discord(cfg, title, message)
                return ok, detail, None
            if ctype == "slack":
                ok, detail = await self._send_slack(cfg, title, message)
                return ok, detail, None
            if ctype == "telegram":
                ok, detail = await self._send_telegram(cfg, title, message)
                return ok, detail, None
            return False, f"Unsupported channel_type: {ctype}", None
        except Exception as exc:
            logger.exception("Notification error on channel %s (%s)", channel.get("name"), ctype)
            return False, str(exc), None

    async def _call_ha_service(self, domain: str, service: str, payload: Dict[str, Any]) -> Tuple[bool, str]:
        base_url, token = get_supervisor_settings()
        if not token:
            return False, "SUPERVISOR_TOKEN is not available in this environment"
        url = f"{base_url}/core/api/services/{domain}/{service}"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                return False, f"HA API {resp.status_code}: {resp.text[:300]}"
        return True, f"Called {domain}.{service}"

    async def _send_ha_service(
        self,
        service: str,
        title: str,
        message: str,
        extra_data: Dict[str, Any] | None,
        target_url: str,
    ) -> Tuple[bool, str]:
        svc_clean = service.strip()
        if "." in svc_clean:
            domain, svc = svc_clean.split(".", 1)
        else:
            domain, svc = "notify", svc_clean

        payload: Dict[str, Any] = {"title": title, "message": message}
        data_block: Dict[str, Any] = dict(extra_data or {})
        if target_url.startswith(("http://", "https://")) and "url" not in data_block:
            data_block["url"] = target_url
            data_block.setdefault("clickAction", target_url)
        if data_block:
            payload["data"] = data_block
        return await self._call_ha_service(domain, svc, payload)

    async def _send_arbitrary_ha_service(
        self, cfg: Dict[str, Any], title: str, message: str, context: Dict[str, Any]
    ) -> Tuple[bool, str]:
        service = (cfg.get("service") or "").strip()
        if "." not in service:
            return False, "HA service must be in domain.service format (e.g. script.my_alert)"
        domain, svc = service.split(".", 1)
        raw_data = cfg.get("service_data")
        if isinstance(raw_data, str) and raw_data.strip():
            payload = json.loads(raw_data)
        elif isinstance(raw_data, dict):
            payload = dict(raw_data)
        else:
            payload = {}
        full_ctx = {**context, "title": title, "message": message}
        rendered = render_nested_templates(payload, full_ctx)
        return await self._call_ha_service(domain, svc, rendered)

    async def _send_arbitrary_ha_event(
        self, cfg: Dict[str, Any], title: str, message: str, context: Dict[str, Any]
    ) -> Tuple[bool, str]:
        base_url, token = get_supervisor_settings()
        if not token:
            return False, "SUPERVISOR_TOKEN is not available in this environment"
        ev_name = (cfg.get("event_name") or "cron_scheduler_triggered").strip()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = {**context, "title": title, "message": message}
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(f"{base_url}/core/api/events/{ev_name}", headers=headers, json=payload)
            if resp.status_code >= 400:
                return False, f"HA Event API {resp.status_code}: {resp.text[:300]}"
        return True, f"Fired event {ev_name}"

    async def _send_ha_persistent(self, title: str, message: str, notification_id: str) -> Tuple[bool, str]:
        return await self._call_ha_service(
            "persistent_notification",
            "create",
            {"title": title, "message": message, "notification_id": notification_id},
        )

    async def _send_webhook(
        self, cfg: Dict[str, Any], title: str, message: str, context: Dict[str, Any]
    ) -> Tuple[bool, str]:
        ok, detail, _trace = await self._send_webhook_with_trace(cfg, title, message, context)
        return ok, detail

    async def _send_webhook_with_trace(
        self, cfg: Dict[str, Any], title: str, message: str, context: Dict[str, Any]
    ) -> Tuple[bool, str, Dict[str, Any]]:
        url = (cfg.get("url") or "").strip()
        method = (cfg.get("method") or "POST").upper()
        t0 = time.monotonic()
        trace: Dict[str, Any] = {
            "channel_type": "webhook",
            "ok": False,
            "request": {"method": method, "url": url, "headers": {}},
        }
        if not url:
            trace["detail"] = "Webhook URL is required"
            trace["error"] = trace["detail"]
            return False, trace["detail"], trace

        full_ctx = {**context, "title": title, "message": message}
        raw_headers = cfg.get("headers")
        if isinstance(raw_headers, str) and raw_headers.strip():
            try:
                raw_headers = json.loads(raw_headers)
            except json.JSONDecodeError:
                trace["detail"] = "Webhook headers must be valid JSON"
                trace["error"] = trace["detail"]
                return False, trace["detail"], trace
        if raw_headers not in (None, "") and not isinstance(raw_headers, dict):
            trace["detail"] = "Webhook headers must be a JSON object"
            trace["error"] = trace["detail"]
            return False, trace["detail"], trace

        headers: Dict[str, str] = {}
        if isinstance(raw_headers, dict):
            rendered_headers = render_nested_templates(raw_headers, full_ctx)
            headers.update({str(k): str(v) for k, v in rendered_headers.items()})

        req_kwargs: Dict[str, Any] = {}
        if method == "POST":
            default_payload = {
                "title": title,
                "message": message,
                "job_id": context.get("job_id"),
                "job_name": context.get("job_name"),
                "status": context.get("status"),
                "matched": context.get("matched"),
                "target": context.get("target"),
                "summary": context.get("summary"),
                "timestamp": context.get("timestamp"),
            }
            kind, rendered_body = _render_webhook_body(cfg.get("body"), full_ctx, default_payload)
            if not any(k.lower() == "content-type" for k in headers):
                headers["Content-Type"] = "application/json" if kind == "json" else "text/plain; charset=utf-8"
            if kind == "json":
                req_kwargs["json"] = rendered_body
                trace["request"]["body"] = json.dumps(rendered_body, indent=2, ensure_ascii=False)[:4000]
            else:
                req_kwargs["content"] = rendered_body.encode("utf-8")
                trace["request"]["body"] = rendered_body[:4000]

        trace["request"]["headers"] = _redact_headers(headers)

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.request(method, url, headers=headers, **req_kwargs)
        except Exception as exc:
            trace["ms"] = int((time.monotonic() - t0) * 1000)
            trace["error"] = str(exc)
            trace["detail"] = str(exc)
            return False, str(exc), trace

        trace["ms"] = int((time.monotonic() - t0) * 1000)
        trace["response"] = {
            "status": resp.status_code,
            "content_type": str(resp.headers.get("content-type", "")),
            "body_chars": len(resp.text),
            "headers": {str(k): str(v) for k, v in resp.headers.items()},
            "body_excerpt": resp.text[:4000],
        }
        if resp.status_code >= 400:
            detail = f"Webhook {resp.status_code}: {resp.text[:300]}"
            trace["detail"] = detail
            trace["error"] = detail
            return False, detail, trace

        trace["ok"] = True
        trace["detail"] = f"Webhook {resp.status_code}"
        return True, trace["detail"], trace

    async def _send_ntfy(
        self, cfg: Dict[str, Any], title: str, message: str, context: Dict[str, Any]
    ) -> Tuple[bool, str]:
        url = (cfg.get("url") or "").strip()
        if not url:
            return False, "ntfy topic URL is required"
        headers: Dict[str, str] = {
            "Title": title[:200],
            "Priority": str(cfg.get("priority") or "default"),
        }
        if cfg.get("tags"):
            headers["Tags"] = str(cfg["tags"])
        target_url = str(context.get("target") or "")
        if target_url.startswith(("http://", "https://")):
            headers["Click"] = target_url
        if cfg.get("token"):
            headers["Authorization"] = f"Bearer {cfg['token']}"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, headers=headers, content=message.encode("utf-8"))
            if resp.status_code >= 400:
                return False, f"ntfy {resp.status_code}: {resp.text[:300]}"
        return True, f"ntfy {resp.status_code}"

    async def _send_discord(self, cfg: Dict[str, Any], title: str, message: str) -> Tuple[bool, str]:
        url = (cfg.get("webhook_url") or cfg.get("url") or "").strip()
        if not url:
            return False, "Discord webhook URL is required"
        content = f"**{title}**\n{message}"[:1950]
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, json={"content": content})
            if resp.status_code >= 400:
                return False, f"Discord {resp.status_code}: {resp.text[:300]}"
        return True, f"Discord {resp.status_code}"

    async def _send_slack(self, cfg: Dict[str, Any], title: str, message: str) -> Tuple[bool, str]:
        url = (cfg.get("webhook_url") or cfg.get("url") or "").strip()
        if not url:
            return False, "Slack webhook URL is required"
        text = f"*{title}*\n{message}"[:3500]
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, json={"text": text})
            if resp.status_code >= 400:
                return False, f"Slack {resp.status_code}: {resp.text[:300]}"
        return True, f"Slack {resp.status_code}"

    async def _send_telegram(self, cfg: Dict[str, Any], title: str, message: str) -> Tuple[bool, str]:
        token = (cfg.get("bot_token") or "").strip()
        chat_id = str(cfg.get("chat_id") or "").strip()
        if not token or not chat_id:
            return False, "Telegram bot_token and chat_id are required"
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        text = f"{title}\n\n{message}"[:4000]
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, json={"chat_id": chat_id, "text": text})
            if resp.status_code >= 400:
                return False, f"Telegram {resp.status_code}: {resp.text[:300]}"
        return True, "Telegram sent"
