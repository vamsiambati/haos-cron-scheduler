"""Async cron scheduler engine and job executors (HTTP, Playwright SSR, API, Python/Bash Code, Reminders)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from app.cron_utils import CronSchedule, get_tz
from app.db import SchedulerDB
from app.notifiers import (
    NotificationDispatcher,
    fire_ha_job_event,
    publish_ha_job_state,
    render_template,
)

logger = logging.getLogger("scheduler.engine")

NODE_FETCH_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "node_fetch.mjs")

# Plain HTTP requests identify like a regular API client (Postman/Insomnia) instead of httpx's
# default "python-httpx/x.y" user-agent, which Cloudflare and other WAFs commonly reject outright.
# Any key in a job's custom headers overrides these (case-insensitive).
DEFAULT_HTTP_HEADERS: Dict[str, str] = {
    "User-Agent": "PostmanRuntime/7.43.0",
    "Accept": "*/*",
    "Cache-Control": "no-cache",
}

CLOUDFLARE_SIGNATURES = (
    "attention required! | cloudflare",
    "cf-error-details",
    "just a moment...",
    "checking your browser before accessing",
    "challenges.cloudflare.com",
    "please enable cookies",
)


@dataclass
class ExecutionResult:
    status: str  # "matched" | "ok" | "error" | "blocked"
    matched: bool
    summary: str
    output_excerpt: str = ""
    error: str = ""
    content_hash: Optional[str] = None
    target: str = ""
    custom_title: Optional[str] = None
    custom_message: Optional[str] = None
    custom_payload: Any = None
    details: Dict[str, Any] = field(default_factory=dict)
    targets: List[str] = field(default_factory=list)  # every relevant URL (multi-URL jobs); `target` stays one link


def playwright_available() -> bool:
    """Return True if Playwright Python bindings are importable."""
    try:
        import playwright.sync_api  # noqa: F401

        return True
    except ImportError:
        return False


def is_antibot_response(status_code: int, headers: Mapping[str, str], body: str) -> Tuple[bool, str]:
    """Detect Cloudflare or CAPTCHA/bot-challenge gates without attempting to bypass them."""
    lowered = body[:8000].lower()
    cf_mitigated = str(headers.get("cf-mitigated", "")).lower()
    if cf_mitigated == "challenge":
        return True, f"HTTP {status_code}: blocked by Cloudflare challenge (cf-mitigated)"
    if status_code in (403, 429, 503):
        for sig in CLOUDFLARE_SIGNATURES:
            if sig in lowered:
                return True, f"HTTP {status_code}: target site returned an anti-bot/Cloudflare challenge page"
    return False, ""


def build_request_headers(custom: Any) -> Dict[str, str]:
    """Merge job-supplied headers over DEFAULT_HTTP_HEADERS, matching header names case-insensitively."""
    headers = dict(DEFAULT_HTTP_HEADERS)
    if isinstance(custom, dict):
        for key, value in custom.items():
            name = str(key)
            for existing in [k for k in headers if k.lower() == name.lower()]:
                del headers[existing]
            headers[name] = str(value)
    return headers


def find_node_binary() -> Optional[str]:
    """Locate a Node.js binary: $NODE_BINARY, Playwright's bundled driver node, then PATH."""
    candidates = [os.environ.get("NODE_BINARY", "").strip()]
    try:
        import playwright

        candidates.append(os.path.join(os.path.dirname(playwright.__file__), "driver", "node"))
    except ImportError:
        pass
    candidates.append(shutil.which("node") or "")
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _decode_body(data: bytes, content_type: str) -> str:
    match = re.search(r"charset=([\w.-]+)", content_type or "", re.IGNORECASE)
    encoding = match.group(1) if match else "utf-8"
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


SENSITIVE_HEADERS = {"authorization", "cookie", "proxy-authorization", "x-api-key", "api-key", "x-auth-token"}
BODY_EXCERPT_CHARS = 4000


def redact_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """Copy of request headers safe to store in run history (credential values masked)."""
    return {str(k): ("***" if str(k).lower() in SENSITIVE_HEADERS else str(v)) for k, v in headers.items()}


def response_details(
    via: str, status_code: int, headers: Mapping[str, str], text: str, final_url: Optional[str]
) -> Dict[str, Any]:
    return {
        "fetcher": via,
        "status": status_code,
        "final_url": final_url,
        "content_type": str(headers.get("content-type", "")),
        "body_chars": len(text),
        "headers": {str(k): str(v) for k, v in headers.items()},
        "body_excerpt": text[:BODY_EXCERPT_CHARS],
    }


