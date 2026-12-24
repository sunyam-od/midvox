"""On-demand Railway browser. Only the authenticated dashboard proxy can reach it."""

import asyncio
import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from aiohttp import ClientSession, ClientTimeout, web
except ImportError as exc:  # pragma: no cover - deployment diagnostics
    raise SystemExit(f"[login] fatal: aiohttp is not installed: {exc}") from exc

COOKIE_FILE = Path(os.getenv("COOKIE_PATH", "/tmp/midvox-youtube-cookies.json"))
LOGIN_HOST = os.getenv("YT_LOGIN_HOST", "127.0.0.1")
LOGIN_PORT = int(os.getenv("YT_LOGIN_PORT", "8082"))
BROWSER_LOG_DIR = Path(os.getenv("LOGIN_BROWSER_LOG_DIR", "/tmp/midvox-login"))
BROWSER_STATUS_FILE = BROWSER_LOG_DIR / "last-start.json"


def _env_flag(name):
    return (os.getenv(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def login_chrome_candidates():
    """Return distinct browser binaries to try, real Chrome first.

    Instagram also accepts Debian's Chromium. On a rebuilt image a new Google
    Chrome release can hang before opening DevTools, so keep the system
    Chromium as a fallback binary instead of failing every login. Symlinks
    (google-chrome -> google-chrome-stable) are deduplicated so the fallback
    really reaches a different browser.
    """
    override = (os.getenv("LOGIN_CHROME_BIN", "") or "").strip()
    if override:
        return [override]
    paths = []
    seen = set()
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if not path:
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        paths.append(path)
    return paths or ["chromium"]


def login_chrome_binary():
    """Prefer real Google Chrome; Google blocks bare Chromium at sign-in."""
    return login_chrome_candidates()[0]


CHROME_BIN = login_chrome_binary()

# Run helper processes in their own session so stopping them also stops any
# renderer children. Windows development ignores the POSIX-only flag.
CHILD_SESSION_KWARGS = {} if os.name == "nt" else {"start_new_session": True}


# A 512 MB container cannot run Chromium next to the bot and dashboard in
# headful mode, so low-memory hosts default to headless. Login-only mode stops
# the bot and sets LOGIN_HEADLESS=0 so the browser can be headful under Xvfb,
# which Google requires for sign-in. The owner sees it through the dashboard
# screenshots either way.
LOW_MEMORY = _env_flag("MIDVOX_LOW_MEMORY") or _env_flag("LOW_MEMORY")
_LOGIN_HEADLESS_ENV = (os.getenv("LOGIN_HEADLESS", "") or "").strip().lower()
if _LOGIN_HEADLESS_ENV in ("0", "false", "no", "off"):
    HEADLESS_LOGIN = False
elif _LOGIN_HEADLESS_ENV in ("1", "true", "yes", "on"):
    HEADLESS_LOGIN = True
else:
    HEADLESS_LOGIN = LOW_MEMORY
DEFAULT_START_TIMEOUT = "150" if LOW_MEMORY else "75"
try:
    BROWSER_START_TIMEOUT = max(
        10.0,
        float(os.getenv("LOGIN_BROWSER_START_TIMEOUT", DEFAULT_START_TIMEOUT)),
    )
except ValueError:
    BROWSER_START_TIMEOUT = float(DEFAULT_START_TIMEOUT)
# The dashboard proxy waits 180 seconds. Split that window across a primary
# launch and clean-profile/binary fallbacks so a slow first attempt cannot
# leave no time to recover, and a wedged Chrome cannot exceed the proxy.
try:
    BROWSER_START_BUDGET = max(
        30.0, float(os.getenv("LOGIN_BROWSER_START_BUDGET", "165")),
    )
except ValueError:
    BROWSER_START_BUDGET = 165.0

DEFAULT_COMMAND_TIMEOUT = "30" if LOW_MEMORY else "15"
try:
    COMMAND_TIMEOUT = max(
        5.0,
        float(os.getenv("LOGIN_COMMAND_TIMEOUT", DEFAULT_COMMAND_TIMEOUT)),
    )
except ValueError:
    COMMAND_TIMEOUT = float(DEFAULT_COMMAND_TIMEOUT)


def _int_env(name, default, low, high):
    try:
        value = int(os.getenv(name, ""))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


# Every screenshot is a full software repaint of the page on a 0.1 vCPU free
# instance, so keep the viewport and JPEG small. The dashboard scales clicks
# from screen pixels back to this viewport, so a smaller frame stays accurate.
VIEWPORT_WIDTH = _int_env("LOGIN_VIEWPORT_WIDTH", 960, 640, 1600)
VIEWPORT_HEIGHT = _int_env("LOGIN_VIEWPORT_HEIGHT", 720, 480, 1200)
SCREENSHOT_QUALITY = _int_env("LOGIN_SCREENSHOT_QUALITY", 60, 30, 90)


def free_local_port():
    """Reserve an ephemeral loopback port for Chrome's DevTools endpoint."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


_CHROME_UAS = {}


def chrome_user_agent(binary=None):
    """Match the installed Chrome version; headless UA can trip Google.

    start.sh exports DISCORD_USER_AGENT from the same binary, so the browser
    that creates a Discord token and the worker that uses it share one
    fingerprint.
    """
    binary = binary or CHROME_BIN
    if binary in _CHROME_UAS:
        return _CHROME_UAS[binary]
    configured = (
        os.getenv("MIDVOX_BROWSER_USER_AGENT")
        or os.getenv("DISCORD_USER_AGENT")
        or ""
    ).strip()
    if configured:
        _CHROME_UAS[binary] = configured
        return configured
    version = ""
    try:
        result = subprocess.run(
            [binary, "--version"], capture_output=True, text=True,
            timeout=10,
        )
        parts = (result.stdout or "").strip().split()
        if parts and parts[-1].count(".") >= 2:
            version = parts[-1]
    except Exception:
        version = ""
    _CHROME_UAS[binary] = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version or '141.0.0.0'} "
        "Safari/537.36"
    )
    return _CHROME_UAS[binary]


def warp_proxy_url():
    """Return the supervised WARP proxy only when explicitly opted in.

    Passing --proxy-server to Chrome made every login launch hang before its
    DevTools endpoint answered, so direct egress is the default. Set
    LOGIN_USE_WARP=1 to route the login browser through WARP again. LOGIN_DIRECT
    always forces direct.
    """
    if _env_flag("LOGIN_DIRECT") or not _env_flag("LOGIN_USE_WARP"):
        return ""
    path = Path("/tmp/midvox-warp-proxy.txt")
    proxy = ""
    try:
        if time.time() - path.stat().st_mtime <= 90:
            proxy = path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if not proxy and not path.exists():
        proxy = (os.getenv("COBALT_PROXY_URL") or "").strip()
    return proxy if proxy.startswith("http") else ""


def record_browser_status(kind, **fields):
    """Write credential-free login startup diagnostics for /api/health."""
    try:
        data = json.loads(BROWSER_STATUS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    current = data.get(kind)
    entry = dict(current) if isinstance(current, dict) else {}
    entry.update(fields)
    entry["updated_at"] = round(time.time(), 3)
    data[kind] = entry
    try:
        BROWSER_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        pending = BROWSER_STATUS_FILE.with_suffix(".pending")
        pending.write_text(json.dumps(data), encoding="utf-8")
        pending.replace(BROWSER_STATUS_FILE)
    except OSError:
        pass


_VOLATILE_COOKIES = {
    "__Secure-1PSIDTS", "__Secure-3PSIDTS",
    "__Secure-1PSIDCC", "__Secure-3PSIDCC",
}


def _cookie_header_value(header, name):
    for part in (header or "").split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and key.strip() == name:
            return value.strip()
    return ""


def stable_cookie_pairs(header):
    """Cookie pairs without short-lived values that rotate on every page load."""
    pairs = []
    for part in (header or "").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name and name not in _VOLATILE_COOKIES:
            pairs.append((name, value))
    return tuple(sorted(pairs))


def instagram_session_token(header):
    return _cookie_header_value(header, "sessionid")


def session_changed(kind, header, previous):
    """Return True only when the browser holds a different sign-in.

    Instagram rotates ordinary cookies such as csrftoken or mid while the
    login page loads. Comparing every cookie made that look like a completed
    sign-in: the watcher saved the old session and navigated away from the
    form before the owner could sign in. Only a changed sessionid counts.
    """
    if kind == "instagram":
        return instagram_session_token(header) != instagram_session_token(previous)
    return stable_cookie_pairs(header) != stable_cookie_pairs(previous)


def saved_page_html(label):
    """A tiny local page shown after the session is captured."""
    html = (
        "<!doctype html><meta charset=utf-8>"
        "<body style='margin:0;display:flex;align-items:center;justify-content:center;"
        "height:100vh;font-family:system-ui,sans-serif;background:#0f1115;color:#e8f0d0'>"
        "<div style='text-align:center'>"
        f"<h1 style='font-size:22px;margin:0 0 8px'>{label} session saved</h1>"
        "<p style='margin:0;color:#9aa39a'>Close this browser; the new session is ready.</p>"
        "</div></body>"
    )
    return "data:text/html;charset=utf-8," + urllib.parse.quote(html)


class BrowserUnavailable(ValueError):
    """The browser must be reopened, rather than retrying a stale screenshot."""


class BrowserBusy(ValueError):
    """The browser is alive but a command did not finish in time."""


class BrowserCommandError(ValueError):
    """Chromium rejected one command; the browser can keep running."""


def _login_browser_processes():
    """Find Chromium/Xvfb processes left behind by an earlier sidecar."""
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return
    displays = {f":{number}" for number in range(87, 97)}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        fields = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not fields:
            continue
        executable = Path(fields[0]).name
        if executable == "Xvfb" and displays.intersection(fields):
            yield pid
        elif executable in ("chrome", "google-chrome", "google-chrome-stable",
                            "chromium", "chromium-browser") \
                and "/tmp/midvox-" in " ".join(fields):
            yield pid


def terminate_process_tree(process):
    """Stop a browser and the renderer processes it spawned."""
    if not process:
        return
    if os.name != "nt":
        # Every browser/display is started as a session leader, so its process
        # group id equals its pid and still exists while children do.
        try:
            os.killpg(process.pid, signal.SIGTERM)
            return
        except (OSError, ProcessLookupError):
            return
    if process.returncode is None:
        try:
            process.terminate()
        except OSError:
            pass


def reap_orphan_browsers():
    """Kill leftover login browsers so they cannot hold memory or displays."""
    pids = list(_login_browser_processes())
    if not pids:
        return
    print(f"[login] stopping {len(pids)} leftover browser process(es)", flush=True)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not any(Path(f"/proc/{pid}").exists() for pid in pids):
            return
        time.sleep(0.1)
    for pid in pids:
        if Path(f"/proc/{pid}").exists():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def youtube_cookie_header(cookies):
    # Only cookies actually scoped to youtube.com count. Google writes its own
    # auth cookies on .google.com before the redirect back to YouTube, and an
    # earlier build merged those in as a fallback. That produced a "saved"
    # session that was never signed in to YouTube, so downloads failed while the
    # dashboard reported success. Requiring a youtube.com cookie keeps capture
    # and paste honest.
    selected = {c["name"]: c["value"] for c in cookies
                if c.get("domain", "").lstrip(".").lower() in ("youtube.com", "www.youtube.com")}
    if not any(name in selected for name in ("SID", "__Secure-1PSID", "__Secure-3PSID")):
        raise ValueError("Finish signing in to YouTube before saving the session.")
    return "; ".join(f"{name}={value}" for name, value in selected.items())


def youtube_browser_cookies(contents):
    headers = contents.get("youtube", [])
    if not isinstance(headers, list) or not headers or not isinstance(headers[0], str):
        return []
    cookies = []
    for part in headers[0].split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name:
            cookies.append({"name": name, "value": value, "domain": ".youtube.com",
                            "path": "/", "secure": True})
    return cookies


def _instagram_domain(cookie):
    domain = str(cookie.get("domain", "")).lstrip(".").lower()
    return domain == "instagram.com" or domain.endswith(".instagram.com")


def instagram_cookie_header(cookies):
    selected = {c["name"]: c["value"] for c in cookies if _instagram_domain(c)}
    if not selected.get("sessionid"):
        raise ValueError("Finish signing in to Instagram before saving the session.")
    return "; ".join(f"{name}={value}" for name, value in selected.items())


def instagram_browser_cookies(contents):
    headers = contents.get("instagram", [])
    if not isinstance(headers, list) or not headers or not isinstance(headers[0], str):
        return []
    cookies = []
    for part in headers[0].split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name:
            cookies.append({"name": name, "value": value, "domain": ".instagram.com",
                            "path": "/", "secure": True})
    return cookies


_GOOGLE_AUTH_COOKIES = {
    "SID", "HSID", "SSID", "APISID", "SAPISID", "LOGIN_INFO",
    "__Secure-1PSID", "__Secure-1PAPISID", "__Secure-1PSIDTS",
    "__Secure-3PSID", "__Secure-3PAPISID", "__Secure-3PSIDTS",
}


def _cookie_domain_matches(domain, kind, name=""):
    domain = str(domain or "").lstrip(".").lower()
    if not domain:
        return True
    if kind == "instagram":
        return domain == "instagram.com" or domain.endswith(".instagram.com")
    # YouTube-only. A .google.com export is not signed in to YouTube and the
    # headers it produces fail every download, so reject it here instead of
    # saving a session that looks valid.
    return domain == "youtube.com" or domain.endswith(".youtube.com")


def normalize_cookie_header(raw, kind):
    """Convert a pasted Cookie header, JSON export, or cookies.txt to a header."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Paste a Cookie header or cookies.txt file first.")
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    if "\n" not in text and ";" not in text and "=" not in text.rstrip("="):
        try:
            decoded = base64.b64decode(text, validate=True).decode("utf-8").strip()
        except (ValueError, UnicodeDecodeError):
            decoded = ""
        if decoded and ("\t" in decoded or decoded.startswith(("[", "{"))):
            text = decoded

    if text.startswith(("[", "{")):
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise ValueError("That JSON cookie export could not be parsed.") from exc
        if isinstance(payload, dict):
            payload = payload.get("cookies", [])
        if not isinstance(payload, list):
            raise ValueError("That JSON export does not contain a cookie list.")
        pairs = []
        for cookie in payload:
            if not isinstance(cookie, dict):
                continue
            name = str(cookie.get("name") or "").strip()
            value = cookie.get("value")
            if not name or value is None:
                continue
            if not _cookie_domain_matches(cookie.get("domain"), kind, name):
                continue
            pairs.append(f"{name}={value}")
        if not pairs:
            raise ValueError(f"No {kind} cookies were found in that JSON export.")
        text = "; ".join(pairs)
    elif "\t" in text:
        pairs = []
        for line in text.splitlines():
            line = line.rstrip("\r")
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            name, value = parts[5].strip(), parts[6].strip()
            if not name or not value:
                continue
            if not _cookie_domain_matches(parts[0], kind, name):
                continue
            pairs.append(f"{name}={value}")
        if not pairs:
            raise ValueError(f"No {kind} cookies were found in that cookie file.")
        text = "; ".join(pairs)
    elif "=" not in text:
        raise ValueError("Paste a Cookie header (name=value; ...) or a cookies.txt file.")

    text = " ".join(text.split())
    names = {
        part.split("=", 1)[0].strip()
        for part in text.split(";")
        if "=" in part
    }
    if kind == "instagram":
        if not instagram_session_token(text):
            raise ValueError("That does not look like an Instagram session (sessionid is missing).")
    elif not names & _GOOGLE_AUTH_COOKIES:
        raise ValueError("That does not look like a signed-in YouTube session (SID is missing).")
    return text


_DESKTOP_UA = os.getenv("MIDVOX_BROWSER_USER_AGENT") or os.getenv(
    "DISCORD_USER_AGENT"
) or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
_INSTAGRAM_UA = (
    "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; samsung; "
    "SM-G991B; o1s; exynos2100; en_US; 458229237)"
)


def _fetch(url, headers, timeout=20):
    """Return (status, final_url, body); status 0 means the host was unreachable."""
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.geturl(), response.read(200_000)
    except urllib.error.HTTPError as error:
        return error.code, url, error.read(200_000)
    except Exception as error:  # network/timeout: report as unreachable, not invalid
        return 0, url, str(error).encode("utf-8", "replace")


def validate_youtube_header(header):
    """Check that the cookies really sign in to YouTube; return (ok, detail)."""
    status, final_url, body = _fetch(
        "https://www.youtube.com/account",
        {"Cookie": header, "User-Agent": _DESKTOP_UA,
         "Accept-Language": "en-US,en;q=0.9"},
    )
    if status == 0:
        return False, "YouTube could not be reached to verify the cookies. Try again."
    if "accounts.google.com" in final_url:
        return False, (
            "These cookies are not signed in to YouTube. Copy the Cookie header "
            "from a youtube.com request (not google.com) after signing in."
        )
    if status >= 400:
        return False, f"YouTube rejected these cookies (HTTP {status})."
    compact = body.replace(b" ", b"").replace(b"\n", b"")
    if not (
        b'"LOGGED_IN":true' in compact
        or b'"SIGNED_IN":true' in compact
        or b"Sign out" in body
    ):
        return False, (
            "These cookies load YouTube but are not signed in. Copy the Cookie "
            "header from a youtube.com request after signing in."
        )
    return True, ""


_INSTAGRAM_WEB_APP_ID = "936619743392459"


def _instagram_api_outcome(status, body):
    """Classify an Instagram API response: True in, False out, None unknown."""
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except (AttributeError, UnicodeDecodeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        user = payload.get("user")
        if isinstance(user, dict) and user:
            return True
        if payload.get("require_login") is True:
            return False
        if "user" in payload and not user:
            return False
    if status == 401:
        return False
    if status == 200:
        # A JSON body without a user object is signed out only when it looks
        # like an empty/ok account response. A 200 rate-limit or challenge body
        # (and any HTML page) says nothing about the cookies.
        if not isinstance(payload, dict) or not payload:
            return None
        if payload.get("status") == "ok":
            return False
        return None
    return None


def _instagram_validation_requests(header):
    desktop = {
        "Cookie": header,
        "User-Agent": _DESKTOP_UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "X-IG-App-ID": _INSTAGRAM_WEB_APP_ID,
        "X-ASBD-ID": "129477",
        "X-Requested-With": "XMLHttpRequest",
        "X-IG-WWW-Claim": "0",
    }
    csrf = _cookie_header_value(header, "csrftoken")
    if csrf:
        desktop["X-CSRFToken"] = csrf
    mobile = {
        "Cookie": header,
        "User-Agent": _INSTAGRAM_UA,
        "X-IG-App-ID": "1217981644879628",
    }
    return (
        ("https://www.instagram.com/api/v1/accounts/current_user/", desktop),
        ("https://i.instagram.com/api/v1/accounts/current_user/", mobile),
    )


def validate_instagram_header(header):
    """Check that the cookies sign in to Instagram.

    The web account endpoint is tried first with the same app headers the
    downloader uses. The older mobile endpoint often answers generic 403
    challenges from a hosted IP even for a valid web session, so an ambiguous
    response returns ``(None, detail)`` instead of falsely rejecting a fresh
    browser sign-in. ``(False, detail)`` is reserved for a definite sign-out.
    """
    statuses = []
    rejection = ""
    for url, headers in _instagram_validation_requests(header):
        status, _, body = _fetch(url, headers, timeout=12)
        statuses.append(status)
        outcome = _instagram_api_outcome(status, body)
        if outcome is True:
            return True, ""
        if outcome is False and not rejection:
            if status == 401:
                rejection = (
                    "Instagram rejected this sessionid (expired or copied from a "
                    "signed-out browser). Sign in at instagram.com and copy "
                    "sessionid again."
                )
            else:
                rejection = (
                    "These cookies are not signed in to Instagram. Copy the "
                    "Cookie header from an instagram.com request after signing in."
                )
    if rejection:
        return False, rejection
    if statuses and all(status == 0 for status in statuses):
        return None, "Instagram could not be reached to verify the session."
    last = next((status for status in reversed(statuses) if status), 0)
    return None, f"Instagram could not verify the session right now (HTTP {last})."


def validate_saved_header(kind, header):
    return (
        validate_instagram_header if kind == "instagram" else validate_youtube_header
    )(header)


def normalize_discord_token(value):
    """Accept a raw Discord user token from the dashboard paste form."""
    token = " ".join(str(value or "").split()).strip().strip("\"'")
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise ValueError("Paste your Discord user token first.")
    # Real tokens are three base64url parts separated by dots; MFA tokens add
    # one more leading part. Reject obvious cookie headers early.
    if ";" in token or token.count(".") < 2 or len(token) < 30:
        raise ValueError("That does not look like a Discord user token.")
    return token


class LoginBrowser:
    def __init__(self, kind="youtube"):
        self.kind = kind
        if kind == "instagram":
            self.display_base = 87
            self.url = "https://www.instagram.com/accounts/login/"
        elif kind == "discord":
            self.display_base = 88
            self.url = "https://discord.com/login"
        else:
            self.display_base = 89
            self.url = "https://www.youtube.com/account"
        self.display_name = None
        # Port zero lets Chromium choose a free port and record it in
        # DevToolsActivePort. Fixed ports collide with orphaned browsers after
        # a redeploy and make every later login attempt fail.
        self.debug_port = None
        self.process = self.display = self.session = None
        self.binary = CHROME_BIN
        # A fixed profile keeps the Google session if Chrome dies mid-login, so
        # reopening the browser resumes the same login instead of starting over.
        self.profile_dir = Path(tempfile.gettempdir()) / f"midvox-{kind}-login-profile"
        # Discord's app is heavy and does not reject headless the way Google
        # does, so always start it headless on the small Render instance.
        self.headless = True if kind == "discord" else HEADLESS_LOGIN
        self.log_handles = []
        self.socket = None
        self.sequence = 0
        self.page_url = None
        self.account_token = None
        self.discord_requests = set()
        self.discord_headers = {}
        # Auth responses contain the token directly, before the heavy client
        # boots. Keep their request IDs and read the bodies from the watcher.
        self.discord_auth_pending = set()
        self.discord_auth_ready = set()
        self.last_used = time.monotonic()
        self.lock = asyncio.Lock()
        self.last_cookie_check = 0.0
        self.auto_saved = False
        self.auto_saved_backed_up = False
        self.auto_saved_at = 0.0
        self.discord_captured = False
        self.watcher = None

    async def command(self, method, params=None):
        if not self.socket or self.socket.closed:
            raise BrowserUnavailable("Browser disconnected. Reopen it; your saved session is safe.")
        self.sequence += 1
        ident = self.sequence
        await self.socket.send_json({"id": ident, "method": method, "params": params or {}})
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT):
                async for message in self.socket:
                    data = json.loads(message.data)
                    if self.kind == "discord":
                        self.capture_account_header(data)
                    if data.get("method") == "Page.frameNavigated":
                        frame = (data.get("params") or {}).get("frame") or {}
                        if not frame.get("parentId") and frame.get("url"):
                            self.page_url = str(frame["url"])[:400]
                    if self.kind == "discord":
                        method = data.get("method")
                        params = data.get("params") or {}
                        if method == "Network.responseReceived":
                            response = params.get("response") or {}
                            url = str(response.get("url", ""))
                            if url.startswith("https://discord.com/api/") and "/auth/" in url:
                                self.discord_auth_pending.add(params.get("requestId"))
                        elif method == "Network.loadingFinished":
                            request_id = params.get("requestId")
                            if request_id in self.discord_auth_pending:
                                self.discord_auth_pending.discard(request_id)
                                self.discord_auth_ready.add(request_id)
                    if data.get("method") == "Inspector.targetCrashed":
                        raise BrowserUnavailable("The browser ran out of resources. Reopen it; your saved session is safe.")
                    if data.get("id") == ident:
                        if "error" in data:
                            # Log only protocol metadata, never page content or credentials.
                            print(f"[{self.kind}-login] {method} failed (code {data['error'].get('code')})", flush=True)
                            raise BrowserCommandError(
                                "The page is still busy. Try that action again in a moment."
                            )
                        return data.get("result", {})
        except TimeoutError as exc:
            raise BrowserBusy(
                "The browser is still loading the page. Wait a moment and it will continue."
            ) from exc
        raise BrowserUnavailable("Browser connection closed. Reopen the login browser.")

    def capture_account_header(self, event):
        """Keep only this owner's Discord API credential, privately in memory."""
        params = event.get("params", {})
        request_id = params.get("requestId")
        if event.get("method") == "Network.requestWillBeSent":
            request = params.get("request", {})
            if request.get("url", "").startswith("https://discord.com/api/"):
                self.discord_requests.add(request_id)
                self.discord_headers[request_id] = self.discord_headers.get(request_id, {}) | request.get("headers", {})
        elif event.get("method") == "Network.requestWillBeSentExtraInfo":
            self.discord_headers[request_id] = params.get("headers", {})
        if request_id in self.discord_requests:
            headers = self.discord_headers.get(request_id, {})
            token = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
            if isinstance(token, str) and token:
                self.account_token = token
        if len(self.discord_headers) > 128:
            self.discord_headers.clear()
            self.discord_requests.clear()

    def login_status(self):
        message = "Open the login browser to manage your saved session."
        if self.kind == "discord":
            has_token = bool((os.getenv("USER_TOKEN", "") or "").strip())
            try:
                account = json.loads(Path("/tmp/midvox-discord-login.json").read_text(encoding="utf-8"))
                if isinstance(account, dict) and account.get("login_method") == "browser-v2":
                    message = f"Selected browser account: {account['username']} ({account['id']}). Sign in again here to change it."
                elif has_token:
                    message = (
                        "No browser account saved. Bump currently uses the USER_TOKEN "
                        "environment variable. Sign in and save here to use this "
                        "account instead."
                    )
                else:
                    message = "No browser account saved and USER_TOKEN is not set. Sign in and save to choose the bump account."
            except (OSError, ValueError, KeyError, TypeError):
                message = (
                    "No browser account saved. Bump currently uses the USER_TOKEN "
                    "environment variable. Sign in and save here to use this "
                    "account instead."
                    if has_token else
                    "No browser account saved and USER_TOKEN is not set. Sign in and save to choose the bump account."
                )
        elif self.kind == "instagram":
            try:
                contents = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
                saved = bool(instagram_browser_cookies(contents))
            except (OSError, ValueError, TypeError, AttributeError):
                saved = False
            message = (
                "An Instagram session is saved. If Instagram opens signed in to "
                "the old account, press Clear saved session first, then open the "
                "browser and sign in again."
                if saved else
                "No Instagram session saved. Sign in and save to enable Reel downloads."
            )
        else:
            if self.auto_saved:
                backup = (
                    "encrypted in MongoDB"
                    if self.auto_saved_backed_up else
                    "saved in this container only; retry Save session when the database is reachable"
                )
                message = (
                    f"YouTube session captured automatically and {backup}. "
                    "You can close the browser and redeploy the full bot."
                )
            else:
                try:
                    contents = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
                    saved = bool(youtube_browser_cookies(contents))
                except (OSError, ValueError, TypeError, AttributeError):
                    saved = False
                message = (
                    "A YouTube session is saved. Sign in again here to replace it."
                    if saved else
                    "No YouTube session saved. Sign in; it is captured automatically "
                    "the moment Google finishes, even if the page then runs out of memory."
                )
        return {
            "message": message,
            "running": bool(self.socket and not self.socket.closed),
            "saved": self.auto_saved,
            "page": self.page_url,
            "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
        }

    async def stop(self):
        # stop() may be called by the watcher itself after it captures a
        # Discord token. Detach first so cancelling the current task cannot
        # interrupt the shutdown halfway through.
        watcher = self.watcher
        self.watcher = None
        if watcher is not None and watcher is not asyncio.current_task():
            watcher.cancel()
            try:
                await watcher
            except (asyncio.CancelledError, Exception):
                pass
        if self.session:
            await self.session.close()
        for process in (self.process, self.display):
            if process and process.returncode is None:
                terminate_process_tree(process)
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    if os.name != "nt":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except OSError:
                            pass
                    process.kill()
                    await process.wait()
        # The profile intentionally survives a crash: reopening resumes the
        # same Google/Instagram session instead of starting over.
        for handle in self.log_handles:
            try:
                handle.close()
            except OSError:
                pass
        self.log_handles.clear()
        self.process = self.display = self.session = self.socket = None
        self.display_name = None
        self.debug_port = None
        self.page_url = None
        self.account_token = None
        self.discord_requests.clear()
        self.discord_headers.clear()
        self.discord_auth_pending.clear()
        self.discord_auth_ready.clear()
        self.discord_captured = False

    def purge_profile(self):
        """Forget the browser profile once its session is safely saved."""
        shutil.rmtree(self.profile_dir, ignore_errors=True)
        self.auto_saved = False
        self.auto_saved_backed_up = False
        self.auto_saved_at = 0.0
        self.last_cookie_check = 0.0
        self.discord_captured = False

    async def maybe_autosave(self):
        """Persist cookies as soon as sign-in completes.

        Chrome can be OOM-killed while the heavy YouTube app loads right after a
        Google sign-in. Saving the moment the auth cookies appear means a crash
        cannot lose the login. Runs inside the request lock, so it never races a
        screenshot or an input command on the same DevTools socket.
        """
        if self.kind == "discord":
            await self.maybe_autosave_discord()
            return
        if self.kind not in ("youtube", "instagram") or self.auto_saved:
            return
        now = time.monotonic()
        if now - self.last_cookie_check < 0.8:
            return
        self.last_cookie_check = now
        try:
            cookies = (await self.command("Network.getAllCookies")).get("cookies", [])
        except Exception:
            return
        try:
            header = (
                instagram_cookie_header if self.kind == "instagram"
                else youtube_cookie_header
            )(cookies)
        except ValueError:
            return
        # A session restored from the store is already in the cookie jar at
        # attach time. Treating it as a fresh sign-in would save a duplicate
        # and navigate away from the page the owner just opened, leaving a
        # blank frame. Only a changed session counts as a completed login.
        stored = self.read_cookie_store().get(self.kind) or []
        previous = stored[0] if isinstance(stored, list) and stored else ""
        if not session_changed(self.kind, header, previous):
            # Nothing new yet. Check less often so an idle page stays cheap.
            self.last_cookie_check = now + 1.5
            return
        self.save_cookie_header(self.kind, header)
        backed_up = False
        try:
            from youtube_session_store import transfer
            backed_up = await asyncio.to_thread(transfer, kind=self.kind)
        except Exception:
            backed_up = False
        self.auto_saved = True
        self.auto_saved_backed_up = bool(backed_up)
        self.auto_saved_at = time.monotonic()
        label = "Instagram" if self.kind == "instagram" else "YouTube"
        print(
            f"[{self.kind}-login] {label} session captured automatically "
            f"(mongodb backup: {'ok' if backed_up else 'failed'})",
            flush=True,
        )
        try:
            # Leave the heavy authenticated page before it exhausts memory.
            # A local confirmation page makes the saved state obvious instead
            # of leaving an empty white frame.
            await self.command("Page.navigate", {"url": saved_page_html(label)})
        except Exception:
            pass
        try:
            self.restart_cobalt()
        except Exception:
            pass

    async def autosave_watcher(self):
        """Capture the session even if the dashboard tab stops polling."""
        try:
            while self.socket is not None and not self.socket.closed:
                await asyncio.sleep(1)
                if self.socket is None or self.socket.closed:
                    return
                async with self.lock:
                    await self.maybe_autosave()
                    close_discord = (
                        self.kind == "discord" and self.discord_captured
                    )
                if close_discord:
                    # The browser's Discord app keeps its own Gateway socket.
                    # With the bump worker also connected, Discord sees two
                    # sessions for one user token and revokes it.
                    await self.stop()
                    self.purge_profile()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    @staticmethod
    def read_discord_login_token():
        """Return the token already saved on disk, if any."""
        try:
            account = json.loads(Path("/tmp/midvox-discord-login.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return account.get("token") if isinstance(account, dict) else None

    async def capture_discord_auth_token(self):
        """Read the token out of finished Discord auth/MFA responses."""
        for request_id in list(self.discord_auth_ready):
            self.discord_auth_ready.discard(request_id)
            try:
                body = await self.command(
                    "Network.getResponseBody", {"requestId": request_id}
                )
                payload = json.loads(body.get("body") or "")
            except Exception:
                continue
            token = payload.get("token") if isinstance(payload, dict) else None
            if isinstance(token, str) and token:
                self.account_token = token
                break

    async def read_discord_token(self):
        """Read the token Discord stored locally or sent to its own API."""
        if not self.account_token:
            await self.capture_discord_auth_token()
        if self.account_token:
            return self.account_token
        try:
            stored = await self.command("DOMStorage.getDOMStorageItems", {
                "storageId": {"securityOrigin": "https://discord.com", "isLocalStorage": True},
            })
        except Exception:
            return None
        entries = dict(stored.get("entries", []))
        try:
            token = json.loads(entries.get("token", "null"))
        except (ValueError, TypeError):
            token = None
        if isinstance(token, str) and token:
            return token
        try:
            tokens = json.loads(entries.get("tokens", "{}"))
        except (ValueError, TypeError):
            return None
        if isinstance(tokens, dict) and len(tokens) == 1:
            value = next(iter(tokens.values()))
            if isinstance(value, str):
                return value
        return None

    @staticmethod
    def stop_account_worker():
        """Restart the bump worker so it drops a cached or cleared login."""
        pid_file = Path("/tmp/midvox-bump-worker.pid")
        if not pid_file.exists():
            return
        try:
            pid = int(pid_file.read_text())
            if b"bump_sidecar.py" in Path(f"/proc/{pid}/cmdline").read_bytes():
                os.kill(pid, signal.SIGTERM)
        except (OSError, ValueError):
            pass

    async def clear_saved_session(self):
        """Forget the saved login locally and in MongoDB, and reset the browser."""
        await self.stop()
        self.purge_profile()
        backup_cleared = False
        try:
            from youtube_session_store import clear as clear_saved_login
            await asyncio.to_thread(clear_saved_login, self.kind)
            backup_cleared = True
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            print(
                f"[{self.kind}-login] could not clear MongoDB backup: {message}",
                flush=True,
            )
        if self.kind == "discord":
            self.stop_account_worker()
        else:
            try:
                self.restart_cobalt()
            except Exception:
                pass
        label = "Instagram" if self.kind == "instagram" else self.kind.title()
        if backup_cleared:
            return (
                f"{label} saved session cleared. Open the browser to sign in "
                "with a new account."
            )
        return (
            f"Could not clear the saved {label} session completely. "
            "Check MONGO_URI, then click Clear saved session again."
        )

    async def persist_discord_login(self, token):
        """Validate and store a Discord user token; return (account, backed_up)."""
        session = self.session
        temporary = session is None
        if temporary:
            session = ClientSession(timeout=ClientTimeout(total=15, connect=5))
        try:
            async with session.get(
                "https://discord.com/api/v10/users/@me",
                headers={
                    "Authorization": token,
                    "User-Agent": chrome_user_agent(),
                    "X-Discord-Locale": "en-US",
                    "X-Discord-Timezone": "UTC",
                },
            ) as response:
                if response.status != 200:
                    raise ValueError(
                        "Discord could not validate this login. Complete verification and try again."
                    )
                account = await response.json()
        finally:
            if temporary:
                await session.close()
        if account.get("bot"):
            raise ValueError("Sign in with the account you want to use for bumping.")
        contents = json.dumps({
            "token": token, "id": account["id"],
            "username": account["username"], "login_method": "browser-v2",
        })
        path = Path("/tmp/midvox-discord-login.json")
        pending = path.with_suffix(".pending")
        pending.write_text(contents, encoding="utf-8")
        pending.chmod(0o600)
        pending.replace(path)
        backed_up = False
        try:
            from youtube_session_store import transfer
            backed_up = await asyncio.to_thread(transfer, kind="discord")
        except Exception:
            backed_up = False
        if backed_up:
            # The bump worker caches its login; restart it to pick this one up.
            self.stop_account_worker()
        return account, bool(backed_up)

    async def maybe_autosave_discord(self):
        """Save the token as soon as Discord issues one, before the app loads."""
        if self.auto_saved:
            return
        now = time.monotonic()
        if now - self.last_cookie_check < 1.0:
            return
        self.last_cookie_check = now
        try:
            # Drain buffered DevTools events so an Authorization header sent
            # during the login redirect is seen without another command.
            await self.command("Network.getAllCookies")
        except Exception:
            return
        # The auth (or MFA) response body carries the token the instant Discord
        # accepts the credentials, before the heavy client app starts loading.
        await self.capture_discord_auth_token()
        token = self.account_token
        if not token:
            return
        if token == self.read_discord_login_token():
            # This is the session that was already saved. Do not leave Discord
            # open: the page holds a live Gateway, and the bump worker is about
            # to open a second one with the same token.
            self.auto_saved = True
            self.discord_captured = True
            return
        try:
            account, backed_up = await self.persist_discord_login(token)
        except Exception as exc:
            print(
                f"[discord-login] automatic capture deferred: {str(exc)[:160]}",
                flush=True,
            )
            self.last_cookie_check = now + 5.0
            return
        self.auto_saved = True
        self.auto_saved_backed_up = backed_up
        self.auto_saved_at = time.monotonic()
        self.discord_captured = True
        print(
            f"[discord-login] Discord account {account.get('username')} "
            f"({account.get('id')}) captured automatically "
            f"(mongodb backup: {'ok' if backed_up else 'failed'})",
            flush=True,
        )
        try:
            await self.command("Page.navigate", {"url": saved_page_html("Discord")})
        except Exception:
            pass

    @staticmethod
    def read_cookie_store():
        """Read the shared Cobalt cookie store without losing other services."""
        try:
            store = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            store = {}
        return store if isinstance(store, dict) else {}

    @classmethod
    def save_cookie_header(cls, kind, header):
        """Atomically replace one service's session in the shared store."""
        store = cls.read_cookie_store()
        store[kind] = [header]
        pending = COOKIE_FILE.with_suffix(".pending")
        pending.write_text(json.dumps(store), encoding="utf-8")
        pending.chmod(0o600)
        pending.replace(COOKIE_FILE)

    @staticmethod
    def restart_cobalt():
        """Restart Cobalt so it reloads cookies; return False when it is off."""
        pid_path = Path("/tmp/midvox-cobalt.pid")
        try:
            pid = int(pid_path.read_text())
            command = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ValueError):
            return False
        if b"src/cobalt.js" not in command:
            return False
        os.kill(pid, signal.SIGTERM)  # start.sh restarts only Cobalt.
        return True

    async def screenshot(self):
        # Chromium can briefly refuse capture during the first navigation.
        for attempt in range(3):
            try:
                # Xvfb has no reliable GPU compositor surface. Capture the view
                # directly so a loaded page does not fail with CDP -32000.
                return await self.command("Page.captureScreenshot", {
                    "format": "jpeg", "quality": SCREENSHOT_QUALITY,
                    "fromSurface": False, "optimizeForSpeed": True,
                })
            except (BrowserUnavailable, BrowserBusy):
                # Slow page: let the dashboard retry instead of killing the
                # browser mid-login.
                raise
            except (BrowserCommandError, TimeoutError):
                if attempt == 2:
                    raise
                await asyncio.sleep(1.0)

    @staticmethod
    def display_lock_owner(number):
        try:
            return int(Path(f"/tmp/.X{number}-lock").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    @classmethod
    def display_available(cls, number):
        """Reuse only display numbers whose previous Xvfb is really gone."""
        lock = Path(f"/tmp/.X{number}-lock")
        socket = Path(f"/tmp/.X11-unix/X{number}")
        if not lock.exists():
            # A killed Xvfb can leave its socket without a lock. Xvfb refuses
            # to take that display number again, so remove the stale socket.
            if socket.exists():
                try:
                    socket.unlink()
                except OSError:
                    pass
            return not socket.exists()
        owner = cls.display_lock_owner(number)
        if owner is None:
            return False
        try:
            os.kill(owner, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            return False
        else:
            return False
        # A crash can leave the lock and socket behind. Remove both only after
        # confirming the recorded Xvfb process no longer exists.
        for path in (lock, socket):
            try:
                path.unlink()
            except OSError:
                pass
        return not lock.exists() and not socket.exists()

    def open_browser_log(self, name):
        try:
            BROWSER_LOG_DIR.mkdir(parents=True, exist_ok=True)
            handle = open(BROWSER_LOG_DIR / f"{self.kind}-{name}.log", "wb", buffering=0)
        except OSError:
            return asyncio.subprocess.DEVNULL
        self.log_handles.append(handle)
        return handle

    def read_log_tail(self, name, limit=8):
        """Return a short, credential-free excerpt of a browser log."""
        try:
            with open(BROWSER_LOG_DIR / f"{self.kind}-{name}.log", "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 8192))
                text = handle.read().decode("utf-8", "replace")
        except OSError:
            return ""
        lines = []
        for line in text.splitlines()[-limit:]:
            lowered = line.lower()
            if not line.strip() or any(word in lowered for word in (
                    "cookie", "authorization", "password", "token=",
                    "dbus", "failed to call method", "object_proxy",
                    "failed to connect to the bus")):
                continue
            lines.append(line.strip()[:220])
        return " | ".join(lines)

    def failure_detail(self, reason):
        print(f"[{self.kind}-login] browser start failed: {reason}", flush=True)
        excerpts = []
        for label, name in (("Xvfb", "xvfb"), ("Chromium", "chromium")):
            excerpt = self.read_log_tail(name)
            if excerpt:
                print(f"[{self.kind}-login] {label}: {excerpt}", flush=True)
                excerpts.append(f"{label}: {excerpt}")
        mode = "headless" if self.headless else "headful"
        detail = (
            f"The login browser could not start "
            f"({mode} {Path(self.binary).name}: {reason})."
        )
        if LOW_MEMORY and (
            "out of memory" in reason or "did not answer" in reason
        ):
            detail += (
                " Render's 512 MB instance leaves too little memory for Chromium. "
                "Paste cookies on this page instead, or upgrade to the 2 GB instance."
            )
        if excerpts:
            detail = f"{detail} {' '.join(excerpts)}"
        return f"{detail[:1200]} Check the [login] lines in the deployment log."

    def read_debug_port(self):
        try:
            contents = (Path(self.profile_dir) / "DevToolsActivePort").read_text(encoding="utf-8")
            port = int(contents.splitlines()[0].strip())
        except (OSError, ValueError, IndexError):
            return None
        return port if 0 < port < 65536 else None

    @staticmethod
    def exit_description(process):
        code = process.returncode
        if code is None:
            return "is still running"
        if code < 0:
            if code == -9:
                hint = " (possibly out of memory)"
            elif code == -5:
                hint = " (crash; try the headful login-only mode or paste cookies)"
            else:
                hint = ""
            return f"was killed by signal {-code}{hint}"
        return f"exited with code {code}"

    async def start_display(self):
        failures = []
        for number in range(self.display_base, self.display_base + 10):
            if not self.display_available(number):
                failures.append(f":{number} is in use")
                continue
            log = self.open_browser_log("xvfb")
            try:
                process = await asyncio.create_subprocess_exec(
                    "Xvfb", f":{number}", "-screen", "0", "1100x800x24", "-nolisten", "tcp",
                    stdout=log, stderr=log, **CHILD_SESSION_KWARGS,
                )
            except OSError as exc:
                await self.stop()
                raise ValueError(
                    "The login browser could not start (Xvfb is missing: "
                    f"{exc.strerror or exc}). Check the deployment image, or set "
                    "LOGIN_HEADLESS=1 to skip the virtual display."
                ) from exc
            for _ in range(30):
                if process.returncode is not None:
                    break
                if Path(f"/tmp/.X11-unix/X{number}").exists():
                    break
                await asyncio.sleep(0.1)
            if process.returncode is None:
                self.display_name = f":{number}"
                self.display = process
                return
            failures.append(f":{number} {self.exit_description(process)}")
            await process.wait()
        detail = ", ".join(failures[-3:]) or "no free display"
        await self.stop()
        raise ValueError(
            f"The login browser could not start (Xvfb: {detail}). "
            "Check the [login] lines in the deployment log."
        )

    async def start(self):
        """Launch the browser, with clean-profile and binary fallbacks.

        Headful under Xvfb is the mode Google accepts, but on a small instance
        it can start Chrome and still never answer DevTools. Headless=new is
        smaller and starts reliably. A profile or binary left by an earlier
        failed launch can also wedge startup, so retry with a fresh profile and
        Debian's Chromium within one bounded window.
        """
        # A reopened Discord browser may auto-login from its profile. Allow the
        # watcher to recognise that saved token and close the tab again instead
        # of leaving a second Gateway running next to the bump worker.
        self.auto_saved = False
        self.auto_saved_backed_up = False
        self.auto_saved_at = 0.0
        self.last_cookie_check = 0.0
        self.discord_captured = False
        preferred = self.headless
        preferred_binary = CHROME_BIN
        binaries = login_chrome_candidates()
        attempts = []
        if self.headless:
            attempts.append((True, False, binaries[0]))
            attempts.append((True, True, binaries[0]))
        else:
            attempts.append((False, False, binaries[0]))
            attempts.append((True, True, binaries[0]))
        if len(binaries) > 1:
            attempts.append((True, True, binaries[1]))
        deadline = time.monotonic() + BROWSER_START_BUDGET
        last_error = None
        history = []
        for index, (headless, fresh_profile, binary) in enumerate(attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 5:
                break
            left = len(attempts) - index
            if left == 1:
                timeout = remaining
            elif index == 0:
                timeout = max(25.0, remaining * 0.4)
            else:
                timeout = max(20.0, remaining / left)
            timeout = min(BROWSER_START_TIMEOUT, timeout)
            self.headless = headless
            self.binary = binary
            started = time.monotonic()
            try:
                await self._start_once(timeout, binary=binary, fresh_profile=fresh_profile)
                elapsed = round(time.monotonic() - started, 2)
                record_browser_status(
                    self.kind, state="running", headless=headless,
                    binary=Path(binary).name, fresh_profile=fresh_profile,
                    seconds=elapsed, timeout=round(timeout, 1),
                    error="", attempts=history,
                )
                return
            except ValueError as exc:
                last_error = exc
                elapsed = round(time.monotonic() - started, 2)
                mode = "headless" if headless else "headful"
                print(f"[{self.kind}-login] {mode} attempt failed: {exc}", flush=True)
                history.append({
                    "mode": mode, "binary": Path(binary).name,
                    "fresh_profile": fresh_profile, "seconds": elapsed,
                    "timeout": round(timeout, 1), "error": str(exc)[:800],
                })
                record_browser_status(
                    self.kind, state="failed", headless=headless,
                    binary=Path(binary).name, fresh_profile=fresh_profile,
                    seconds=elapsed, timeout=round(timeout, 1),
                    error=str(exc)[:800], attempts=history,
                )
                await self.stop()
        # Never reuse the profile that just failed to start: a corrupt/cache
        # heavy profile would make every later Open browser hang again.
        await asyncio.to_thread(self.purge_profile)
        self.headless = preferred
        self.binary = preferred_binary
        raise last_error or ValueError("The login browser could not start.")

    async def _start_once(self, timeout=None, binary=None, fresh_profile=False):
        timeout = timeout or BROWSER_START_TIMEOUT
        binary = binary or CHROME_BIN
        self.binary = binary
        await self.stop()
        # Chrome children can outlive a crashed attempt. Clear them before
        # launching another browser or a 512 MB instance will run out of memory.
        await asyncio.to_thread(reap_orphan_browsers)
        if fresh_profile:
            await asyncio.to_thread(self.purge_profile)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.chmod(0o700)
        # A crash or killed attempt can leave singleton links and a port file
        # behind; Chrome then tries to talk to a browser that no longer exists.
        for name in ("DevToolsActivePort", "SingletonLock", "SingletonSocket",
                     "SingletonCookie"):
            try:
                (self.profile_dir / name).unlink()
            except OSError:
                pass
        # Let Chrome choose an ephemeral port and publish it in
        # DevToolsActivePort. Picking the port ourselves raced with Chrome's
        # own startup sockets; a lost bind leaves Chrome alive with no working
        # DevTools endpoint.
        self.debug_port = None
        if not self.headless:
            await self.start_display()
        args = [binary, "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                "--no-first-run", "--no-default-browser-check", "--password-store=basic",
                "--mute-audio", "--remote-allow-origins=*",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=0",
                f"--user-data-dir={self.profile_dir}",
                f"--window-size={VIEWPORT_WIDTH},{VIEWPORT_HEIGHT}",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--disable-hang-monitor",
                "--disable-sync", "--no-service-autorun",
                "--disable-session-crashed-bubble", "--disable-infobars",
                "--disable-notifications", "--disable-application-cache",
                "--disk-cache-size=1048576", "--media-cache-size=1048576",
                # Both modes skip background work so a 512 MB instance keeps
                # memory and CPU for the sign-in page itself.
                "--disable-extensions", "--disable-background-networking",
                "--disable-component-update", "--disable-default-apps",
                "--disable-breakpad", "--disable-crash-reporter"]
        if self.headless:
            # No Xvfb needed. Separate small renderer instead of the old
            # --single-process/--no-zygote pair, which crashed modern Chrome
            # with SIGTRAP before the DevTools endpoint came up.
            args.extend([
                "--headless=new",
                "--renderer-process-limit=1",
                "--js-flags=--max-old-space-size=128",
                "--lang=en-US",
                f"--user-agent={chrome_user_agent(binary)}",
                "--disable-features=Translate,BackForwardCache,"
                "CalculateNativeWinOcclusion,site-per-process,IsolateOrigins,"
                "OptimizationHints,MediaRouter,InterestFeedContentSuggestions,"
                "AutofillServerCommunication",
            ])
        else:
            # Headful under Xvfb with normal browser flags. Google rejects
            # headless Chromium and spoofed user agents at sign-in.
            args.extend([
                "--js-flags=--max-old-space-size=128",
                "--lang=en-US",
                "--disable-blink-features=AutomationControlled",
                "--window-position=0,0",
                # 512 MB cannot host one renderer per site. Turn site isolation
                # off so sign-in does not spawn extra renderer processes.
                "--renderer-process-limit=1",
                "--disable-site-isolation-trials",
                "--disable-features=site-per-process,IsolateOrigins,"
                "CalculateNativeWinOcclusion,Translate,BackForwardCache,"
                "OptimizationHints,MediaRouter,InterestFeedContentSuggestions,"
                "AutofillServerCommunication",
            ])
        args.append("about:blank" if self.kind in ("youtube", "instagram") else self.url)
        proxy = ""
        if self.kind in ("youtube", "instagram"):
            proxy = warp_proxy_url()
            if proxy:
                args.insert(-1, f"--proxy-server={proxy}")
            else:
                args.insert(-1, "--no-proxy-server")
        chromium_log = self.open_browser_log("chromium")
        env = dict(os.environ)
        # Chrome must not inherit a proxy from the sidecar environment when it
        # is launching direct; --no-proxy-server alone is not enough for every
        # network service path.
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy",
                    "GLOBAL_AGENT_HTTP_PROXY"):
            env.pop(key, None)
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        env["no_proxy"] = "127.0.0.1,localhost,::1"
        if self.display_name:
            env["DISPLAY"] = self.display_name
        mode = "headless" if self.headless else "headful"
        print(
            f"[{self.kind}-login] launching {mode} {Path(binary).name} "
            f"(fresh profile: {fresh_profile}, proxy: "
            f"{'on' if proxy else 'direct'}, start timeout {timeout:.0f}s)",
            flush=True,
        )
        try:
            self.process = await asyncio.create_subprocess_exec(
                *args, env=env,
                stdout=chromium_log, stderr=chromium_log, **CHILD_SESSION_KWARGS,
            )
        except OSError as exc:
            await self.stop()
            raise ValueError(
                "The login browser could not start "
                f"({Path(binary).name} is missing: {exc.strerror or exc}). "
                "Check the deployment image."
            ) from exc
        self.session = ClientSession(timeout=ClientTimeout(total=8, connect=3))
        # Chromium can be slow on a shared vCPU. Bound the whole sequence so a
        # wedged browser cannot hold the dashboard request open indefinitely,
        # while still allowing more than the old fixed 20-second window.
        deadline = time.monotonic() + timeout
        reason = "the DevTools endpoint did not answer"
        last_error = None
        base = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = (
                    "the DevTools endpoint did not answer within "
                    f"{timeout:.0f}s on port {self.debug_port or 'auto'}"
                )
                if last_error:
                    reason += f" (last error: {last_error})"
                break
            if self.display and self.display.returncode is not None:
                reason = f"Xvfb {self.exit_description(self.display)}"
                break
            if self.process.returncode is not None:
                reason = f"Chromium {self.exit_description(self.process)}"
                break
            if not base:
                self.debug_port = self.debug_port or self.read_debug_port()
                if self.debug_port:
                    base = f"http://127.0.0.1:{self.debug_port}"
                else:
                    await asyncio.sleep(0.2)
                    continue
            try:
                async with asyncio.timeout(remaining):
                    async with self.session.get(f"{base}/json/list") as response:
                        pages = await response.json()
                    page = next(
                        (p for p in pages if p.get("type") == "page"), None
                    )
                    if page is None:
                        # Headful Chrome can expose the endpoint before it has
                        # created a window, so ask it for a blank tab.
                        async with self.session.put(
                            f"{base}/json/new?about:blank"
                        ) as created:
                            if created.status < 400:
                                page = await created.json()
                    if page is None:
                        raise RuntimeError("DevTools returned no page target")
                    self.socket = await self.session.ws_connect(page["webSocketDebuggerUrl"])
                    # Page.enable delivers frameNavigated, which the dashboard
                    # uses to show where the browser actually is.
                    await self.command("Page.enable")
                    await self.command("Network.enable")
                    await self.command("Emulation.setDeviceMetricsOverride", {
                        "width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT,
                        "deviceScaleFactor": 1, "mobile": False,
                    })
                    # ChromeDriver marks pages as automated; plain CDP normally
                    # leaves this false, but make it explicit for Google.
                    await self.command("Page.addScriptToEvaluateOnNewDocument", {
                        "source": (
                            "Object.defineProperty(navigator,'webdriver',{get:()=>false});"
                            "if(!window.chrome){window.chrome={runtime:{}};}"
                        ),
                    })
                    if self.kind == "youtube":
                        # Account management needs no video streams or feed thumbnails.
                        # Keep Google sign-in scripts, images and verification intact.
                        await self.command("Network.setBlockedURLs", {"urls": [
                            "*://*.googlevideo.com/*", "*://*.ytimg.com/*",
                            "*://*.ggpht.com/*",
                        ]})
                    if self.kind == "discord":
                        # Avatars, emoji and media are most of the login page's
                        # memory use and are irrelevant while signing in.
                        await self.command("Network.setBlockedURLs", {"urls": [
                            "*://cdn.discordapp.com/*",
                            "*://media.discordapp.net/*",
                        ]})
                    if self.kind in ("youtube", "instagram"):
                        try:
                            contents = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
                        except (OSError, ValueError, TypeError, AttributeError):
                            contents = {}
                        if self.kind == "youtube":
                            cookies = youtube_browser_cookies(contents)
                        else:
                            cookies = instagram_browser_cookies(contents)
                        if cookies:
                            await self.command("Network.setCookies", {"cookies": cookies})
                        await self.command("Page.navigate", {"url": self.url})
                        self.watcher = asyncio.create_task(self.autosave_watcher())
                    elif self.kind == "discord":
                        await self.command("Page.navigate", {"url": self.url})
                        self.watcher = asyncio.create_task(self.autosave_watcher())
                    return
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
                reason = f"{type(exc).__name__} while attaching to Chromium"
                if self.socket is not None:
                    try:
                        await self.socket.close()
                    except Exception:
                        pass
                    self.socket = None
                await asyncio.sleep(0.5)
        detail = self.failure_detail(reason)
        await self.stop()
        raise ValueError(detail)

    async def handle(self, request):
        async with self.lock:
            self.last_used = time.monotonic()
            try:
                if request.method == "GET":
                    if not self.socket:
                        raise BrowserUnavailable("Open the login browser first.")
                    # Capture the session before painting: if the renderer is
                    # about to die, the cookies are already safe.
                    await self.maybe_autosave()
                    shot = await self.screenshot()
                    headers = {"Cache-Control": "no-store"}
                    if self.auto_saved:
                        headers["X-Midvox-Login-Saved"] = (
                            "1" if self.auto_saved_backed_up else "local"
                        )
                    if self.page_url:
                        # Header values must be latin-1; percent-encode the URL.
                        headers["X-Midvox-Page"] = urllib.parse.quote(
                            self.page_url, safe=":/?&=#%.-_"
                        )
                    return web.Response(body=base64.b64decode(shot["data"]),
                                        content_type="image/jpeg", headers=headers)
                data = await request.json()
                action = data.get("action")
                if action == "start":
                    await self.start()
                elif action == "stop":
                    await self.stop()
                elif action == "status":
                    return web.json_response(self.login_status())
                elif action == "clear":
                    message = await self.clear_saved_session()
                    status = self.login_status()
                    status["message"] = message
                    return web.json_response(status)
                elif action != "paste" and not self.socket:
                    raise BrowserUnavailable("Open the login browser first.")
                elif action == "click":
                    point = {"x": max(0.0, min(VIEWPORT_WIDTH - 1.0, float(data["x"]))),
                             "y": max(0.0, min(VIEWPORT_HEIGHT - 1.0, float(data["y"]))),
                             "button": "left", "clickCount": 1}
                    await self.command("Input.dispatchMouseEvent", dict(point, type="mousePressed"))
                    await self.command("Input.dispatchMouseEvent", dict(point, type="mouseReleased"))
                elif action == "text":
                    await self.command("Input.insertText", {"text": str(data.get("text", ""))[:2048]})
                elif action == "key":
                    key = data.get("key")
                    modifiers = int(data.get("modifiers", 0)) & 10
                    code = {"Enter": 13, "Tab": 9, "Backspace": 8, "Escape": 27,
                            "Delete": 46, "ArrowLeft": 37, "ArrowUp": 38,
                            "ArrowRight": 39, "ArrowDown": 40, "Home": 36, "End": 35}.get(key)
                    if key == "a" and modifiers == 2:
                        code = 65
                    if not code:
                        raise ValueError("Unsupported key")
                    for kind in ("keyDown", "keyUp"):
                        await self.command("Input.dispatchKeyEvent", {"type": kind, "key": key,
                                           "windowsVirtualKeyCode": code, "modifiers": modifiers})
                elif action in ("youtube", "discord", "instagram"):
                    if action != self.kind:
                        raise ValueError("Wrong login service")
                    # A fresh visit means the owner may sign in again, so allow
                    # another automatic capture of the new session.
                    self.auto_saved = False
                    self.auto_saved_backed_up = False
                    self.last_cookie_check = 0.0
                    await self.command("Page.navigate", {"url": self.url})
                elif action == "scroll":
                    await self.command("Input.dispatchMouseEvent", {
                        "type": "mouseWheel",
                        "x": VIEWPORT_WIDTH // 2, "y": VIEWPORT_HEIGHT // 2,
                        "deltaX": 0, "deltaY": int(data.get("delta", 400)),
                    })
                elif action == "save" and self.kind == "discord":
                    # The owner signs in directly on Discord. Keep the resulting
                    # credential server-side; never return it to the dashboard.
                    token = await self.read_discord_token()
                    if not token:
                        raise ValueError("Finish logging in to Discord before saving the session.")
                    account, backed_up = await self.persist_discord_login(token)
                    if not backed_up:
                        raise ValueError(
                            "Login saved in this container, but the encrypted "
                            "MongoDB backup failed. Check MongoDB and press "
                            "Save session again."
                        )
                    await self.stop()
                    self.purge_profile()
                    return web.json_response({"message": f"Saved Discord account {account['username']} ({account['id']}) and encrypted it in MongoDB. Bump will use this login instead of USER_TOKEN within 60 seconds."})
                elif action == "save":
                    cookies = (await self.command("Network.getAllCookies"))["cookies"]
                    if self.kind == "instagram":
                        header = instagram_cookie_header(cookies)
                        label = "Instagram"
                    else:
                        header = youtube_cookie_header(cookies)
                        label = "YouTube"
                    valid, detail = await asyncio.to_thread(
                        validate_saved_header, self.kind, header,
                    )
                    if valid is False:
                        raise ValueError(detail)
                    warning = (
                        f" Note: {detail}" if valid is None and detail else ""
                    )
                    self.save_cookie_header(self.kind, header)
                    try:
                        from youtube_session_store import transfer
                        backed_up = await asyncio.to_thread(transfer, kind=self.kind)
                    except Exception:
                        backed_up = False
                    if not backed_up:
                        raise ValueError("Session saved in this container, but the encrypted MongoDB backup failed. Keep this browser open and retry Save session after checking the database connection.")
                    restarted = self.restart_cobalt()
                    await self.stop()
                    self.purge_profile()
                    tail = (
                        "Cobalt is restarting."
                        if restarted else
                        "yt-dlp will use the new session on the next download."
                    )
                    return web.json_response({"message": f"{label} session saved and encrypted in MongoDB. It restores after redeploys or hosting changes when you keep the same database, NEXTAUTH_SECRET, and primary OWNER_IDS entry. {tail}{warning}"})
                elif action == "paste":
                    if self.kind == "discord":
                        token = normalize_discord_token(data.get("cookies"))
                        account, backed_up = await self.persist_discord_login(token)
                        if not backed_up:
                            raise ValueError(
                                "Token saved in this container, but the encrypted "
                                "MongoDB backup failed. Check MongoDB and paste again."
                            )
                        # Close any Discord tab that is already open so only
                        # the bump worker holds a Gateway for this token.
                        await self.stop()
                        self.purge_profile()
                        return web.json_response({"message": f"Saved Discord account {account['username']} ({account['id']}) and encrypted it in MongoDB. Bump will use this login instead of USER_TOKEN within 60 seconds."})
                    header = normalize_cookie_header(data.get("cookies"), self.kind)
                    valid, detail = await asyncio.to_thread(
                        validate_saved_header, self.kind, header,
                    )
                    if valid is False:
                        raise ValueError(detail)
                    warning = (
                        f" Note: {detail}" if valid is None and detail else ""
                    )
                    self.save_cookie_header(self.kind, header)
                    try:
                        from youtube_session_store import transfer
                        backed_up = await asyncio.to_thread(transfer, kind=self.kind)
                    except Exception:
                        backed_up = False
                    if not backed_up:
                        raise ValueError(
                            "Cookies were saved in this container, but the encrypted "
                            "MongoDB backup failed. Downloads work until the next "
                            "redeploy; check the database and paste again."
                        )
                    restarted = self.restart_cobalt()
                    self.purge_profile()
                    label = "Instagram" if self.kind == "instagram" else "YouTube"
                    tail = (
                        "Cobalt is restarting."
                        if restarted else
                        "yt-dlp will use them on the next download."
                    )
                    return web.json_response({"message": f"{label} cookies saved and encrypted in MongoDB. {tail}{warning}"})
                else:
                    raise ValueError("Unsupported action")
                return web.json_response(self.login_status())
            except BrowserUnavailable as exc:
                await self.stop()
                return web.json_response({"detail": str(exc), "reopen": True}, status=409)
            except Exception as exc:
                # Never return Chromium messages, cookies, or credentials.
                message = str(exc) if isinstance(exc, ValueError) else "Browser action failed. Reopen the login browser."
                return web.json_response({"detail": message}, status=400)

    async def reap(self):
        while True:
            await asyncio.sleep(60)
            if time.monotonic() - self.last_used > 1800:
                async with self.lock:
                    await self.stop()


async def main():
    # A previous sidecar may have been OOM-killed before it could stop its
    # browser. Clear those processes before accepting any login request.
    await asyncio.to_thread(reap_orphan_browsers)
    browsers = {
        "/browser": LoginBrowser("youtube"),
        "/discord-browser": LoginBrowser("discord"),
        "/instagram-browser": LoginBrowser("instagram"),
    }
    login_lock = asyncio.Lock()

    async def handle_login(request):
        selected = browsers.get(request.path)
        if selected is None:
            raise web.HTTPNotFound()
        # Only "start" needs cross-service coordination. Holding the global lock
        # for status and screenshot requests let one stuck browser make every
        # login page look unavailable.
        if request.method == "POST":
            try:
                action = (await request.json()).get("action")
            except (ValueError, AttributeError):
                action = None
            if action == "start":
                async with login_lock:
                    for other in browsers.values():
                        if other is not selected:
                            async with other.lock:
                                await other.stop()
        return await selected.handle(request)

    async def health(request):
        # start.sh and the dashboard use this to distinguish a live sidecar
        # from a process that exited before binding its port.
        return web.json_response({
            "status": "ok", "service": "owner-login", "pid": os.getpid(),
        })

    app = web.Application(client_max_size=8192)
    app.router.add_get("/healthz", health)
    for path in browsers:
        app.router.add_route("*", path, handle_login)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, LOGIN_HOST, LOGIN_PORT).start()
    except OSError as exc:
        await runner.cleanup()
        raise RuntimeError(
            f"cannot listen on {LOGIN_HOST}:{LOGIN_PORT}: {exc}"
        ) from exc
    print(f"[login] listening on http://{LOGIN_HOST}:{LOGIN_PORT}", flush=True)
    reapers = [asyncio.create_task(browser.reap()) for browser in browsers.values()]
    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
        except NotImplementedError:  # Windows development only
            signal.signal(sig, lambda *_: stopped.set())
    try:
        await stopped.wait()
    finally:
        for reaper in reapers:
            reaper.cancel()
        for browser in browsers.values():
            await browser.stop()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        print("[login] fatal: the owner login sidecar could not start:", file=sys.stderr, flush=True)
        traceback.print_exc()
        sys.exit(1)
