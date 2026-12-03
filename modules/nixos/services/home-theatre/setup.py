import http.cookiejar
import json
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path("/var/lib/home-theatre")
ENV_FILE = ROOT / ".env"
DECYPHARR_CONFIG = ROOT / "services/decypharr/config/config.json"

# Public torrent indexers (Prowlarr definition names). Cloudflare-fronted ones get FlareSolverr.
INDEXERS = ["1337x", "thepiratebay", "yts", "eztv", "nyaasi", "uindex"]
# Removed if present: LimeTorrents kept timing out, adding about a minute to every search.
RETIRED_INDEXERS = {"limetorrents"}
FLARESOLVERR_INDEXERS = {"1337x", "eztv", "uindex"}

# Quality profile: anything 1080p/2160p except remuxes (too heavy to stream remotely); 2160p preferred.
PROFILE_NAME = "4K (1080p fallback)"
PROFILE_ALLOWED = {
    "radarr": ["WEB 1080p", "Bluray-1080p", "WEB 2160p", "Bluray-2160p"],
    "sonarr": ["HDTV-1080p", "WEB 1080p", "Bluray-1080p", "HDTV-2160p", "WEB 2160p", "Bluray-2160p"],
}

# Releases matching these are rejected outright (score below the profile minimum).
REJECT_FORMATS = {"Upscaled": r"\b(AI[ ._-]?)?upscal(e|ed|ing)\b"}

# Caddy publishes each application under its own path.
PORTS = {"radarr": 7878, "sonarr": 8989, "prowlarr": 9696}
JELLYFIN_BASE = "/jellyfin"


def internal_url(app):
    return f"http://127.0.0.1:{PORTS[app]}/{app}"


# Host names the containers use to reach the arrs; always allowed when TRUSTED_HOSTNAMES is set.
INTERNAL_HOSTS = ["localhost", "127.0.0.1", "radarr", "sonarr", "prowlarr"]

# Seerr Notification.MEDIA_FAILED. Not MEDIA_AVAILABLE: most requests come from pressing Play,
# so you're already watching when it arrives.
SEERR_NOTIFY_TYPES = 16

# Seerr DiscoverSliderType.RECENT_REQUESTS
SEERR_RECENT_REQUESTS = 2

JELLYFIN_AUTH = 'MediaBrowser Client="home-server-bootstrap", Device="home-server", DeviceId="home-server-bootstrap", Version="1.0"'


def log(msg):
    print(f"==> {msg}", flush=True)


# --- .env -------------------------------------------------------------------

def read_env(path):
    env = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line)
        if m:
            value = m.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            env[m.group(1)] = value
    return env