def extract_json_path(data: Any, path: str) -> Any:
    """Resolve a dot/index path like 'data.shows.0.available' or 'items.length'."""
    if not path:
        return data
    current = data
    for raw_part in path.split("."):
        part = raw_part.strip()
        if not part:
            continue
        if part == "length" and isinstance(current, (list, dict, str)):
            current = len(current)
            continue
        if isinstance(current, list):
            try:
                idx = int(part)
                current = current[idx]
            except (ValueError, IndexError):
                return None
        elif isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _split_keywords(raw: str) -> List[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


MULTI_HASH_PREFIX = "multi:"


def _dump_multi_hash(page_hashes: Mapping[str, str]) -> str:
    return MULTI_HASH_PREFIX + json.dumps(dict(page_hashes), sort_keys=True, separators=(",", ":"))


def _load_multi_hash(raw: Optional[str]) -> Optional[Dict[str, str]]:
    """Per-URL fingerprints stored by a previous multi-URL change check, or None (no/foreign baseline)."""
    if not raw or not str(raw).startswith(MULTI_HASH_PREFIX):
        return None
    try:
        value = json.loads(str(raw)[len(MULTI_HASH_PREFIX):])
    except ValueError:
        return None
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else None


def job_urls(cfg: Mapping[str, Any]) -> List[str]:
    """The job's target URLs: config["urls"] (multi-URL jobs) or the single config["url"], de-duplicated."""
    urls: List[str] = []
    raw = cfg.get("urls")
    if isinstance(raw, list):
        urls = [str(u).strip() for u in raw if str(u or "").strip()]
    if not urls and str(cfg.get("url") or "").strip():
        urls = [str(cfg["url"]).strip()]
    return list(dict.fromkeys(urls))


def _url_labels(urls: List[str]) -> Dict[str, str]:
    """Short, unique display labels for URLs: the last path segment, or host+path when that is ambiguous."""
    from urllib.parse import urlparse

    def last_segment(u: str) -> str:
        parsed = urlparse(u)
        seg = [p for p in parsed.path.split("/") if p]
        return (seg[-1] if seg else parsed.netloc) + (f"?{parsed.query}" if parsed.query else "")

    short = {u: last_segment(u) for u in urls}
    if len(set(short.values())) == len(urls):
        return short
    return {u: (urlparse(u).netloc + urlparse(u).path) or u for u in urls}


def _condition_needs_body(match_mode: str, match_value: Any) -> bool:
    """True when a text condition can only be decided from a response body (so HEAD can never satisfy it)."""
    mode = (match_mode or "contains_all").lower()
    if mode == "status_code":
        return False
    if mode == "content_changed":
        return True
    if mode == "regex":
        return bool(str(match_value or ""))
    return bool(_split_keywords(str(match_value or "")))


def _evaluate_text_condition(
    text: str,
    status_code: int,
    match_mode: str,
    match_value: str,
    case_sensitive: bool,
    prev_hash: Optional[str],
) -> Tuple[bool, str, str]:
    """Evaluate webpage/text conditions uniformly. Returns (matched, summary, content_hash)."""
    content_hash = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:16]
    haystack = text if case_sensitive else text.lower()
    mode = (match_mode or "contains_all").lower()

    if mode == "status_code":
        expected = int(match_value or 200)
        matched = status_code == expected
        return matched, f"HTTP {status_code} ({'matched' if matched else f'expected {expected}'})", content_hash

    if mode == "content_changed":
        if prev_hash is None:
            return False, f"HTTP {status_code}: baseline snapshot captured ({content_hash})", content_hash
        matched = content_hash != prev_hash
        return matched, (
            f"HTTP {status_code}: content changed ({prev_hash} -> {content_hash})"
            if matched
            else f"HTTP {status_code}: no content change"
        ), content_hash

    if mode == "regex":
        flags = 0 if case_sensitive else re.IGNORECASE
        found = re.search(match_value or "", text, flags)
        matched = found is not None
        detail = f"matched '{found.group(0)[:80]}'" if found else f"regex /{match_value}/ not found"
        return matched, f"HTTP {status_code}: {detail}", content_hash

    keywords = _split_keywords(match_value)
    if not keywords:
        matched = 200 <= status_code < 400
        return matched, f"HTTP {status_code} (no keyword filter)", content_hash

    needles = keywords if case_sensitive else [k.lower() for k in keywords]
    present = [orig for orig, n in zip(keywords, needles) if n in haystack]
    missing = [orig for orig, n in zip(keywords, needles) if n not in haystack]

    if mode == "contains_any":
        matched = len(present) > 0
        summary = f"HTTP {status_code}: found [{', '.join(present)}]" if matched else f"HTTP {status_code}: none of [{', '.join(keywords)}] found"
        return matched, summary, content_hash

    if mode == "not_contains":
        matched = len(present) == 0
        summary = f"HTTP {status_code}: keyword(s) absent" if matched else f"HTTP {status_code}: still contains [{', '.join(present)}]"
        return matched, summary, content_hash

    matched = len(missing) == 0
    summary = (
        f"HTTP {status_code}: all keywords matched [{', '.join(present)}]"
        if matched
        else f"HTTP {status_code}: missing [{', '.join(missing)}]"
    )
    return matched, summary, content_hash


def _evaluate_api_condition(
    extracted: Any,
    status_code: int,
    match_mode: str,
    match_value: str,
    case_sensitive: bool,
    prev_hash: Optional[str],
) -> Tuple[bool, str, str]:
    serialized = json.dumps(extracted, sort_keys=True, default=str)
    content_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
    mode = (match_mode or "truthy").lower()

    if mode == "content_changed":
        if prev_hash is None:
            return False, f"API {status_code}: baseline captured ({content_hash})", content_hash
        matched = content_hash != prev_hash
        return matched, f"API {status_code}: {'value changed' if matched else 'unchanged'}", content_hash

    if mode == "truthy":
        matched = bool(extracted)
        return matched, f"API {status_code}: value={str(extracted)[:120]} ({'truthy' if matched else 'falsy'})", content_hash

    if mode == "equals":
        matched = str(extracted) == str(match_value)
        return matched, f"API {status_code}: {extracted!r} == {match_value!r} -> {matched}", content_hash

    if mode == "not_equals":
        matched = str(extracted) != str(match_value)
        return matched, f"API {status_code}: {extracted!r} != {match_value!r} -> {matched}", content_hash

    if mode in ("gt", "lt", "len_gt"):
        try:
            num = len(extracted) if mode == "len_gt" else float(extracted)
            threshold = float(match_value or 0)
            matched = num < threshold if mode == "lt" else num > threshold
            return matched, f"API {status_code}: {num} vs {threshold} -> {matched}", content_hash
        except (TypeError, ValueError):
            return False, f"API {status_code}: non-numeric value {extracted!r}", content_hash

    if mode == "regex":
        flags = 0 if case_sensitive else re.IGNORECASE
        matched = re.search(match_value or "", serialized, flags) is not None
        return matched, f"API {status_code}: regex {'matched' if matched else 'not matched'}", content_hash

    text = str(extracted)
    matched = (match_value in text) if case_sensitive else (match_value.lower() in text.lower())
    return matched, f"API {status_code}: contains '{match_value}' -> {matched}", content_hash


