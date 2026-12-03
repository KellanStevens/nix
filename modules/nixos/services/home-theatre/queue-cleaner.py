#!/usr/bin/env python3
"""Replace downloads that Real-Debrid has dropped or that never start.

When Real-Debrid deletes a torrent it couldn't fetch (an uncached torrent with no
reachable seeders), Decypharr reports it to Radarr/Sonarr as a qBittorrent "error".
The arrs only show a warning for that and wait forever, and Decypharr's own
queue cleanup skips it (it reads status messages, while the arrs put this one in
errorMessage).

Every INTERVAL seconds this checks both queues. An item still showing the error
after GRACE seconds is removed with "blocklist", which makes the arr search for a
different release, the same as Activity -> Queue -> Remove -> Blocklist Release.

A download that makes no progress for STALL_MINUTES (Real-Debrid doesn't have it cached
and nobody is sharing it, so it sits at 0% for good) is replaced the same way.

Every MISSING_SEARCH_HOURS it also runs "Search all missing" in both (Wanted -> Missing).
The arrs search once when something is added, then only look at newly posted releases,
so an episode whose releases were all refused (Real-Debrid blocks some torrents: 451)
would otherwise stay missing for good.

Each replacement is also sent to ntfy when NTFY_TOPIC is set (see .env.example).

Logs are available with journalctl -u queue-cleaner.
"""
import json
import os
import time
import urllib.error
import urllib.request

APPS = {
    "sonarr": ("http://127.0.0.1:8989/sonarr", os.environ.get("SONARR_API_KEY", "")),
    "radarr": ("http://127.0.0.1:7878/radarr", os.environ.get("RADARR_API_KEY", "")),
}
MATCH = "qbittorrent is reporting an error"
INTERVAL = int(os.environ.get("INTERVAL", "300"))
GRACE = int(os.environ.get("GRACE", "600"))  # ride out brief Real-Debrid API hiccups
STALL_MINUTES = float(os.environ.get("STALL_MINUTES", "30"))  # 0 turns it off
MISSING_SEARCH_HOURS = float(os.environ.get("MISSING_SEARCH_HOURS", "24"))
NTFY_URL = os.environ.get("NTFY_URL", "").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
MISSING_COMMANDS = {"sonarr": {"name": "MissingEpisodeSearch", "monitored": True},
                    "radarr": {"name": "MissingMoviesSearch"}}


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def notify(title, message):
    """Post to ntfy (JSON publishing, so any characters work). Never fails the sweep."""
    if not NTFY_URL or NTFY_TOPIC in ("", "off"):
        return
    headers = {"Content-Type": "application/json"}
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
    body = {"topic": NTFY_TOPIC, "title": title, "message": message, "tags": ["recycle"], "priority": 2}
    try:
        urllib.request.urlopen(urllib.request.Request(
            NTFY_URL, data=json.dumps(body).encode(), headers=headers, method="POST"), timeout=15).close()
    except (urllib.error.URLError, TimeoutError) as exc:
        log(f"ntfy: could not send ({exc})")


def call(base, key, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{base}/api/v3{path}", data=data, method=method,
                                 headers={"X-Api-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
    return json.loads(body) if body else None


def queue(base, key):
    page = call(base, key, "GET", "/queue?page=1&pageSize=1000&includeEpisode=false&includeMovie=false")
    return page.get("records", [])


def errored(item):
    texts = [item.get("errorMessage") or ""]
    for status in item.get("statusMessages") or []:
        texts.append(status.get("title") or "")
        texts.extend(status.get("messages") or [])
    return any(MATCH in t.lower() for t in texts)


def finished(item):
    return item.get("size", 0) > 0 and item.get("sizeleft", 0) == 0


def replace(app, base, key, item, why):
    """Remove with "Blocklist Release" so the arr searches for another; True if done."""
    title = item.get("title", "?")
    try:
        # One record per episode can share a download (season packs): removing one removes it.
        call(base, key, "DELETE", f"/queue/{item['id']}?removeFromClient=true&blocklist=true&skipRedownload=false")
        log(f"{app}: blocklisted '{title}' ({why}) and searching for another release")
        notify(f"{app.capitalize()}: replacing a download", f"{title}\n{why[0].upper()}{why[1:]}; searching for another release.")
        return True
    except (urllib.error.URLError, TimeoutError) as exc:
        log(f"{app}: could not remove '{title}' ({exc})")
        return False


def sweep(first_seen, progress, now):
    """One pass over every arr; returns the download IDs still being watched.

    first_seen: download ID -> when it was first seen with the error.
    progress: download ID -> (bytes left, when that last changed).
    """
    watching = set()
    for app, (base, key) in APPS.items():
        if not key:
            continue
        try:
            items = queue(base, key)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            log(f"{app}: queue unavailable ({exc})")
            continue
        handled = set()
        for item in items:
            download_id = item.get("downloadId") or f"queue-{item['id']}"
            if download_id in handled:
                continue
            handled.add(download_id)
            if not errored(item):
                # (No downloadId: not sent to the client yet, e.g. held by a delay profile.)
                if not STALL_MINUTES or finished(item) or not item.get("downloadId"):
                    continue
                left = item.get("sizeleft", 0)
                last_left, since = progress.get(download_id, (None, now))
                if left != last_left:
                    since = now if last_left is not None else since
                progress[download_id] = (left, since)
                watching.add(download_id)
                if now - since >= STALL_MINUTES * 60 and replace(
                        app, base, key, item, f"no progress for {STALL_MINUTES:g} min"):
                    watching.discard(download_id)
                continue
            seen = first_seen.setdefault(download_id, now)
            watching.add(download_id)
            title = item.get("title", "?")
            if now - seen < GRACE:
                if seen == now:
                    log(f"{app}: '{title}' reports a download error; replacing it in {GRACE // 60} min if it stays")
                continue
            if replace(app, base, key, item, "download error"):
                watching.discard(download_id)
    return watching


def search_missing():
    for app, (base, key) in APPS.items():
        if not key:
            continue
        try:
            call(base, key, "POST", "/command", MISSING_COMMANDS[app])
            log(f"{app}: searching for everything still missing")
        except (urllib.error.URLError, TimeoutError) as exc:
            log(f"{app}: could not start the missing search ({exc})")


def main():
    log(f"watching {', '.join(a for a, (_, k) in APPS.items() if k)} every {INTERVAL}s (grace {GRACE}s)"
        + (f", stalled after {STALL_MINUTES:g} min" if STALL_MINUTES else "")
        + (f", missing search every {MISSING_SEARCH_HOURS:g} h" if MISSING_SEARCH_HOURS else "")
        + (", notifying via ntfy" if NTFY_URL and NTFY_TOPIC not in ("", "off") else ""))
    first_seen, progress = {}, {}
    # First missing search an hour after start (not on every restart), then every MISSING_SEARCH_HOURS.
    next_missing = time.time() + 3600
    while True:
        now = time.time()
        watching = sweep(first_seen, progress, now)
        first_seen = {k: v for k, v in first_seen.items() if k in watching}
        progress = {k: v for k, v in progress.items() if k in watching}
        if MISSING_SEARCH_HOURS and now >= next_missing:
            search_missing()
            next_missing = now + MISSING_SEARCH_HOURS * 3600
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
