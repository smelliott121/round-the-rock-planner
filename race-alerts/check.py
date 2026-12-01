#!/usr/bin/env python3
"""Race place alerts for Lucy.

Checks UTMB event pages listed in races.json, works out whether the races
Lucy is watching are open, full, opening soon or on a waiting list, and sends
a push notification (via ntfy.sh) when that changes for the better.

Standard library only, so it runs on GitHub Actions with no installs.

Usage:
  python check.py            normal run (used by the schedule)
  python check.py --test     send a test notification and print what it reads
"""

import datetime as dt
import html.parser
import json
import os
import re
import sys
import unicodedata
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "races.json")
STATE = os.path.join(HERE, "state.json")
UA = "Mozilla/5.0 (race-alerts for a personal training planner)"

# A status line is a whole text element on the page, e.g. "Registrations open".
# Ranked best first: when several watched races are on one page, the best wins.
STATUSES = [
    ("open", re.compile(r"^(registrations?|inscriptions?) (are )?(open|ouvertes?)$|^book now$")),
    ("waitlist", re.compile(r"^(join the )?(waiting list|waitlist|liste d'attente)$")),
    ("soon", re.compile(r"^(registrations? )?(opening|available|coming) soon$|^disponible a breve$|^proximamente$")),
    ("closed", re.compile(r"^(registrations?|inscriptions?) (are )?(closed|fermees?)$")),
    ("full", re.compile(r"^(full|sold out|complet)$")),
]
MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
DATE = re.compile(rf"\b\d{{1,2}}(st|nd|rd|th)?( ?- ?\d{{1,2}}(st|nd|rd|th)?)? ({MONTHS})[a-z]* 20\d\d\b")
CATEGORY = re.compile(r"(ws)?\d+k(m)?")  # category labels like "100k" / "ws100km" must be a whole line
RANK = {name: i for i, (name, _) in enumerate(STATUSES)}
RANK["unknown"] = len(STATUSES)

ALERT = {
    "open": ("Places OPEN", "urgent", "rotating_light,runner"),
    "waitlist": ("Waiting list open", "high", "hourglass,runner"),
    "soon": ("Opening soon", "default", "eyes,runner"),
}


def norm(text):
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text).strip().lower()


class Lines(html.parser.HTMLParser):
    """Turns a page into a list of text elements (one per text node / alt text)."""

    SKIP = {"script", "style", "noscript", "svg"}

    def __init__(self):
        super().__init__()
        self.lines, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
            return
        for key, value in attrs:
            if key in ("alt", "title", "aria-label") and value:
                self._add(value)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self._add(data)

    def _add(self, text):
        text = norm(text)
        if text:
            self.lines.append(text)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def status_of(line):
    for name, pattern in STATUSES:
        if pattern.search(line):
            return name
    return None


def read_event(page_html, match_words):
    """Find race cards and return (best_status, [descriptions of matching cards]).

    UTMB race cards read: [picture caption] STATUS, DATE, NAME, category,
    running stones, distance, elevation. So each card starts at a date line,
    its status is the status line just before that date, and the card runs
    until the next status or date line."""
    parser = Lines()
    parser.feed(page_html)
    lines = parser.lines
    words = [norm(w) for w in match_words]
    statuses = [status_of(l) for l in lines]
    dates = [i for i, l in enumerate(lines) if statuses[i] is None and DATE.search(l)]
    best, found = "unknown", []
    for k, start in enumerate(dates):
        stop = dates[k + 1] if k + 1 < len(dates) else len(lines)
        card = []
        for i in range(start, stop):
            if statuses[i]:
                break
            card.append(lines[i])
        status = next((statuses[i] for i in range(start - 1, max(start - 4, -1), -1) if statuses[i]), None)
        if status is None:  # e.g. the event's own dates in the page header
            continue
        text = " | ".join(card)
        if any((w in card) if CATEGORY.fullmatch(w) else (w in text) for w in words):
            found.append(f"{status.upper()}: {text[:140]}")
            if RANK[status] < RANK[best]:
                best = status
    return best, found, lines


TOPIC = ""


def notify(title, message, url=None, priority="default", tags="runner"):
    topic = os.environ.get("NTFY_TOPIC", "").strip() or TOPIC
    if not topic:
        print("  (no NTFY_TOPIC set, so no push sent)")
        return
    headers = {"Title": title.encode("ascii", "ignore").decode(), "Priority": priority, "Tags": tags}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"), headers=headers)
    urllib.request.urlopen(req, timeout=30).read()
    print(f"  push sent: {title}")


def main():
    test = "--test" in sys.argv
    global TOPIC
    config = json.load(open(CONFIG))
    events, TOPIC = config["events"], config.get("ntfy_topic", "")
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    today = dt.date.today().isoformat()
    summary = []

    for ev in events:
        name, url = ev["name"], ev["url"]
        print(f"\n== {name}\n   {url}")
        prev = state.get(url, {}).get("status", "new")
        try:
            status, found, lines = read_event(fetch(url), ev.get("match", ["100k"]))
        except Exception as exc:  # network blip: keep the old state, try next time
            print(f"  could not load page: {exc}")
            summary.append(f"{name}: couldn't load ({exc.__class__.__name__})")
            continue

        for item in found:
            print("  " + item)
        if test:
            print(f"  [debug] {len(lines)} text lines; first 60:")
            for line in lines[:60]:
                print("     " + line[:120])
        print(f"  status: {prev} -> {status}")
        summary.append(f"{name}: {status}")

        if status != prev:
            improved = prev == "new" or RANK[status] < RANK.get(prev, RANK["unknown"])
            if status in ALERT and improved:
                title, prio, tags = ALERT[status]
                notify(f"{title}: {name}", "\n".join(found) or f"Status is now: {status}", url, prio, tags)
            elif status == "unknown" and prev not in ("unknown", "new"):
                notify(f"Checker can't read {name}",
                       "The page layout may have changed - ask Claude to fix race-alerts/check.py.",
                       url, "low", "warning")
        state[url] = {"name": name, "status": status, "changed": today if status != prev else state.get(url, {}).get("changed", today)}

    # Date of the last check, shown in the app. It changes once a day, so the state
    # is committed daily, which also stops GitHub pausing the schedule on a quiet repo.
    state["_checked"] = today
    state.pop("_heartbeat", None)

    if test:
        notify("Test alert from Lucy's race checker",
               "If you can read this, alerts are working.\n\n" + "\n".join(summary),
               "https://utmb.world/open-registrations", "default", "white_check_mark,runner")

    with open(STATE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


if __name__ == "__main__":
    main()
