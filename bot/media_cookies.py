"""Normalize browser cookies from Railway variables for yt-dlp.

People paste cookies in wildly different shapes: a raw ``Cookie`` header, a
Cookie-Editor JSON export, a base64-encoded Netscape file, or just a path on
disk. yt-dlp only accepts a Netscape ``cookies.txt`` file, so convert every
supported shape here once and keep the result in the temp directory.
"""

import base64
import hashlib
import json
import os
import tempfile

_HEADER = "# Netscape HTTP Cookie File"
_SAVED = set()

_YOUTUBE_AUTH_COOKIES = {
    "SID", "HSID", "SSID", "APISID", "SAPISID", "LOGIN_INFO",
    "__Secure-1PSID", "__Secure-1PAPISID", "__Secure-1PSIDTS",
    "__Secure-3PSID", "__Secure-3PAPISID", "__Secure-3PSIDTS",
}


def _first_env(*names):
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _first_env_named(*names):
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return name, value
    return "", ""


def _cookie_domain(value, default):
    value = (value or default).strip()
    if not value:
        value = default
    value = value.lstrip(".")
    return "." + value if value else ""


def _json_to_netscape(content, default_domain):
    try:
        cookies = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(cookies, list):
        return None
    lines = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "").replace("\t", "").replace("\n", "")
        value = str(cookie.get("value") or "").replace("\t", "").replace("\n", "")
        if not name or not value:
            continue
        host_only = bool(cookie.get("hostOnly"))
        domain = _cookie_domain(cookie.get("domain"), default_domain)
        if not domain:
            continue
        if host_only:
            domain = domain.lstrip(".")
        path = str(cookie.get("path") or "/")
        secure = "TRUE" if cookie.get("secure") else "FALSE"
        expiry = cookie.get("expirationDate")
        expires = str(int(expiry)) if expiry and not cookie.get("session") else "0"
        lines.append(
            f"{domain}\t{'FALSE' if host_only else 'TRUE'}\t{path}\t"
            f"{secure}\t{expires}\t{name}\t{value}"
        )
    return _HEADER + "\n" + "\n".join(lines) + "\n" if lines else None


def _header_to_netscape(content, default_domain):
    if "=" not in content or "\t" in content:
        return None
    domain = _cookie_domain(None, default_domain)
    if not domain:
        return None
    lines = []
    for part in content.split(";"):
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if not name or not value or name.startswith("$"):
            continue
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
    return _HEADER + "\n" + "\n".join(lines) + "\n" if lines else None


def _netscape_fields(line):
    """Split a Netscape cookie line, accepting the #HttpOnly_ prefix."""
    text = line.rstrip("\r\n")
    if text.startswith("#HttpOnly_"):
        text = text[len("#HttpOnly_"):]
    elif not text.strip() or text.lstrip().startswith("#"):
        return None
    fields = text.split("\t")
    return fields if len(fields) == 7 else None


def _looks_like_netscape(content):
    if not content:
        return False
    lines = [line for line in content.splitlines() if line.strip()]
    if not lines:
        return False
    if content.lstrip().startswith(_HEADER):
        return True
    return any(_netscape_fields(line) for line in lines[:10])


