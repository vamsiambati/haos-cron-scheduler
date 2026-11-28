"""BookMyShow showtime watch: alert when a movie opens for booking in a given format on given dates.

Paste into a Cron Scheduler "Custom Code" job (runtime: Python 3) and edit the settings below.

How it decides
- Each date's cinema page (…/buytickets/<VENUE>/<YYYYMMDD>) embeds the show list as JSON in
  window.__INITIAL_STATE__. The script reads that, not the page text: the words "DOLBY CINEMA"
  also appear in the cinema's terms & conditions on every page, so a keyword check would falsely match.
- A date counts only if BookMyShow actually served that date: for dates that are not open yet it
  redirects to another day (usually today), whose shows must not be mistaken for the requested date.
- A show is bookable when its AvailStatus is not "0" (the page greys out "0" shows and disables them;
  "1"/"2" are drawn amber = filling fast, "3" green = available).

Output: a JSON line {"matched", "summary", "title", "message", "target"} for the scheduler (title and
message are left null so the job's Notification Title and Notification Body templates apply);
progress and per-date findings go to stderr, which the run's "Request & response details" shows.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

# --- Settings -------------------------------------------------------------------------------
VENUE_URL = "https://in.bookmyshow.com/cinemas/hyderabad/allu-cinemas-kokapet/buytickets/ALUC/{date}"
DATES = ["20261217", "20261218", "20261219", "20261220"]  # YYYYMMDD
MOVIE = "Doomsday"          # case-insensitive substring of the movie title
FORMAT = "DOLBY CINEMA"     # case-insensitive substring of the format / show attributes
REQUIRE_SEATS = True        # True: only shows that are not greyed out (sold out) count
# ---------------------------------------------------------------------------------------------

HEADERS = {"User-Agent": "PostmanRuntime/7.43.0", "Accept": "*/*", "Cache-Control": "no-cache"}
TIMEOUT_S = 25        # per page
TIME_BUDGET_S = 240   # whole run; keep below the job's timeout (template: 300s) so results are always reported


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def fetch(url):
    """Return (status, html). Uses the add-on's Node.js fetcher (Cloudflare accepts it), else urllib."""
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


def initial_state(html):
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not m:
        return None
    state, _ = json.JSONDecoder().raw_decode(html[m.end():])
    return state


def showtimes_payload(state, date):
    """Return (data, served_date) for the page's show list, preferring the requested date.

    For a date that is not open yet, BookMyShow redirects to another day (usually today), so the
    page then only carries that other day's shows; served_date tells the caller which day it is.
    """
    queries = ((state or {}).get("venueShowtimesFunctionalApi") or {}).get("queries") or {}
    found = [(q.get("data") or {}, (q.get("originalArgs") or {}).get("dateCode"))
             for key, q in queries.items() if key.startswith("getShowtimesByVenue") and q.get("data")]
    for data, served in found:
        if served == date:
            return data, served
    return found[0] if found else (None, None)


def check_date(date):
    """Return a dict describing what is on sale for MOVIE on `date`."""
    url = VENUE_URL.format(date=date)
    label = time.strftime("%d %b", time.strptime(date, "%Y%m%d"))
    status, html = fetch(url)
    if status != 200:
        blocked = "cloudflare" in html[:5000].lower()
        raise RuntimeError(f"HTTP {status}{' (Cloudflare block page)' if blocked else ''}")
    state = initial_state(html)
    data, served = showtimes_payload(state, date)
    if data is None:
        raise RuntimeError("show data not found in page (BookMyShow layout may have changed)")

    details = data.get("showDetailsTransformed") or {}
    served = details.get("Date") or served
    listed = {d.get("DateCode"): d for d in data.get("ShowDatesArray") or []}
    result = {"date": date, "label": label, "url": url, "served_date": served,
              "date_listed": date in listed and not listed[date].get("isDisabled"),
              "movie_formats": [], "shows": []}
    if served != date:
        return result  # BookMyShow fell back to another day: this date is not open

    want_movie, want_fmt = MOVIE.lower(), FORMAT.lower()
    for event in details.get("Event") or []:
        for child in event.get("ChildEvents") or []:
            name = f"{event.get('EventTitle', '')} {child.get('EventName', '')}"
            if want_movie not in name.lower():
                continue
            fmt = child.get("EventDimension") or child.get("EventName") or "?"
            result["movie_formats"].append(f"{fmt} ({child.get('EventLanguage', '?')})")
            for show in child.get("ShowTimes") or []:
                haystack = " ".join(str(show.get(k) or "") for k in ("Attributes", "ScreenName"))
                haystack += f" {child.get('EventDimension', '')} {child.get('EventName', '')}"
                if want_fmt not in haystack.lower():
                    continue
                avail = str(show.get("AvailStatus", ""))
                result["shows"].append({
                    "time": show.get("ShowTime"),
                    "language": child.get("EventLanguage"),
                    "screen": show.get("ScreenName"),
                    "avail_status": avail,
                    "bookable": avail != "0",
                })
    return result


