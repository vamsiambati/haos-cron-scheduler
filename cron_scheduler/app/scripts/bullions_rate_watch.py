"""Bullions.co.in rate scraper: fetch gold (24K/22K/18K) and silver (999) rates for Telegram & Webhook.

Paste into a Cron Scheduler "Custom Code" job (runtime: Python 3) and edit the settings below.
Attach a Webhook channel (`POST`) with header `{"x-webhook-secret": "YOUR_APP_SECRET"}` and body `{{payload}}`,
and/or a Telegram channel using `{{summary}}` in Notification Body.

Output: a JSON line {"matched", "summary", "title", "message", "payload", "target"} for the scheduler;
`summary` holds the friendly rate lines (used by Telegram/UI), `payload` holds the structured JSON for the webhook body,
and diagnostic logs go to stderr.
"""

from html.parser import HTMLParser
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

# --- Settings -------------------------------------------------------------------------------
CITY = "India"                # "India" (homepage) or a city like "Hyderabad", "Mumbai", "Chennai", "Bengaluru"
PAYLOAD_FORMAT = "per_gram"   # "per_gram" (numeric 24k/22k/18k/999 + date/currency) or "per_10g" (₹-formatted 24k/22k + per_kg 999)
# --------------------------------------------------------------------------------------------

HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "text/html,*/*"}
TIMEOUT_S = 25


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def fetch(url):
    """Return (status, html). Uses the add-on's Node.js fetcher if present, else urllib."""
    node = os.environ.get("SCHEDULER_NODE_BINARY", "")
    script = os.environ.get("SCHEDULER_NODE_FETCH", "")
    if node and script and os.path.exists(node) and os.path.exists(script):
        req = {"url": url, "headers": HEADERS, "timeout_ms": TIMEOUT_S * 1000}
        p = subprocess.run([node, script], input=json.dumps(req), capture_output=True, text=True,
                           timeout=TIMEOUT_S + 10, cwd="/tmp")
        if p.returncode != 0:
            raise RuntimeError(f"node fetch failed: {p.stderr.strip()[:300]}")
        import base64
        out = json.loads(p.stdout)
        return int(out["status"]), base64.b64decode(out["body_b64"]).decode("utf-8", "replace")
    request = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