def _decode_base64(content):
    try:
        decoded = base64.b64decode(content, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if _looks_like_netscape(decoded) or decoded.lstrip().startswith(("[", "{")):
        return decoded
    return None


def cookie_file_from_value(raw, default_domain, *, allow_path=True):
    """Return Netscape cookie text for one of the supported input shapes."""
    raw = (raw or "").strip()
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()
    if not raw:
        return None

    if allow_path and ("\n" not in raw and "\t" not in raw and "=" not in raw and ";" not in raw):
        if os.path.isfile(raw):
            try:
                with open(raw, encoding="utf-8", errors="replace") as cookie_file:
                    raw = cookie_file.read().strip()
            except OSError:
                return None

    decoded = _decode_base64(raw)
    if decoded:
        raw = decoded

    if raw.lstrip().startswith(("[", "{")):
        return _json_to_netscape(raw, default_domain)
    if _looks_like_netscape(raw):
        return raw if raw.startswith(_HEADER) else _HEADER + "\n" + raw
    return _header_to_netscape(raw, default_domain)


def _write_cookie_file(prefix, content):
    if not content:
        return None
    # Content-addressed paths keep a cache entry from pointing at a file that
    # another cookie update has overwritten. Otherwise saving a fresh dashboard
    # session could still hand yt-dlp the previous cookies.
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(
        tempfile.gettempdir(), f"{prefix}-cookies-{digest}.txt"
    )
    if path in _SAVED and os.path.isfile(path):
        return path
    descriptor, temporary = tempfile.mkstemp(
        prefix=f"{prefix}-", suffix=".tmp", dir=tempfile.gettempdir()
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            output.write(content)
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    _SAVED.add(path)
    return path


def _cookie_names(content):
    names = set()
    for line in (content or "").splitlines():
        fields = _netscape_fields(line)
        if fields:
            names.add(fields[5].strip())
    return names


def _session_header(kind):
    """Read one service's login header written by the dashboard.

    The on-disk format is ``{"youtube": ["SID=..."], "instagram": ["sessionid=..."]}``.
    Both services share the file so Cobalt can load them together.
    """
    path = os.getenv("COOKIE_PATH", "/tmp/midvox-youtube-cookies.json")
    try:
        with open(path, encoding="utf-8") as cookie_file:
            contents = json.load(cookie_file)
    except (OSError, ValueError):
        return ""
    if not isinstance(contents, dict):
        return ""
    entries = contents.get(kind)
    if isinstance(entries, str):
        return entries.strip()
    if isinstance(entries, list):
        return "; ".join(str(item).strip() for item in entries if isinstance(item, str) and item.strip())
    return ""


def youtube_session_header():
    """Read the YouTube login store written by the dashboard.

    The header is also useful as a hint for choosing Cobalt's first YouTube
    client.
    """
    return _session_header("youtube")


def instagram_session_header():
    """Read the Instagram session saved by the dashboard login browser."""
    return _session_header("instagram")


def _youtube_cookie_content():
    """Return (Netscape cookie text, source) for the owner's YouTube login.

    A session saved from the dashboard is the newest credential the owner has
    provided, so it wins over stale Railway YT_COOKIES/YOUTUBE_COOKIES values
    that would otherwise keep shadowing it forever.
    """
    header = youtube_session_header()
    saved = (
        cookie_file_from_value(header, ".youtube.com", allow_path=False)
        if header else None
    )
    if saved and (_cookie_names(saved) & _YOUTUBE_AUTH_COOKIES):
        return saved, "saved"
    env_name, raw = _first_env_named("YT_COOKIES", "YOUTUBE_COOKIES")
    env = cookie_file_from_value(raw, ".youtube.com") if raw else None
    if env:
        return env, f"env:{env_name}"
    if saved:
        return saved, "saved"
    return None, ""


def youtube_cookie_source():
    """Name the active cookie source without exposing cookie values."""
    return _youtube_cookie_content()[1]


def youtube_cookie_status():
    """Describe whether yt-dlp can use a YouTube login, without secrets."""
    content, source = _youtube_cookie_content()
    if not content:
        return {"source": "", "present": False, "cookies": 0}
    return {
        "source": source,
        "present": True,
        "cookies": len(_cookie_names(content)),
    }


def youtube_cookie_file():
    """Return a Netscape cookie file for yt-dlp, or None when unavailable."""
    content, _source = _youtube_cookie_content()
    return _write_cookie_file("midvox-youtube", content)


def _instagram_cookie_content():
    header = instagram_session_header()
    saved = (
        cookie_file_from_value(header, ".instagram.com", allow_path=False)
        if header else None
    )
    if saved and "sessionid" in _cookie_names(saved):
        return saved, "saved"
    env_name, raw = _first_env_named(
        "INSTAGRAM_COOKIES", "IG_COOKIES",
        "INSTAGRAM_COOKIE_FILE", "IG_COOKIE_FILE",
    )
    env = cookie_file_from_value(raw, ".instagram.com") if raw else None
    if env:
        return env, f"env:{env_name}"
    if saved:
        return saved, "saved"
    return None, ""


def instagram_cookie_header():
    content, _source = _instagram_cookie_content()
    if not content:
        return ""
    pairs = []
    for line in content.splitlines():
        fields = _netscape_fields(line)
        if not fields:
            continue
        domain = fields[0].lstrip("#").lstrip(".").lower()
        if domain == "instagram.com" or domain.endswith(".instagram.com"):
            pairs.append(f"{fields[5].strip()}={fields[6].strip()}")
    return "; ".join(pairs)


def instagram_cookie_status():
    """Describe whether a saved Instagram session exists, without secrets."""
    content, source = _instagram_cookie_content()
    if not content:
        return {"source": "", "present": False, "cookies": 0}
    return {
        "source": source,
        "present": True,
        "cookies": len(_cookie_names(content)),
    }


def instagram_cookie_file():
    content, _source = _instagram_cookie_content()
    return _write_cookie_file("midvox-instagram", content)


def instagram_credentials():
    username = _first_env("INSTAGRAM_USERNAME", "IG_USERNAME")
    password = _first_env("INSTAGRAM_PASSWORD", "IG_PASSWORD")
    return (username, password) if username and password else (None, None)