def main():
    results, errors = [], []
    via_node = all(os.path.exists(os.environ.get(k, "") or "/nonexistent") for k in ("SCHEDULER_NODE_BINARY", "SCHEDULER_NODE_FETCH"))
    log(f"Checking {MOVIE} / {FORMAT} on {', '.join(DATES)} via {'Node.js' if via_node else 'Python urllib'}")
    started = time.monotonic()
    for i, date in enumerate(DATES):
        if i and time.monotonic() - started > TIME_BUDGET_S - (TIMEOUT_S + 10):  # always try the first date
            errors.append(f"{date}: skipped (time budget)")
            log(f"{date}: skipped, run time budget reached")
            continue
        if i:
            time.sleep(1)  # be gentle: one request per second
        try:
            r = check_date(date)
            results.append(r)
            counted = [s for s in r["shows"] if s["bookable"] or not REQUIRE_SEATS]
            log(f"{r['label']}: served={r['served_date']} {MOVIE} formats={sorted(set(r['movie_formats'])) or 'none'} "
                f"{FORMAT} shows={[(s['time'], s['language'], s['avail_status']) for s in r['shows']]} counted={len(counted)}")
        except Exception as exc:  # keep checking the other dates
            errors.append(f"{date}: {exc}")
            log(f"{date}: ERROR {exc}")

    if not results:
        print(f"All date checks failed: {'; '.join(errors)}", file=sys.stderr)
        sys.exit(1)  # scheduler records the run as an error

    open_dates = []
    for r in results:
        counted = [s for s in r["shows"] if s["bookable"] or not REQUIRE_SEATS]
        if counted:
            open_dates.append((r, counted))

    if open_dates:
        lines = []
        for r, shows in open_dates:
            times = ", ".join(f"{s['time']} {s['language'] or ''}".strip() for s in shows)
            lines.append(f"{r['label']}: {times}" if len(open_dates) == 1 else f"{r['label']}: {times}\n{r['url']}")
        summary = f"{MOVIE} {FORMAT} tickets opened!\n" + "\n".join(lines)
        title, message, target = None, None, open_dates[0][0]["url"]
    else:
        notes = []
        for r in results:
            if r["served_date"] != r["date"]:
                notes.append(f"{r['label']}: date not open")
            elif r["shows"]:
                notes.append(f"{r['label']}: {FORMAT} sold out")
            elif r["movie_formats"]:
                notes.append(f"{r['label']}: {MOVIE} only in {', '.join(sorted(set(r['movie_formats'])))}")
            else:
                notes.append(f"{r['label']}: {MOVIE} not listed")
        summary = f"No {FORMAT} shows for {MOVIE} yet.\n" + "\n".join(notes)
        title, message, target = None, None, VENUE_URL.format(date=DATES[0])

    if errors:
        summary += "\nFailed: " + "; ".join(errors)
    print(json.dumps({"matched": bool(open_dates), "summary": summary, "title": title,
                      "message": message, "target": target}))


if __name__ == "__main__":
    main()
