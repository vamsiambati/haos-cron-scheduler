"""Paste-ready custom Python script for the Cron Scheduler & Notifier add-on.

Job settings in the UI:
  - Job Type: Custom Code / Script (command)
  - Runtime: Python 3 (Inline Script)
  - Cron Expression: */5 * * * *
"""

import json
import os
import re
from playwright.sync_api import sync_playwright

# --- Configure what to watch ---
TARGET_URL = "https://in.bookmyshow.com/cinemas/hyderabad/allu-cinemas-kokapet/buytickets/ALUC/20261217"
REQUIRED_KEYWORDS = ["Avengers", "Doomsday", "DOLBY CINEMA"]
WAIT_MS = 2500
TIMEOUT_MS = 25000

ANTIBOT_MARKERS = (
    "attention required! | cloudflare",
    "just a moment...",
    "checking your browser before accessing",
    "challenges.cloudflare.com",
)


def emit(matched: bool, summary: str, title: str = "", message: str = "") -> None:
    payload = {
        "matched": matched,
        "summary": summary,
        "target": TARGET_URL,
    }
    if title:
        payload["title"] = title
    if message:
        payload["message"] = message
    print(json.dumps(payload))


def main() -> None:
    job_name = os.environ.get("SCHEDULER_JOB_NAME", "Showtime Watch")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        try:
            page = browser.new_page()
            resp = page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            if WAIT_MS > 0:
                page.wait_for_timeout(WAIT_MS)

            status = resp.status if resp else 0
            html = page.content()
            body_text = page.inner_text("body") if page.locator("body").count() else html
        finally:
            browser.close()

    lowered = html[:8000].lower()
    if status in (403, 429, 503) and any(sig in lowered for sig in ANTIBOT_MARKERS):
        emit(
            matched=False,
            summary=f"Blocked by site anti-bot/Cloudflare challenge (HTTP {status})",
        )
        return

    norm_text = re.sub(r"\s+", " ", body_text)
    lower_body = norm_text.lower()
    missing = [kw for kw in REQUIRED_KEYWORDS if kw.lower() not in lower_body]

    if missing:
        emit(
            matched=False,
            summary=f"HTTP {status}: waiting for [{', '.join(missing)}]",
        )
        return

    # Extract matching context lines for the notification body
    lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
    hits = [ln for ln in lines if any(kw.lower() in ln.lower() for kw in REQUIRED_KEYWORDS)][:5]
    snippet = " | ".join(hits) if hits else "Keywords found on page"

    emit(
        matched=True,
        summary=f"Available! Matched all keywords ({snippet[:140]})",
        title=f"Tickets Open: {job_name}",
        message=f"All keywords matched: {', '.join(REQUIRED_KEYWORDS)}\nMatches: {snippet}\nBook: {TARGET_URL}",
    )


if __name__ == "__main__":
    main()