def set_env(key, value):
    text = ENV_FILE.read_text()
    if re.search(rf"^{key}=", text, re.M):
        text = re.sub(rf"^{key}=.*$", lambda _: f"{key}={value}", text, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\n{key}={value}\n"
    ENV_FILE.write_text(text)


def prepare_env():
    if not ENV_FILE.exists():
        ENV_FILE.write_text((Path("/etc/home-theatre/env.example")).read_text())
    example = read_env(Path("/etc/home-theatre/env.example"))
    env = read_env(ENV_FILE)
    for key, value in example.items():
        if key not in env:
            set_env(key, value)
    env = read_env(ENV_FILE)

    for key in ("RADARR_API_KEY", "SONARR_API_KEY", "PROWLARR_API_KEY"):
        if not env.get(key):
            set_env(key, secrets.token_hex(16))
    if not env.get("NTFY_TOPIC"):
        # Topics are public to anyone who knows the name, so make it unguessable.
        set_env("NTFY_TOPIC", f"home-server-{secrets.token_urlsafe(12).replace('_', '').replace('-', '')}")
    env = read_env(ENV_FILE)
    missing = [k for k in ("ADMIN_USER", "ADMIN_PASSWORD", "REAL_DEBRID_API_KEY") if not env.get(k)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in {ENV_FILE}")
    return env


def merged(base, override):
    out = dict(base)
    for key, value in override.items():
        out[key] = merged(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def render_decypharr_config(env):
    # Template + .env win; keys Decypharr generated itself (session/strm secrets...) are kept.
    existing = json.loads(DECYPHARR_CONFIG.read_text()) if DECYPHARR_CONFIG.exists() else {}
    cfg = merged(existing, json.loads((Path("/etc/home-theatre/decypharr.json")).read_text()))
    data = env["DATA_DIR"]
    # Decypharr 2.7 keeps the login in auth.json (see setup_decypharr); these keys are ignored.
    cfg.pop("username", None)
    cfg.pop("password", None)
    for debrid in cfg["debrids"]:
        debrid["api_key"] = env["REAL_DEBRID_API_KEY"]
    cfg["mount"]["mount_path"] = f"{data}/decypharr"
    cfg["mount"]["dfs"].update(uid=int(env["PUID"]), gid=int(env["PGID"]))
    cfg["download_folder"] = f"{data}/symlinks"
    cfg["arrs"] = [
        {"name": "sonarr", "host": internal_url("sonarr"), "token": env["SONARR_API_KEY"]},
        {"name": "radarr", "host": internal_url("radarr"), "token": env["RADARR_API_KEY"]},
    ]
    text = json.dumps(cfg, indent=2) + "\n"
    changed = not DECYPHARR_CONFIG.exists() or DECYPHARR_CONFIG.read_text() != text
    DECYPHARR_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    DECYPHARR_CONFIG.write_text(text)
    DECYPHARR_CONFIG.chmod(0o600)
    return changed


# --- HTTP -------------------------------------------------------------------

class Api:
    def __init__(self, base, headers=None):
        self.base = base
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method, path, body=None, ok=(200, 201, 202, 204)):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=self.headers)
        try:
            with self.opener.open(req, timeout=60) as resp:
                raw = resp.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            if e.code in ok:
                return None
            detail = e.read().decode(errors="replace")[:800]
            raise SystemExit(f"{method} {self.base}{path} -> {e.code}: {detail}")

    get = lambda self, p: self.call("GET", p)
    post = lambda self, p, b=None: self.call("POST", p, b if b is not None else {})
    put = lambda self, p, b: self.call("PUT", p, b)
    delete = lambda self, p: self.call("DELETE", p)

    def wait(self, path, timeout=300):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                req = urllib.request.Request(self.base + path, headers=self.headers)
                with self.opener.open(req, timeout=5):
                    return
            except urllib.error.HTTPError as e:
                if e.code < 500:
                    return
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            time.sleep(3)
        raise SystemExit(f"timed out waiting for {self.base}{path}")


def by(items, key, value):
    return next((i for i in items if i.get(key) == value), None)


def set_fields(provider, values):
    for field in provider["fields"]:
        if field["name"] in values:
            field["value"] = values[field["name"]]
    return provider


def upsert_provider(api, path, name, build):
    """Create or update a Servarr provider (download client, indexer, application...)."""
    existing = by(api.get(path), "name", name)
    body = build(existing)
    body["name"] = name
    if existing:
        api.put(f"{path}/{existing['id']}?forceSave=true", {**body, "id": existing["id"]})
    else:
        api.post(f"{path}?forceSave=true", body)


# --- Decypharr ---------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def setup_decypharr(env):
    """Create the login from .env. Until a user exists, anyone can open /register and pick one."""
    log("decypharr")
    base = "http://localhost/decypharr"
    Api(base).wait("/")
    opener = urllib.request.build_opener(_NoRedirect)

    def status(path, form=None):
        data = urllib.parse.urlencode(form).encode() if form else None
        try:
            with opener.open(urllib.request.Request(base + path, data=data), timeout=10) as r:
                return r.status, r.headers.get("Location")
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location")

    if not (status("/")[1] or "").endswith("/register"):
        return  # already set up; change the password in Decypharr's settings page
    password = env["ADMIN_PASSWORD"]
    code, _ = status("/register", {"username": env["ADMIN_USER"], "password": password, "confirmPassword": password})
    if code >= 400 or (status("/")[1] or "").endswith("/register"):
        raise SystemExit(f"Decypharr registration failed ({code})")


# --- Servarr (Radarr/Sonarr/Prowlarr) ---------------------------------------

def servarr_login(api, v, env, app):
    """Forms login, skipped for local addresses when TRUSTED_HOSTNAMES is set.

    Skipping needs an allowedHosts list, which is strict: any other Host header gets a 400,
    so the container names the apps use to reach each other are always added."""
    trusted = [h.strip() for h in env.get("TRUSTED_HOSTNAMES", "").split(",") if h.strip()]
    access = {
        "authenticationRequired": "disabledForLocalAddresses" if trusted else "enabled",
        "allowedHosts": ",".join(INTERNAL_HOSTS + trusted) if trusted else "",
        "trustCgnatIpAddresses": False,  # moot: behind Caddy every client looks local
    }
    host = api.get(f"/api/{v}/config/host")
    changed = any(host.get(k) != val for k, val in access.items())
    host.update(
        access,
        authenticationMethod="forms",
        analyticsEnabled=False,
        logLevel="info",
        username=env["ADMIN_USER"],
        password=env["ADMIN_PASSWORD"],
        passwordConfirmation=env["ADMIN_PASSWORD"],
    )
    api.put(f"/api/{v}/config/host/{host['id']}", host)
    if changed:  # only read at startup
        subprocess.run(["systemctl", "restart", app], check=True, capture_output=True)
        time.sleep(3)
        api.wait(f"/api/{v}/system/status")


def setup_arr(app, env):
    log(app)
    key = env[f"{app.upper()}_API_KEY"]
    api = Api(f"http://localhost/{app}", {"X-Api-Key": key})
    api.wait("/api/v3/system/status")
    servarr_login(api, "v3", env, app)

    # Decypharr only creates its category folder on the first grab; the arr health check wants it now.

    root = f"{env['DATA_DIR']}/media/{'movies' if app == 'radarr' else 'tv'}"
    if not by(api.get("/api/v3/rootfolder"), "path", root):
        api.post("/api/v3/rootfolder", {"path": root})

    category_field = "movieCategory" if app == "radarr" else "tvCategory"

    def client(existing):
        base = existing or by(api.get("/api/v3/downloadclient/schema"), "implementation", "QBittorrent")
        base.update(enable=True, priority=1, removeCompletedDownloads=True, removeFailedDownloads=True)
        return set_fields(base, {
            # Decypharr reads the username as the arr's address and the password as its API key.
            "host": "127.0.0.1", "port": 8282, "useSsl": False, "urlBase": "/decypharr",
            "username": internal_url(app), "password": key, category_field: app,
        })

    upsert_provider(api, "/api/v3/downloadclient", "Decypharr", client)

    formats = {f["name"]: f for f in api.get("/api/v3/customformat")}
    for name, regex in REJECT_FORMATS.items():
        body = {"name": name, "includeCustomFormatWhenRenaming": False, "specifications": [{
            "name": name, "implementation": "ReleaseTitleSpecification", "negate": False, "required": True,
            "fields": [{"name": "value", "value": regex}]}]}
        if name in formats:
            api.put(f"/api/v3/customformat/{formats[name]['id']}", {**body, "id": formats[name]["id"]})
        else:
            api.post("/api/v3/customformat", body)

    profiles = api.get("/api/v3/qualityprofile")
    profile = by(profiles, "name", PROFILE_NAME) or api.get("/api/v3/qualityprofile/schema")
    allowed = PROFILE_ALLOWED[app]
    allowed_qualities = set()
    cutoff = None
    for item in profile["items"]:
        name = item.get("name") or item["quality"]["name"]
        item["allowed"] = name in allowed
        for sub in item.get("items", []):
            sub["allowed"] = item["allowed"]
        if item["allowed"]:
            cutoff = item.get("id") or item["quality"]["id"]  # items are ordered low → high
            allowed_qualities |= {i["quality"]["name"] for i in item.get("items") or [item]}
    for fmt in profile.get("formatItems", []):
        fmt["score"] = -10000 if fmt["name"] in REJECT_FORMATS else fmt.get("score", 0)
    profile.update(name=PROFILE_NAME, upgradeAllowed=True, cutoff=cutoff, minFormatScore=0)
    if profile.get("id"):
        api.put(f"/api/v3/qualityprofile/{profile['id']}", profile)
    else:
        api.post("/api/v3/qualityprofile", profile)

    # Size limits are per minute of runtime, so they double as a bitrate cap: anything
    # above the server's internet speed can't be streamed from Real-Debrid smoothly.
    cap = float(env["MAX_BITRATE_MBPS"]) * 60 / 8  # Mbit/s -> MB per minute
    definitions = api.get("/api/v3/qualitydefinition")
    for definition in definitions:
        if definition["quality"]["name"] in allowed_qualities:
            definition["maxSize"] = cap
            definition["preferredSize"] = min(definition.get("preferredSize") or cap, cap)
            definition["minSize"] = min(definition.get("minSize") or 0, cap / 2)
    api.put("/api/v3/qualitydefinition/update", definitions)


def setup_prowlarr(env):
    log("prowlarr")
    api = Api("http://localhost/prowlarr", {"X-Api-Key": env["PROWLARR_API_KEY"]})
    api.wait("/api/v1/system/status")
    servarr_login(api, "v1", env, "prowlarr")

    tag = by(api.get("/api/v1/tag"), "label", "flaresolverr") or api.post("/api/v1/tag", {"label": "flaresolverr"})

    def proxy(existing):
        base = existing or by(api.get("/api/v1/indexerProxy/schema"), "implementation", "FlareSolverr")
        base["tags"] = [tag["id"]]
        return set_fields(base, {"host": "http://127.0.0.1:8191/", "requestTimeout": 60})

    upsert_provider(api, "/api/v1/indexerProxy", "FlareSolverr", proxy)

    schemas = None
    existing = {i.get("definitionName"): i for i in api.get("/api/v1/indexer")}
    for definition in RETIRED_INDEXERS & existing.keys():
        api.delete(f"/api/v1/indexer/{existing.pop(definition)['id']}")
    for definition in INDEXERS:
        if definition in existing:
            indexer = existing[definition]
            wanted = [tag["id"]] if definition in FLARESOLVERR_INDEXERS else []
            if sorted(indexer["tags"]) != wanted:
                api.put(f"/api/v1/indexer/{indexer['id']}?forceSave=true", {**indexer, "tags": wanted})
            continue
        schemas = schemas or api.get("/api/v1/indexer/schema")
        schema = by(schemas, "definitionName", definition)
        if not schema:
            print(f"   (no Prowlarr definition named {definition}, skipping)")
            continue
        schema.update(enable=True, appProfileId=1, priority=25,
                      tags=[tag["id"]] if definition in FLARESOLVERR_INDEXERS else [])
        api.post("/api/v1/indexer?forceSave=true", schema)

    # Synced to every Radarr/Sonarr indexer. Indexer seeder counts can be stale, so this
    # only weeds out the obviously dead torrents.
    for profile in api.get("/api/v1/appprofile"):
        if profile.get("minimumSeeders") != int(env["MIN_SEEDERS"]):
            api.put(f"/api/v1/appprofile/{profile['id']}", {**profile, "minimumSeeders": int(env["MIN_SEEDERS"])})

    for app in ("Radarr", "Sonarr"):
        def application(existing, app=app):
            base = existing or by(api.get("/api/v1/applications/schema"), "implementation", app)
            base["syncLevel"] = "fullSync"
            return set_fields(base, {
                "prowlarrUrl": internal_url("prowlarr"),
                "baseUrl": internal_url(app.lower()),
                "apiKey": env[f"{app.upper()}_API_KEY"],
            })

        upsert_provider(api, "/api/v1/applications", app, application)
    api.post("/api/v1/command", {"name": "ApplicationIndexerSync"})


# --- Jellyfin ---------------------------------------------------------------

def jellyfin_api():
    """Wait for Jellyfin on its own port and return an Api at whichever base URL it answers."""
    deadline = time.time() + 300
    while time.time() < deadline:
        for base in (JELLYFIN_BASE, ""):
            try:
                with urllib.request.urlopen(f"http://localhost:8096{base}/System/Info/Public", timeout=5) as r:
                    json.loads(r.read())  # a fresh server answers unknown paths with HTML
                    return Api(f"http://localhost:8096{base}", {"Authorization": JELLYFIN_AUTH})
            except (urllib.error.URLError, ConnectionError, TimeoutError, ValueError):
                pass
        time.sleep(3)
    raise SystemExit("timed out waiting for Jellyfin")


def jellyfin_sign_in(api, env):
    auth = api.post("/Users/AuthenticateByName", {"Username": env["ADMIN_USER"], "Pw": env["ADMIN_PASSWORD"]})
    api.headers["Authorization"] = f'{JELLYFIN_AUTH}, Token="{auth["AccessToken"]}"'
    return api


def restart_jellyfin(env):
    subprocess.run(["systemctl", "restart", "jellyfin"], check=True, capture_output=True)
    return jellyfin_sign_in(jellyfin_api(), env)


def setup_jellyfin(env):
    log("jellyfin")
    # Direct port, not Caddy: a fresh Jellyfin only answers at / until its base URL is set.
    api = jellyfin_api()
    info = api.get("/System/Info/Public")

    if not info.get("StartupWizardCompleted"):
        api.post("/Startup/Configuration", {
            "UICulture": "en-US", "MetadataCountryCode": env["METADATA_COUNTRY"],
            "PreferredMetadataLanguage": "en"})
        api.get("/Startup/User")
        api.post("/Startup/User", {"Name": env["ADMIN_USER"], "Password": env["ADMIN_PASSWORD"]})
        api.post("/Startup/RemoteAccess", {"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False})
        api.post("/Startup/Complete")

    jellyfin_sign_in(api, env)
    network = api.get("/System/Configuration/network")
    if network.get("BaseUrl") != JELLYFIN_BASE:
        network["BaseUrl"] = JELLYFIN_BASE
        api.post("/System/Configuration/network", network)
        api = restart_jellyfin(env)

    # Server name: shown by Jellyfin's apps and in Seerr (the default is the container ID).
    # Quick Connect: Seerr's built-in player signs each user in with it, approved by Seerr.
    system = api.get("/System/Configuration")
    wanted = {"ServerName": socket.gethostname(), "QuickConnectAvailable": True}
    if any(system.get(k) != v for k, v in wanted.items()):
        api.post("/System/Configuration", {**system, **wanted})

    # Anything that reads whole files (chapter thumbnails, trickplay) would stream
    # every title from Real-Debrid, so keep it off.
    library_options = {
        "EnableRealtimeMonitor": True,
        "EnableChapterImageExtraction": False,
        "ExtractChapterImagesDuringLibraryScan": False,
        "EnableTrickplayImageExtraction": False,
        "ExtractTrickplayImagesDuringLibraryScan": False,
        "SaveLocalMetadata": False,
    }
    folders = {f["Name"]: f for f in api.get("/Library/VirtualFolders")}
    for name, kind, sub in (("Movies", "movies", "movies"), ("Shows", "tvshows", "tv")):
        path = f"{env['DATA_DIR']}/media/{sub}"
        if name in folders:
            options = {**folders[name]["LibraryOptions"], **library_options}
            api.post("/Library/VirtualFolders/LibraryOptions", {"Id": folders[name]["ItemId"], "LibraryOptions": options})
        else:
            query = urllib.parse.urlencode({"name": name, "collectionType": kind, "refreshLibrary": "true"})
            api.post(f"/Library/VirtualFolders?{query}",
                     {"LibraryOptions": {**library_options, "PathInfos": [{"Path": path}]}})

# --- Seerr ------------------------------------------------------------------

def setup_seerr(env):
    log("seerr")
    api = Api("http://localhost")
    api.wait("/api/v1/status")
    if api.get("/api/v1/settings/public").get("mediaServerType") == 2:  # 2 = Jellyfin
        # Already set up: use the API key, since signing in needs the Jellyfin address to be right.
        settings = json.loads((ROOT / "services/seerr/config/settings.json").read_text())
        api.headers["X-Api-Key"] = settings["main"]["apiKey"]
    else:
        # Signing in with the Jellyfin admin initialises Seerr and gives us a session.
        api.post("/api/v1/auth/jellyfin", {
            "username": env["ADMIN_USER"], "password": env["ADMIN_PASSWORD"],
            "hostname": "127.0.0.1", "port": 8096, "useSsl": False, "urlBase": JELLYFIN_BASE,
            "serverType": 2, "email": f"{env['ADMIN_USER']}@home-server.local"})

    jellyfin = api.get("/api/v1/settings/jellyfin")
    # Links are relative ("/jellyfin/..."): Seerr sits at / on the same Caddy host, so they
    # work under whatever name you opened it with (LAN, tailnet short name, .ts.net...).
    # The fork's player also streams from Jellyfin at this address.
    wanted = {"urlBase": JELLYFIN_BASE, "externalHostname": JELLYFIN_BASE,
              "jellyfinForgotPasswordUrl": f"{JELLYFIN_BASE}/web/index.html#!/forgotpassword.html"}
    if any(jellyfin.get(k) != v for k, v in wanted.items()):
        editable = ("ip", "port", "useSsl", "urlBase", "externalHostname", "jellyfinForgotPasswordUrl", "apiKey")
        api.post("/api/v1/settings/jellyfin", {**{k: jellyfin[k] for k in editable if k in jellyfin}, **wanted})

    for library in api.post("/api/v1/settings/jellyfin/library/sync"):
        if not library.get("enabled"):
            api.put(f"/api/v1/settings/jellyfin/library/{library['id']}", {"enabled": True})

    for app in ("radarr", "sonarr"):
        conn = {"hostname": "127.0.0.1", "port": PORTS[app], "apiKey": env[f"{app.upper()}_API_KEY"],
                "useSsl": False, "baseUrl": f"/{app}"}
        test = api.post(f"/api/v1/settings/{app}/test", conn)
        profile = by(test["profiles"], "name", PROFILE_NAME)
        root = test["rootFolders"][0]["path"]
        body = {**conn, "name": app.capitalize(), "activeProfileId": profile["id"],
                "activeProfileName": profile["name"], "activeDirectory": root,
                "is4k": False, "isDefault": True, "syncEnabled": True, "preventSearch": False,
                # "Open in Radarr/Sonarr" links
                "externalUrl": f"/{app}", "tags": []}
        if app == "radarr":
            body["minimumAvailability"] = "released"
        else:
            body.update(activeAnimeProfileId=profile["id"], activeAnimeProfileName=profile["name"],
                        activeAnimeDirectory=root, seriesType="standard", animeSeriesType="anime",
                        enableSeasonFolders=True)
        existing = api.get(f"/api/v1/settings/{app}")
        if existing:
            api.put(f"/api/v1/settings/{app}/{existing[0]['id']}", body)
        else:
            api.post(f"/api/v1/settings/{app}", body)

    api.post("/api/v1/settings/initialize")

    # Discover: no "Recent Requests" row (requests happen in the background when you press Play).
    sliders = api.get("/api/v1/settings/discover")
    recent = by(sliders, "type", SEERR_RECENT_REQUESTS)
    if recent and recent.get("enabled"):
        recent["enabled"] = False
        api.post("/api/v1/settings/discover", sliders)  # posted in order, so order is kept


# --- Notifications (ntfy) ----------------------------------------------------

def ntfy_enabled(env):
    return bool(env.get("NTFY_URL")) and env.get("NTFY_TOPIC", "") not in ("", "off")


def setup_notifications(env):
    log("notifications (ntfy)")
    on = ntfy_enabled(env)
    url, topic, token = env.get("NTFY_URL", "").rstrip("/"), env.get("NTFY_TOPIC", ""), env.get("NTFY_TOKEN", "")

    # Radarr/Sonarr: a release needs a manual import ("Unable to parse file" and the like),
    # or a health check fails (errors only, not warnings).
    events = {"onManualInteractionRequired", "onHealthIssue"}
    for app in ("radarr", "sonarr"):
        api = Api(f"http://localhost/{app}", {"X-Api-Key": env[f"{app.upper()}_API_KEY"]})
        existing = by(api.get("/api/v3/notification"), "name", "ntfy")
        if not on:
            if existing:
                api.delete(f"/api/v3/notification/{existing['id']}")
            continue

        def build(existing, api=api):
            body = existing or by(api.get("/api/v3/notification/schema"), "implementation", "Ntfy")
            for flag in [k for k in body if k.startswith("on")]:
                body[flag] = flag in events
            body["includeHealthWarnings"] = False
            return set_fields(body, {"serverUrl": url, "accessToken": token, "topics": [topic],
                                     "priority": 4, "tags": ["warning"]})

        upsert_provider(api, "/api/v3/notification", "ntfy", build)

    # Seerr: a request that Radarr/Sonarr couldn't take.
    settings = json.loads((ROOT / "services/seerr/config/settings.json").read_text())
    seerr = Api("http://localhost", {"X-Api-Key": settings["main"]["apiKey"]})
    agent = seerr.get("/api/v1/settings/notifications/ntfy")
    agent.update(enabled=on, types=SEERR_NOTIFY_TYPES if on else 0)
    agent["options"].update(url=url, topic=topic if on else "", priority=4, authMethodUsernamePassword=False,
                            authMethodToken=bool(token), token=token)
    seerr.post("/api/v1/settings/notifications/ntfy", agent)

    if on:
        print(f"   subscribe in the ntfy app: server {url}, topic {topic}")


def prepare():
    env = prepare_env()
    runtime = Path("/run/home-theatre")
    for app in PORTS:
        key = env[f"{app.upper()}_API_KEY"]
        (runtime / app).write_text(f"{app.upper()}__AUTH__APIKEY={key}\n")
    (runtime / "queue-cleaner").write_text("\n".join(
        line for line in ENV_FILE.read_text().splitlines()
        if line.partition("=")[0] in {"SONARR_API_KEY", "RADARR_API_KEY", "NTFY_URL",
                                     "NTFY_TOPIC", "NTFY_TOKEN", "STALL_MINUTES", "MISSING_SEARCH_HOURS"}
    ))
    render_decypharr_config(env)


def configure():
    env = read_env(ENV_FILE)
    setup_decypharr(env)
    setup_arr("radarr", env)
    setup_arr("sonarr", env)
    setup_prowlarr(env)
    setup_jellyfin(env)
    setup_seerr(env)
    setup_notifications(env)
    log("done")


if __name__ == "__main__":
    {"prepare": prepare, "configure": configure}[sys.argv[1]]()