class _TableParser(HTMLParser):
    """Collect HTML tables as lists of rows -> lists of cell strings."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self._table = None
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "table":
            self._table = []
        elif t == "tr" and self._table is not None:
            self._row = []
        elif t in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._cell is not None:
            text = re.sub(r"\s+", " ", "".join(self._cell)).strip()
            self._row.append(text)
            self._cell = None
        elif t == "tr" and self._row is not None:
            if any(self._row):
                self._table.append(self._row)
            self._row = None
        elif t == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None


def _parse_int(text):
    digits = re.sub(r"[^0-9]", "", text or "")
    if not digits:
        raise ValueError(f"no numeric value in {text!r}")
    return int(digits)


def format_inr(amount):
    """Format an integer in Indian lakh/crore grouping with ₹ prefix (e.g. 143000 -> '₹1,43,000')."""
    s = str(int(round(amount)))
    if len(s) <= 3:
        return f"₹{s}"
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.append(head[-2:])
        head = head[:-2]
    if head:
        groups.append(head)
    return "₹" + ",".join(reversed(groups)) + "," + tail


def build_url(city):
    clean = (city or "").strip()
    if not clean or clean.lower() == "india":
        return "https://bullions.co.in/", "India"
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    return f"https://bullions.co.in/location/{slug}/", clean


def parse_rates(html):
    """Extract gold (24k, 22k, 18k for 1g & 10g), silver 999 (per kg & per g), and rate date."""
    parser = _TableParser()
    parser.feed(html)

    gold = {}
    for table in parser.tables:
        header = [c.lower() for c in table[0]]
        if "1 g" not in header or "10 g" not in header:
            continue
        idx_1g = header.index("1 g")
        idx_10g = header.index("10 g")
        for row in table[1:]:
            if len(row) <= max(idx_1g, idx_10g):
                continue
            label = row[0].lower()
            for karat in ("24", "22", "18"):
                if f"gold {karat} karat" in label:
                    gold[f"{karat}k"] = {
                        "1g": _parse_int(row[idx_1g]),
                        "10g": _parse_int(row[idx_10g]),
                    }
        if {"24k", "22k", "18k"}.issubset(gold):
            break

    if not {"24k", "22k", "18k"}.issubset(gold):
        raise RuntimeError(f"gold rate table missing expected karats (found: {sorted(gold)})")

    silver_match = re.search(r"Silver\s*999\s*rate\s*card:\s*([\d,]+)\s*rupees\s*per\s*kilogram", html, re.I)
    if not silver_match:
        plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        silver_match = re.search(r"Silver\s*999.*?₹\s*([\d,]+)(?:\.\d+)?\s*₹?\s*per\s*1\s*kilogram", plain, re.I)
    if not silver_match:
        raise RuntimeError("silver 999 rate not found in page")
    silver_kg = _parse_int(silver_match.group(1))
    silver_g_raw = silver_kg / 1000.0
    silver_g = int(silver_g_raw) if silver_g_raw.is_integer() else round(silver_g_raw, 2)

    plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    date_match = re.search(r"Updated\s*-\s*(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})", plain)
    if date_match:
        rate_date = time.strftime("%Y-%m-%d", time.strptime(date_match.group(1), "%d %b %Y"))
    else:
        rate_date = time.strftime("%Y-%m-%d")

    return {"date": rate_date, "gold": gold, "silver_kg": silver_kg, "silver_g": silver_g}


def build_payload(rates, city_label, payload_format):
    fmt = (payload_format or "per_gram").strip().lower()
    gold = rates["gold"]
    if fmt == "per_10g":
        return {
            "city": city_label,
            "source": "bullions.co.in",
            "gold": {
                "unit": "per_10g",
                "24k": format_inr(gold["24k"]["10g"]),
                "22k": format_inr(gold["22k"]["10g"]),
            },
            "silver": {
                "unit": "per_kg",
                "999": format_inr(rates["silver_kg"]),
            },
        }
    return {
        "date": rates["date"],
        "city": city_label,
        "source": "bullions.co.in",
        "currency": "INR",
        "gold": {
            "24k": gold["24k"]["1g"],
            "22k": gold["22k"]["1g"],
            "18k": gold["18k"]["1g"],
            "unit": "per_gram",
        },
        "silver": {
            "999": rates["silver_g"],
            "unit": "per_gram",
        },
    }


def main():
    url, city_label = build_url(CITY)
    log(f"Fetching {city_label} rates from {url}")
    status, html = fetch(url)
    if status != 200:
        raise RuntimeError(f"HTTP {status} fetching {url}")

    rates = parse_rates(html)
    payload = build_payload(rates, city_label, PAYLOAD_FORMAT)
    log(f"Parsed rates: {json.dumps(payload)}")

    gold = rates["gold"]
    summary = (
        f"{city_label} Bullion Rates ({rates['date']})\n"
        f"Gold 24K: {format_inr(gold['24k']['1g'])}/g ({format_inr(gold['24k']['10g'])}/10g)\n"
        f"Gold 22K: {format_inr(gold['22k']['1g'])}/g ({format_inr(gold['22k']['10g'])}/10g)\n"
        f"Gold 18K: {format_inr(gold['18k']['1g'])}/g ({format_inr(gold['18k']['10g'])}/10g)\n"
        f"Silver 999: ₹{rates['silver_g']}/g ({format_inr(rates['silver_kg'])}/kg)"
    )
    print(json.dumps({
        "matched": True,
        "summary": summary,
        "title": None,
        "message": None,
        "payload": payload,
        "target": url,
    }))


if __name__ == "__main__":
    main()