def _parse_script_json_output(stdout: str) -> Optional[Dict[str, Any]]:
    """If a script prints JSON with a 'matched' boolean (full stdout or last line), parse it."""
    stripped = (stdout or "").strip()
    if not stripped:
        return None
    for candidate in (stripped, stripped.splitlines()[-1].strip()):
        if not candidate.startswith("{"):
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and "matched" in obj:
                return obj
        except json.JSONDecodeError:
            continue
    return None


class JobExecutor:
    """Executes individual cron jobs, updates HA entities/events, and dispatches notifications."""

    def __init__(self, db: SchedulerDB, dispatcher: NotificationDispatcher):
        self.db = db
        self.dispatcher = dispatcher
        self._browser_sem = asyncio.Semaphore(2)

    async def execute_job(self, job: Dict[str, Any], force_notify_test: bool = False) -> Dict[str, Any]:
        started_dt = datetime.now(timezone.utc)
        started_iso = started_dt.isoformat()
        t0 = time.monotonic()

        result = await self._run_by_type(job)
        duration_ms = int((time.monotonic() - t0) * 1000)
        finished_dt = datetime.now(timezone.utc)
        finished_iso = finished_dt.isoformat()

        should_notify = self._should_notify(job, result, finished_dt, force_notify_test)
        notified = False
        if should_notify:
            notified = await self._dispatch_notifications(job, result, finished_iso)

        # Publish Home Assistant native entity states & event trigger (non-blocking best-effort)
        await publish_ha_job_state(
            job=job,
            status=result.status,
            matched=result.matched,
            summary=result.summary,
            target=result.target,
            excerpt=result.output_excerpt,
            timestamp=finished_iso,
        )
        if result.matched or (result.status in ("error", "blocked") and job.get("notify_on_error")) or force_notify_test:
            await fire_ha_job_event(
                job=job,
                event_name=job.get("ha_event_name") or "cron_scheduler_triggered",
                event_data={
                    "job_id": job["id"],
                    "job_name": job["name"],
                    "job_slug": job["slug"],
                    "job_type": job["job_type"],
                    "status": result.status,
                    "matched": result.matched,
                    "notified": notified,
                    "summary": result.summary,
                    "target": result.target,
                    "excerpt": result.output_excerpt[:500],
                    "timestamp": finished_iso,
                },
            )

        next_run_iso: Optional[str] = None
        if job.get("enabled"):
            try:
                sched = CronSchedule.parse(job["cron_expr"])
                next_run_iso = (
                    sched.next_run_after(finished_dt, job.get("timezone") or "UTC")
                    .astimezone(timezone.utc)
                    .isoformat()
                )
            except Exception:
                next_run_iso = None

        return self.db.record_job_execution(
            job_id=job["id"],
            started_at=started_iso,
            finished_at=finished_iso,
            duration_ms=duration_ms,
            status=result.status,
            matched=result.matched,
            notified=notified,
            summary=result.summary,
            output_excerpt=result.output_excerpt,
            error=result.error,
            details=result.details,
            next_run_at=next_run_iso,
            last_hash=result.content_hash,
        )

    async def _run_by_type(self, job: Dict[str, Any]) -> ExecutionResult:
        jtype = job.get("job_type", "http")
        if jtype == "http":
            return await self._run_multi(job, self._run_http)
        if jtype == "api":
            return await self._run_multi(job, self._run_api)
        if jtype == "command":
            return await self._run_command(job)
        if jtype == "reminder":
            return self._run_reminder(job)
        return ExecutionResult(
            status="error",
            matched=False,
            summary=f"Unknown job_type: {jtype}",
            error=f"Unknown job_type: {jtype}",
        )

    async def _fetch_httpx(
        self, cfg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Mapping[str, str], str]:
        url = (cfg.get("url") or "").strip()
        if not url:
            raise ValueError("URL is required")
        method = (cfg.get("method") or "GET").upper()
        timeout = float(cfg.get("timeout_seconds") or os.environ.get("SCHEDULER_REQUEST_TIMEOUT", "25"))
        headers = build_request_headers(cfg.get("headers"))

        body = cfg.get("body")
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.request(method, url, headers=headers, content=body if body else None)
            if meta is not None:
                meta["final_url"] = str(resp.url)
            return resp.status_code, resp.headers, resp.text

    async def _fetch_node(
        self, cfg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Mapping[str, str], str]:
        """Fetch with Node.js's built-in https stack (the runtime Postman uses) via app/node_fetch.mjs.

        Some Cloudflare-protected sites (e.g. BookMyShow) reject Python's/curl's TLS fingerprint but
        accept Node's, which is why a page can load in Postman yet return 403 from httpx.
        """
        url = (cfg.get("url") or "").strip()
        if not url:
            raise ValueError("URL is required")
        node_bin = find_node_binary()
        if not node_bin:
            raise RuntimeError("Node.js is not available; install playwright or set NODE_BINARY, or use the httpx client")
        timeout = float(cfg.get("timeout_seconds") or os.environ.get("SCHEDULER_REQUEST_TIMEOUT", "25"))
        request = {
            "url": url,
            "method": (cfg.get("method") or "GET").upper(),
            "headers": build_request_headers(cfg.get("headers")),
            "body": str(cfg["body"]) if cfg.get("body") else None,
            "timeout_ms": int(timeout * 1000),
        }
        proc = await asyncio.create_subprocess_exec(
            node_bin,
            NODE_FETCH_SCRIPT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=tempfile.gettempdir(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(json.dumps(request).encode("utf-8")), timeout=timeout + 10
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"Node fetch timed out after {timeout:.0f}s")
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Node fetch failed: {err or f'exit code {proc.returncode}'}")
        result = json.loads(stdout)
        resp_headers = httpx.Headers([(str(k), str(v)) for k, v in result.get("headers", [])])
        data = base64.b64decode(result.get("body_b64") or "")
        if meta is not None:
            meta["final_url"] = result.get("url")
        return int(result["status"]), resp_headers, _decode_body(data, resp_headers.get("content-type", ""))

    @staticmethod
    def _plain_client(cfg: Dict[str, Any]) -> str:
        """Resolve the job's non-browser HTTP client.

        An explicit "httpx" or "node" is honoured. Anything else ("auto", unset, or the retired "curl")
        uses Node.js when a binary is available, since Cloudflare accepts Node's TLS fingerprint on sites
        where it rejects Python's (notably with the older OpenSSL in the add-on container).
        """
        client = str(cfg.get("http_client") or "").strip().lower()
        if client in ("httpx", "node"):
            return client
        return "node" if find_node_binary() else "httpx"

    async def _fetch_for_job(
        self, cfg: Dict[str, Any], use_js: bool = False, trace: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Mapping[str, str], str, str]:
        """Fetch a job's URL and return (status, headers, text, via).

        `via` names the fetcher that produced the response for run summaries. Plain fetches only:
        - "auto" resolves to Node.js; if Node itself fails, the job falls back to httpx.
        - an httpx response that is a Cloudflare/anti-bot block page is retried once with Node.js, which
          is what makes Postman-reachable pages (e.g. BookMyShow) work. Both return the server's HTML.
        Render-JS (headless Chromium) results are never swapped for a non-rendered Node fetch, since that
        would feed different content into change detection and negative keyword checks.

        If `trace` is given, it is filled with the request, every attempt, and the final response for run history.
        """
        trace = trace if trace is not None else {}
        trace["request"] = {
            "method": (cfg.get("method") or "GET").upper(),
            "url": (cfg.get("url") or "").strip(),
            "render_js": use_js,
            "http_client": cfg.get("http_client") or "auto",
            "headers": redact_headers(build_request_headers(cfg.get("headers"))),
        }
        attempts: List[Dict[str, Any]] = trace.setdefault("attempts", [])

        async def attempt(name: str, fetch: Any) -> Tuple[int, Mapping[str, str], str]:
            meta: Dict[str, Any] = {}
            t0 = time.monotonic()
            entry: Dict[str, Any] = {"fetcher": name}
            attempts.append(entry)
            try:
                status_code, headers, text = await fetch(cfg, meta)
            except Exception as exc:
                entry.update(ms=int((time.monotonic() - t0) * 1000), error=str(exc))
                raise
            entry.update(
                ms=int((time.monotonic() - t0) * 1000),
                status=status_code,
                body_chars=len(text),
                blocked=is_antibot_response(status_code, headers, text)[0],
            )
            trace["_final_url"] = meta.get("final_url")
            return status_code, headers, text

        def done(status_code: int, headers: Mapping[str, str], text: str, via: str):
            trace["response"] = response_details(via, status_code, headers, text, trace.pop("_final_url", None))
            return status_code, headers, text, via

        if use_js:
            return done(*await attempt("JS", self._fetch_playwright), "JS")

        explicit = str(cfg.get("http_client") or "").strip().lower() in ("httpx", "node")
        client = self._plain_client(cfg)
        if client == "node":
            try:
                return done(*await attempt("node", self._fetch_node), "node")
            except Exception as exc:
                if explicit:
                    raise
                logger.warning("Node.js fetch of %s failed (%s); falling back to httpx", cfg.get("url"), exc)
                return done(*await attempt("httpx", self._fetch_httpx), "httpx, after node failed")

        status_code, headers, text = await attempt("httpx", self._fetch_httpx)
        if is_antibot_response(status_code, headers, text)[0] and find_node_binary():
            logger.info("httpx fetch of %s was blocked by anti-bot protection; retrying with Node.js", cfg.get("url"))
            first_url = trace.get("_final_url")
            try:
                return done(*await attempt("node", self._fetch_node), "node, after httpx was blocked")
            except Exception as exc:  # keep the original blocked response
                logger.warning("Node.js retry failed: %s", exc)
                trace["_final_url"] = first_url
        return done(status_code, headers, text, "httpx")

    @staticmethod
    def _fetch_playwright_sync(
        cfg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Mapping[str, str], str]:
        """Render a JS/SSR webpage using sync Playwright in an isolated worker thread."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed in this environment. Run inside the HAOS add-on container or install playwright."
            ) from exc

        url = (cfg.get("url") or "").strip()
        if not url:
            raise ValueError("URL is required")
        timeout_ms = int(float(cfg.get("timeout_seconds") or os.environ.get("SCHEDULER_REQUEST_TIMEOUT", "25")) * 1000)
        wait_selector = (cfg.get("wait_for_selector") or "").strip()
        wait_ms = int(cfg.get("wait_ms") or 1500)
        exec_path = (os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or "").strip()

        with sync_playwright() as p:
            launch_kwargs: Dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            }
            if exec_path and os.path.exists(exec_path):
                launch_kwargs["executable_path"] = exec_path
            browser = p.chromium.launch(**launch_kwargs)
            try:
                context_kwargs: Dict[str, Any] = {}
                if isinstance(cfg.get("headers"), dict):
                    context_kwargs["extra_http_headers"] = {str(k): str(v) for k, v in cfg["headers"].items()}
                ctx = browser.new_context(**context_kwargs)
                page = ctx.new_page()
                response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 8000))
                except Exception:
                    pass
                if wait_selector:
                    page.wait_for_selector(wait_selector, timeout=min(timeout_ms, 10000))
                elif wait_ms > 0:
                    page.wait_for_timeout(min(wait_ms, 10000))
                content = page.content()
                if meta is not None:
                    meta["final_url"] = page.url
                status_code = response.status if response else 200
                resp_headers = response.headers if response else {}
                return status_code, resp_headers, content
            finally:
                browser.close()

    async def _fetch_playwright(
        self, cfg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Mapping[str, str], str]:
        """Run Playwright Chromium bounded by a concurrency semaphore to prevent OOM."""
        async with self._browser_sem:
            return await asyncio.to_thread(self._fetch_playwright_sync, cfg, meta)

    async def _run_multi(self, job: Dict[str, Any], single: Any) -> ExecutionResult:
        """Run an HTTP/API job over every configured URL and combine the results.

        Single-URL jobs go straight to `single`. With several URLs, each is checked in turn (sequential,
        to be gentle on the target site) and the job matches when ANY (default) or ALL of them match,
        per config["multi_match"]. If a URL fails and the job did not match, the run is reported as
        error/blocked so notify_on_error and the HA entity show it.

        Change detection stores per-URL fingerprints in last_hash (MULTI_HASH_PREFIX + JSON {url: hash}),
        so the run can say which page changed, a changed URL list starts a fresh baseline instead of
        alerting, and a run where any URL failed keeps the previous baseline.
        """
        cfg = job.get("config") or {}
        urls = job_urls(cfg)
        change_mode = str(cfg.get("match_mode") or "").lower() in ("content_changed", "changed")
        prev_raw = job.get("last_hash")
        if len(urls) <= 1:
            if urls and urls[0] != (cfg.get("url") or "").strip():
                job = {**job, "config": {**cfg, "url": urls[0]}}
            if change_mode and str(prev_raw or "").startswith(MULTI_HASH_PREFIX):
                job = {**job, "last_hash": None}  # was a multi-URL baseline: start fresh, don't alert
            return await single(job)

        mode = "all" if str(cfg.get("multi_match") or "any").lower() == "all" else "any"
        results: List[Tuple[str, ExecutionResult]] = []
        for url in urls:
            sub_cfg = {**cfg, "url": url}
            sub_cfg.pop("urls", None)
            results.append((url, await single({**job, "config": sub_cfg, "last_hash": None})))

        labels = _url_labels(urls)
        failed = [(u, r) for u, r in results if r.status in ("error", "blocked")]
        page_hashes = {u: r.content_hash or "" for u, r in results}
        matched_urls: List[str] = []

        if change_mode:
            prev = _load_multi_hash(prev_raw)
            for _, r in results:  # per-URL "baseline captured" lines are meaningless here
                if r.status not in ("error", "blocked"):
                    r.summary = re.sub(r":.*$", f": fingerprint {r.content_hash}", r.summary, count=1)
            if failed:
                matched, content_hash = False, prev_raw
                verdict = f"change check skipped: {len(failed)}/{len(urls)} URLs failed"
            elif prev is None or set(prev) != set(urls):
                matched, content_hash = False, _dump_multi_hash(page_hashes)
                verdict = f"baseline captured across {len(urls)} URLs"
            else:
                matched_urls = [u for u in urls if prev[u] != page_hashes[u]]
                matched, content_hash = bool(matched_urls), _dump_multi_hash(page_hashes)
                verdict = (
                    f"content changed on {len(matched_urls)}/{len(urls)} URLs" if matched
                    else f"content unchanged across {len(urls)} URLs"
                )
            marks = [
                f"{'!' if r.status in ('error', 'blocked') else ('Δ' if u in matched_urls else '•')} {labels[u]}"
                for u, r in results
            ]
        else:
            flags = [r.matched for _, r in results]
            matched = any(flags) if mode == "any" else all(flags)
            matched_urls = [u for u, r in results if r.matched]
            content_hash = hashlib.sha256("|".join(page_hashes[u] for u in urls).encode("utf-8")).hexdigest()[:16]
            verdict = f"{sum(flags)}/{len(urls)} URLs matched (trigger on {mode.upper()})"
            marks = [
                f"{'✓' if r.matched else ('!' if r.status in ('error', 'blocked') else '✗')} {labels[u]}"
                + (f" ({r.status})" if r.status in ("error", "blocked") else "")
                for u, r in results
            ]

        if matched:
            status = "matched"
        elif failed:
            status = "blocked" if all(r.status == "blocked" for _, r in failed) else "error"
        else:
            status = "ok"

        return ExecutionResult(
            status=status,
            matched=matched,
            summary=f"{verdict}: " + ", ".join(marks),
            output_excerpt="\n\n".join(
                f"[{labels[u]}] {r.summary}\n{(r.output_excerpt or '')[:300]}" for u, r in results
            )[:2000],
            error="; ".join(f"{labels[u]}: {r.error or r.summary}" for u, r in failed)[:2000],
            content_hash=content_hash,
            # A single link: notifiers use `target` as a click URL (ntfy Click header, HA push url).
            target=matched_urls[0] if matched_urls else urls[0],
            targets=matched_urls or list(urls),
            details={
                "multi_match": mode,
                "urls": [
                    {"url": u, "status": r.status, "matched": r.matched, "summary": r.summary, "details": r.details}
                    for u, r in results
                ],
            },
        )

    async def _run_http(self, job: Dict[str, Any]) -> ExecutionResult:
        cfg = job.get("config") or {}
        url = (cfg.get("url") or "").strip()
        use_js = bool(cfg.get("render_js", False))
        method = (cfg.get("method") or "GET").upper()
        match_mode = cfg.get("match_mode", "contains_all")
        trace: Dict[str, Any] = {}
        try:
            status_code, headers, raw_text, via = await self._fetch_for_job(cfg, use_js, trace)

            blocked, block_reason = is_antibot_response(status_code, headers, raw_text)
            if blocked:
                if use_js:
                    block_reason += (
                        ". Headless Chromium is commonly blocked; if the page is server-rendered, turn off"
                        " Render JavaScript so the Node.js client is used."
                    )
                return ExecutionResult(
                    status="blocked",
                    matched=False,
                    summary=f"[{via}] {block_reason}",
                    output_excerpt=raw_text[:1000],
                    error=block_reason,
                    target=url,
                    details=trace,
                )

            if method == "HEAD" and _condition_needs_body(match_mode, cfg.get("match_value", "")):
                msg = (
                    f"HTTP {status_code}: HEAD requests return headers only (no page content), so the"
                    f" '{match_mode}' condition cannot be checked. Set HTTP Method to GET."
                )
                return ExecutionResult(
                    status="error", matched=False, summary=f"[{via}] {msg}", error=msg, target=url, details=trace
                )

            css_selector = (cfg.get("css_selector") or "").strip()
            ctype = str(headers.get("content-type", "")).lower()
            selector_matches: Optional[int] = None
            if css_selector:
                soup = BeautifulSoup(raw_text, "lxml")
                selected = soup.select(css_selector)
                selector_matches = len(selected)
                extracted_text = "\n".join(el.get_text(" ", strip=True) for el in selected)
            elif use_js or "html" in ctype or "<html" in raw_text[:500].lower():
                soup = BeautifulSoup(raw_text, "lxml")
                extracted_text = soup.get_text(" ", strip=True)
            else:
                extracted_text = raw_text

            matched, summary, content_hash = _evaluate_text_condition(
                text=extracted_text,
                status_code=status_code,
                match_mode=match_mode,
                match_value=cfg.get("match_value", ""),
                case_sensitive=bool(cfg.get("case_sensitive", False)),
                prev_hash=job.get("last_hash"),
            )
            trace["evaluation"] = {
                "match_mode": match_mode,
                "match_value": cfg.get("match_value", ""),
                "case_sensitive": bool(cfg.get("case_sensitive", False)),
                "css_selector": css_selector,
                "selector_matches": selector_matches,
                "extracted_chars": len(extracted_text),
                "matched": matched,
            }
            return ExecutionResult(
                status="matched" if matched else "ok",
                matched=matched,
                summary=f"[{via}] {summary}",
                output_excerpt=extracted_text[:2000],
                content_hash=content_hash,
                target=url,
                details=trace,
            )
        except Exception as exc:
            return ExecutionResult(
                status="error",
                matched=False,
                summary=f"HTTP check failed: {exc}",
                error=str(exc),
                target=url,
                details=trace,
            )

    async def _run_api(self, job: Dict[str, Any]) -> ExecutionResult:
        cfg = job.get("config") or {}
        url = (cfg.get("url") or "").strip()
        trace: Dict[str, Any] = {}
        try:
            status_code, headers, raw_text, via = await self._fetch_for_job(cfg, trace=trace)
            blocked, block_reason = is_antibot_response(status_code, headers, raw_text)
            if blocked:
                return ExecutionResult(
                    status="blocked",
                    matched=False,
                    summary=f"[{via}] {block_reason}",
                    output_excerpt=raw_text[:1000],
                    error=block_reason,
                    target=url,
                    details=trace,
                )
            data = json.loads(raw_text)
            extracted = extract_json_path(data, (cfg.get("json_path") or "").strip())
            matched, summary, content_hash = _evaluate_api_condition(
                extracted=extracted,
                status_code=status_code,
                match_mode=cfg.get("match_mode", "truthy"),
                match_value=str(cfg.get("match_value", "")),
                case_sensitive=bool(cfg.get("case_sensitive", False)),
                prev_hash=job.get("last_hash"),
            )
            trace["evaluation"] = {
                "json_path": (cfg.get("json_path") or "").strip(),
                "match_mode": cfg.get("match_mode", "truthy"),
                "match_value": str(cfg.get("match_value", "")),
                "extracted": json.dumps(extracted, default=str)[:BODY_EXCERPT_CHARS],
                "matched": matched,
            }
            return ExecutionResult(
                status="matched" if matched else "ok",
                matched=matched,
                summary=f"[{via}] {summary}",
                output_excerpt=json.dumps(extracted, indent=2, default=str)[:2000],
                content_hash=content_hash,
                target=url,
                details=trace,
            )
        except Exception as exc:
            return ExecutionResult(
                status="error",
                matched=False,
                summary=f"API check failed: {exc}",
                error=str(exc),
                target=url,
                details=trace,
            )

    async def _run_command(self, job: Dict[str, Any]) -> ExecutionResult:
        cfg = job.get("config") or {}
        runtime = (cfg.get("runtime") or "shell").lower()
        script_body = (cfg.get("script") or cfg.get("command") or "").strip()
        if not script_body:
            return ExecutionResult(status="error", matched=False, summary="Code/command cannot be empty", error="Empty command")

        timeout = float(cfg.get("timeout_seconds") or os.environ.get("SCHEDULER_COMMAND_TIMEOUT", "60"))
        env = {
            **os.environ,
            "SCHEDULER_JOB_ID": job["id"],
            "SCHEDULER_JOB_NAME": job["name"],
            "SCHEDULER_JOB_SLUG": job["slug"],
            "SCHEDULER_PREV_HASH": job.get("last_hash") or "",
            # Let scripts fetch Cloudflare-protected pages the same way HTTP jobs do (see node_fetch.mjs).
            "SCHEDULER_NODE_BINARY": find_node_binary() or "",
            "SCHEDULER_NODE_FETCH": NODE_FETCH_SCRIPT,
        }
        temp_path: Optional[str] = None
        try:
            if runtime == "python":
                with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as tf:
                    tf.write(script_body)
                    temp_path = tf.name
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    temp_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                target_label = "inline python3"
            elif runtime == "bash":
                with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as tf:
                    tf.write(script_body)
                    temp_path = tf.name
                proc = await asyncio.create_subprocess_exec(
                    "bash",
                    temp_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                target_label = "inline bash"
            else:
                proc = await asyncio.create_subprocess_shell(
                    script_body,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                target_label = script_body[:120]

            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return ExecutionResult(
                    status="error",
                    matched=False,
                    summary=f"Code timed out after {int(timeout)}s",
                    error=f"Timeout after {int(timeout)}s",
                    target=target_label,
                    details={"command": {"timeout_seconds": timeout, "timed_out": True}},
                )

            stdout = stdout_b.decode("utf-8", errors="replace").strip()
            stderr = stderr_b.decode("utf-8", errors="replace").strip()
            combined = stdout if not stderr else f"{stdout}\n[stderr] {stderr}".strip()
            content_hash = hashlib.sha256(stdout.encode("utf-8")).hexdigest()[:16]
            rc = proc.returncode or 0
            cmd_details = {
                "command": {
                    "exit_code": rc,
                    "match_mode": (cfg.get("match_mode") or "exit_zero").lower(),
                    "stdout": stdout[:8000],
                    "stderr": stderr[:8000],
                }
            }

            # Support structured JSON contract from any Python/Bash script
            parsed_json = _parse_script_json_output(stdout) if rc == 0 else None
            if parsed_json is not None:
                matched = bool(parsed_json.get("matched"))
                summary = str(parsed_json.get("summary") or f"Script returned matched={matched}")
                return ExecutionResult(
                    status="matched" if matched else "ok",
                    matched=matched,
                    summary=summary,
                    output_excerpt=combined[:2000],
                    content_hash=content_hash,
                    target=str(parsed_json.get("target") or target_label),
                    custom_title=parsed_json.get("title"),
                    custom_message=parsed_json.get("message"),
                    custom_payload=parsed_json.get("payload"),
                    details=cmd_details,
                )

            mode = (cfg.get("match_mode") or "exit_zero").lower()
            match_val = str(cfg.get("match_value") or "")
            if mode == "exit_nonzero":
                matched = rc != 0
                summary = f"Exit code {rc}"
            elif mode == "stdout_contains":
                matched = match_val in stdout
                summary = f"Exit {rc}: stdout {'contains' if matched else 'missing'} '{match_val}'"
            elif mode == "stdout_regex":
                matched = re.search(match_val, stdout) is not None
                summary = f"Exit {rc}: regex {'matched' if matched else 'not matched'}"
            elif mode == "output_changed":
                prev = job.get("last_hash")
                matched = prev is not None and prev != content_hash
                summary = f"Exit {rc}: {'output changed' if matched else 'output unchanged'}"
            else:
                matched = rc == 0
                summary = f"Exit code {rc}"

            return ExecutionResult(
                status="matched" if matched else ("error" if rc != 0 and mode == "exit_zero" else "ok"),
                matched=matched,
                summary=summary,
                output_excerpt=combined[:2000],
                error=stderr[:1000] if rc != 0 else "",
                content_hash=content_hash,
                target=target_label,
                details=cmd_details,
            )
        except Exception as exc:
            return ExecutionResult(status="error", matched=False, summary=f"Code execution failed: {exc}", error=str(exc))
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    @staticmethod
    def _run_reminder(job: Dict[str, Any]) -> ExecutionResult:
        cfg = job.get("config") or {}
        msg = (cfg.get("reminder_message") or job.get("description") or f"Scheduled reminder: {job['name']}").strip()
        return ExecutionResult(
            status="matched",
            matched=True,
            summary=msg,
            output_excerpt=msg,
            target="Home Assistant Reminder",
        )

    @staticmethod
    def _should_notify(
        job: Dict[str, Any], result: ExecutionResult, now: datetime, force_test: bool
    ) -> bool:
        if force_test:
            return True

        notify_on = job.get("notify_on", "match")
        is_err = result.status in ("error", "blocked")

        if is_err:
            if notify_on == "error" or job.get("notify_on_error"):
                pass
            else:
                return False
        else:
            if notify_on == "error":
                return False
            if notify_on == "match" and not result.matched:
                return False
            if notify_on == "change":
                prev_matched = job.get("last_matched")
                if prev_matched is not None and bool(prev_matched) == bool(result.matched) and result.status != "matched":
                    return False
                if not result.matched and prev_matched is None:
                    return False

        cooldown = int(job.get("cooldown_minutes") or 0)
        last_notified = job.get("last_notified_at")
        if cooldown > 0 and last_notified and not is_err:
            try:
                last_dt = datetime.fromisoformat(last_notified)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if now - last_dt < timedelta(minutes=cooldown):
                    return False
            except ValueError:
                pass
        return True

    async def _dispatch_notifications(
        self, job: Dict[str, Any], result: ExecutionResult, timestamp: str
    ) -> bool:
        channels = self.db.list_channels()
        explicit_ids = set(job.get("channel_ids") or [])
        if explicit_ids:
            targets = [c for c in channels if c["enabled"] and c["id"] in explicit_ids]
        else:
            targets = [c for c in channels if c["enabled"] and c["is_default"]]

        if not targets:
            logger.warning("Job %s triggered notification but no enabled channels matched", job["name"])
            return False

        payload_val = result.custom_payload
        if isinstance(payload_val, (dict, list)):
            payload_str = json.dumps(payload_val)
        elif payload_val is not None:
            payload_str = str(payload_val)
        else:
            payload_str = ""

        context = {
            "job_id": job["id"],
            "job_name": job["name"],
            "job_slug": job["slug"],
            "status": result.status,
            "matched": result.matched,
            "summary": result.summary,
            "target": result.target,
            "targets": "\n".join(result.targets) if result.targets else result.target,
            "excerpt": result.output_excerpt[:300],
            "error": result.error,
            "payload": payload_str,
            "timestamp": timestamp,
        }
        title = result.custom_title or render_template(job.get("message_title") or "Cron Alert: {{job_name}}", context)
        message = result.custom_message or render_template(job.get("message_template") or "{{summary}}", context)

        overrides = (job.get("config") or {}).get("webhook_overrides") or {}
        webhook_traces: List[Dict[str, Any]] = []
        any_sent = False
        for ch in targets:
            effective_ch = ch
            if ch.get("channel_type") == "webhook" and isinstance(overrides, dict):
                ov = overrides.get(ch["id"])
                if isinstance(ov, dict):
                    merged_cfg = dict(ch.get("config") or {})
                    base_headers = merged_cfg.get("headers") if isinstance(merged_cfg.get("headers"), dict) else {}
                    ov_headers = ov.get("headers") if isinstance(ov.get("headers"), dict) else {}
                    if base_headers or ov_headers:
                        merged_cfg["headers"] = {**base_headers, **ov_headers}
                    if ov.get("body") not in (None, ""):
                        merged_cfg["body"] = ov["body"]
                    effective_ch = {**ch, "config": merged_cfg}
            ok, detail, trace = await self.dispatcher.send_to_channel_with_trace(effective_ch, title, message, context)
            if trace is not None:
                webhook_traces.append(trace)
            if ok:
                any_sent = True
            else:
                logger.warning("Failed notifying via %s: %s", ch["name"], detail)
        if webhook_traces:
            result.details["webhooks"] = webhook_traces
        return any_sent


class SchedulerEngine:
    """Async loop that evaluates cron schedules and dispatches due jobs."""

    def __init__(self, db: SchedulerDB, executor: JobExecutor):
        self.db = db
        self.executor = executor
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._in_flight: set[str] = set()
        self._last_minute_key: Dict[str, str] = {}

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event.clear()
        self._refresh_next_runs()
        self._task = asyncio.create_task(self._loop(), name="cron-scheduler-loop")
        logger.info("Scheduler engine started")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Scheduler engine stopped")

    def _refresh_next_runs(self) -> None:
        now = datetime.now(timezone.utc)
        for job in self.db.list_jobs():
            if not job["enabled"]:
                continue
            try:
                sched = CronSchedule.parse(job["cron_expr"])
                nxt = sched.next_run_after(now, job.get("timezone") or "UTC").astimezone(timezone.utc).isoformat()
                with self.db._lock, self.db._connect() as conn:  # noqa: SLF001
                    conn.execute("UPDATE jobs SET next_run_at = ? WHERE id = ?", (nxt, job["id"]))
            except Exception as exc:
                logger.warning("Invalid cron for job %s: %s", job["id"], exc)

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._tick()
            except Exception:
                logger.exception("Unhandled error in scheduler tick")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> None:
        now_utc = datetime.now(timezone.utc)
        for job in self.db.list_jobs():
            if not job["enabled"] or job["id"] in self._in_flight:
                continue
            try:
                sched = CronSchedule.parse(job["cron_expr"])
                tz_name = job.get("timezone") or "UTC"
                local_now = now_utc.astimezone(get_tz(tz_name))
                minute_key = local_now.strftime("%Y-%m-%d %H:%M")
                if self._last_minute_key.get(job["id"]) == minute_key:
                    continue
                if sched.matches(local_now):
                    self._last_minute_key[job["id"]] = minute_key
                    self._spawn_job(job)
            except Exception as exc:
                logger.warning("Skipping job %s in tick: %s", job.get("id"), exc)

    def _spawn_job(self, job: Dict[str, Any]) -> None:
        job_id = job["id"]
        self._in_flight.add(job_id)

        async def _runner() -> None:
            try:
                await self.executor.execute_job(job)
            finally:
                self._in_flight.discard(job_id)

        asyncio.create_task(_runner(), name=f"job-{job_id}")

    def is_running(self, job_id: str) -> bool:
        return job_id in self._in_flight

    def running_job_ids(self) -> List[str]:
        return sorted(self._in_flight)

    async def run_job_now(self, job_id: str, force_notify: bool = False) -> Optional[Dict[str, Any]]:
        job = self.db.get_job(job_id)
        if not job:
            return None
        self._in_flight.add(job_id)
        try:
            return await self.executor.execute_job(job, force_notify_test=force_notify)
        finally:
            self._in_flight.discard(job_id)
