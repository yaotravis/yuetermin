#!/usr/bin/env python3
"""
Aachen Ausländeramt (RWTH Super C) Termin watcher -> Telegram.

Flow (same as clicking through the website):
  1. GET  /auslaenderamt/select2?md=1                         (session cookie)
  2. GET  /auslaenderamt/location?mdt=95&select_cnc=1&cnc-350=1  (Anliegen: RWTH Mitarbeitende & Forschende bzw. PhD)
  3. POST same URL with loc=50                                (Standort: Außenstelle RWTH, Templergraben 57)
  -> lands on /auslaenderamt/suggest, which either says "Kein freier Termin verfügbar"
     or lists the offered dates.

Env vars:
  TELEGRAM_TOKEN    bot token from @BotFather            (required)
  TELEGRAM_CHAT_ID  your chat id                          (required)
  CUTOFF_DATE       notify for slots on/before this date, YYYY-MM-DD (default 2027-02-10)
  INTERVAL_SEC      seconds between checks in loop mode   (default 180)
  RUN_MINUTES       how long loop mode runs, 0 = one check only (default 0)
  NOTIFY_ANY        "1" = also notify for slots after the cutoff (default 0)
"""
import datetime as dt
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

BASE = "https://termine.staedteregion-aachen.de/auslaenderamt"
CONCERN = "cnc-350"  # RWTH Mitarbeitende & Forschende bzw. PhD
LOCATION_URL = f"{BASE}/location?mdt=95&select_cnc=1&{CONCERN}=1"
LOC_FORM = {"loc": "50", "gps_lat": "50.77858", "gps_long": "6.07867",
            "select_location": "Standort auswählen"}
BOOK_URL = f"{BASE}/select2?md=1"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
CUTOFF = dt.date.fromisoformat(os.environ.get("CUTOFF_DATE", "2027-02-10"))
INTERVAL = int(os.environ.get("INTERVAL_SEC", "180"))
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "0"))
NOTIFY_ANY = os.environ.get("NOTIFY_ANY", "0") == "1"


def log(*a):
    print(dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


PUSHPLUS_TOKEN = os.environ.get("PUSHPLUS_TOKEN", "")      # WeChat via pushplus.plus
SERVERCHAN_KEY = os.environ.get("SERVERCHAN_SENDKEY", "")  # WeChat via sct.ftqq.com


def _post(url, data, json_body=False):
    if json_body:
        req = urllib.request.Request(url, json.dumps(data).encode(),
                                     {"Content-Type": "application/json"})
    else:
        req = urllib.request.Request(url, urllib.parse.urlencode(data).encode())
    urllib.request.urlopen(req, timeout=20).read()


def telegram(text):
    """Send the alert to every configured channel (Telegram / WeChat)."""
    title = text.splitlines()[0][:60]
    sent = False
    channels = []
    if TOKEN and CHAT_ID:
        channels.append(("telegram", lambda: _post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            {"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "true"})))
    if PUSHPLUS_TOKEN:
        channels.append(("pushplus", lambda: _post(
            "https://www.pushplus.plus/send",
            {"token": PUSHPLUS_TOKEN, "title": title,
             "content": text.replace("\n", "<br>"), "template": "html"}, json_body=True)))
    if SERVERCHAN_KEY:
        channels.append(("serverchan", lambda: _post(
            f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send",
            {"title": title, "desp": text.replace("\n", "\n\n")})))
    for name, send in channels:
        try:  # never crash the loop because of a notification channel
            send()
            sent = True
        except Exception as e:
            log(f"{name} error:", e)
    if not sent:
        log("[no notification channel worked]", text)


def fetch_suggest_page():
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", UA), ("Accept-Language", "de-DE,de;q=0.9")]
    op.open(BOOK_URL, timeout=30).read()
    op.open(LOCATION_URL, timeout=30).read()
    body = urllib.parse.urlencode(LOC_FORM).encode()
    r = op.open(LOCATION_URL, body, timeout=30)
    return r.geturl(), r.read().decode("utf-8", "replace")


def page_text(raw):
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    txt = html.unescape(re.sub(r"(?s)<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", txt)


DATE_RE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})\b")
SLOT_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})\D{0,60}?(\d{1,2}:\d{2})")


def check():
    """Returns (status, info). status: 'none' | 'slots' | 'unknown'."""
    url, raw = fetch_suggest_page()
    txt = page_text(raw)
    if "RWTH Mitarbeitende" not in txt:
        return "unknown", f"Unexpected page ({url}) – concern not selected"
    if "Kein freier Termin" in txt or "Keine Zeiten verfügbar" in txt:
        return "none", None
    # Only look at the part after the overview box to avoid unrelated dates.
    part = txt.split("Persönliche Daten", 1)[-1]
    dates = sorted({dt.date(int(y), int(m), int(d)) for d, m, y in DATE_RE.findall(part)})
    today = dt.date.today()
    dates = [d for d in dates if today <= d <= today + dt.timedelta(days=400)]
    slots = {}
    for d, t in SLOT_RE.findall(part):
        slots.setdefault(d, set()).add(t)
    if not dates:
        return "unknown", "No 'kein Termin' message and no dates found – page may have changed, check manually!"
    return "slots", (dates, slots)


def fmt(dates, slots):
    lines = []
    for d in dates[:10]:
        key = d.strftime("%d.%m.%Y")
        times = sorted(slots.get(key, []))
        lines.append(f"• {d.strftime('%a %d.%m.%Y')}" + (f"  {', '.join(times[:8])}" if times else ""))
    return "\n".join(lines)


def main():
    end = time.time() + RUN_MINUTES * 60
    last_sent = None
    fails = 0
    while True:
        try:
            status, info = check()
            fails = 0
            if status == "none":
                log("no slots")
            elif status == "slots":
                dates, slots = info
                early = [d for d in dates if d <= CUTOFF]
                log("dates:", [str(d) for d in dates], "early:", [str(d) for d in early])
                wanted = early or (dates if NOTIFY_ANY else [])
                sig = tuple(wanted)
                if wanted and sig != last_sent:
                    head = ("🚨 Ausländeramt RWTH: Termin bis "
                            f"{CUTOFF.strftime('%d.%m.%Y')} frei!") if early else \
                           "ℹ️ Ausländeramt RWTH: Termine frei (nach Cutoff)"
                    telegram(f"{head}\n{fmt(wanted, slots)}\n\nSchnell buchen: {BOOK_URL}\n"
                             "(RWTH - Außenstelle Super C → RWTH Mitarbeitende & Forschende)")
                    last_sent = sig
                elif not wanted:
                    last_sent = None
            else:
                log("unknown:", info)
                if last_sent != "unknown":
                    telegram(f"⚠️ Termin-Bot: {info}\n{BOOK_URL}")
                    last_sent = "unknown"
        except Exception as e:
            fails += 1
            log("error:", repr(e))
            if fails == 10:
                telegram(f"⚠️ Termin-Bot: 10 Fehler hintereinander ({e!r}). Läuft weiter.")
        if time.time() + INTERVAL > end:
            break
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if "--test-telegram" in sys.argv:
        telegram("✅ Termin-Bot verbunden. Ich melde mich, sobald ein früher Termin frei ist.")
    else:
        main()
