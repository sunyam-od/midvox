"""Instagram's own web and mobile API for Reels.

Instagram blocks anonymous datacenter traffic long before it reaches the CDN.
When the owner supplies a session, the web GraphQL endpoint and the mobile
media-info endpoint both return playable ``video_versions`` for a shortcode.
This module asks those two endpoints directly, so Reels download even when
Cobalt's generic Instagram extractor or yt-dlp are rate-limited.

Reels usually expose several renditions. The downloader probes their sizes and
prefers the best rendition that already fits Discord's upload budget, so the
common case never pays for a second ffmpeg encode. Only when every rendition is
too large does it keep the smallest source (the cheapest encode) and let the
caller compress it.
"""

import concurrent.futures
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from media_quality import source_cap

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
MOBILE_USER_AGENT = (
    "Instagram 275.0.0.27.98 Android (33/13; 280dpi; 720x1423; "
    "Xiaomi; Redmi 7; onclite; qcom; en_US; 458229237)"
)
APP_ID = "936619743392459"
GRAPHQL_DOC_ID = "8845758582119845"
_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_NO_COOKIE_HINT = (
    "No Instagram session is configured; add INSTAGRAM_COOKIES or sign in "
    "through the dashboard's Instagram login."
)
# How long a rendition size probe may take. A HEAD/Range round trip is cheap,
# but it must never delay the download on a slow CDN.
PROBE_TIMEOUT = 2.5
MAX_PROBES = 4
_WARP_PROXY_FILE = "/tmp/midvox-warp-proxy.txt"
_LAST_JSON_PROXY = ""
_DIAGNOSTICS = []
_MAX_DIAGNOSTICS = 24


def _reset_diagnostics():
    global _LAST_JSON_PROXY
    _LAST_JSON_PROXY = ""
    _DIAGNOSTICS.clear()


def _transport_label(proxy):
    return "warp" if proxy else "direct"


def _record_diagnostic(stage, url, proxy, outcome, started, *, status=None):
    host = urllib.parse.urlsplit(url).hostname or "unknown"
    entry = {
        "stage": stage,
        "host": host,
        "transport": _transport_label(proxy),
        "outcome": str(outcome)[:80],
        "seconds": round(time.monotonic() - started, 2),
    }
    if status is not None:
        entry["http"] = int(status)
    _DIAGNOSTICS.append(entry)
    if len(_DIAGNOSTICS) > _MAX_DIAGNOSTICS:
        del _DIAGNOSTICS[:-_MAX_DIAGNOSTICS]


def latest_diagnostics():
    """Return a copy of the latest secret-free Instagram API attempts."""
    return [dict(entry) for entry in _DIAGNOSTICS]


def last_error():
    """Summarize the latest API attempts without URLs, cookies or headers."""
    parts = []
    for entry in _DIAGNOSTICS[-5:]:
        text = f"{entry['stage']}:{entry['transport']}@{entry['host']}"
        if entry.get("http"):
            text += f" HTTP {entry['http']}"
        if entry["outcome"] and entry["outcome"] != "ok":
            text += f" {entry['outcome']}"
        parts.append(text)
    return "; ".join(parts)[:350]


def shortcode_to_media_id(shortcode):
    """Convert an Instagram shortcode into its numeric media primary key."""
    if not shortcode:
        return None
    value = 0
    try:
        for character in shortcode:
            value = value * 64 + _ALPHABET.index(character)
    except ValueError:
        return None
    return str(value)


def _cookie_value(header, name):
    for part in (header or "").split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and key == name:
            return value
    return ""


def _desktop_headers(shortcode, cookie_header):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.instagram.com/reel/{shortcode}/",
        "X-IG-App-ID": APP_ID,
        "X-ASBD-ID": "129477",
        "X-Requested-With": "XMLHttpRequest",
        "X-IG-WWW-Claim": "0",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
        csrf = _cookie_value(cookie_header, "csrftoken")
        if csrf:
            headers["X-CSRFToken"] = csrf
    return headers


def _mobile_headers(cookie_header):
    headers = {
        "User-Agent": MOBILE_USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US",
        "X-IG-App-ID": APP_ID,
        "X-FB-HTTP-Engine": "Liger",
        "X-FB-Client-IP": "True",
        "X-FB-Server-Cluster": "True",
        "X-IG-WWW-Claim": "0",
        "Content-Length": "0",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
        csrf = _cookie_value(cookie_header, "csrftoken")
        if csrf:
            headers["X-CSRFToken"] = csrf
    return headers


def _proxy_url():
    """Use the supervised WARP proxy for Instagram when it is healthy.

    Instagram rate-limits and challenges direct datacenter IPs, so the same
    egress that serves YouTube and Cobalt is tried first for API calls too.
    """
    if (os.getenv("YTDLP_DISABLE_WARP") or "").strip().lower() in (
        "1", "true", "yes", "on"
    ):
        return ""
    path = _WARP_PROXY_FILE
    proxy = ""
    try:
        if time.time() - os.stat(path).st_mtime <= 90:
            with open(path, encoding="utf-8") as handle:
                proxy = handle.read().strip()
    except OSError:
        pass
    if not proxy and not os.path.exists(path):
        proxy = (os.getenv("COBALT_PROXY_URL") or "").strip()
    return proxy if proxy.startswith("http") else ""


def _transport_proxies(prefer=None):
    """Try direct first, then the live WARP tunnel when direct is blocked.

    The owner's saved Instagram session is validated from the container's
    direct egress, and a WARP exit can be rate-limited or stalled for API
    calls. Direct is therefore the primary transport and WARP is kept as a
    fallback (or preferred when API metadata was only available via WARP).
    """
    proxies = []
    if prefer:
        proxies.append(prefer)
    proxies.append("")
    proxy = _proxy_url()
    if proxy and proxy not in proxies:
        proxies.append(proxy)
    return proxies


def _open(request, timeout, proxy=None):
    if proxy is None:
        proxy = _proxy_url()
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _json(url, headers, timeout=8, deadline=None):
    global _LAST_JSON_PROXY
    host = urllib.parse.urlsplit(url).hostname or "unknown"
    prefer = _LAST_JSON_PROXY or None
    for proxy in _transport_proxies(prefer=prefer):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.25:
                _record_diagnostic("api", url, proxy, "deadline_exhausted", time.monotonic())
                break
            limit = max(0.25, min(timeout, remaining))
        else:
            limit = timeout
        started = time.monotonic()
        request = urllib.request.Request(url, headers=headers)
        try:
            with _open(request, limit, proxy=proxy) as response:
                status = getattr(response, "status", 200)
                body = response.read(2 * 1024 * 1024)
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            _record_diagnostic("api", url, proxy, "http_error", started, status=error.code)
            print(
                f"[InstaAPI] {host} returned HTTP {error.code} via "
                f"{_transport_label(proxy)}"
            )
            if error.code in (401, 403, 408, 425, 429) or error.code >= 500:
                continue
            return None
        except Exception as error:
            _record_diagnostic("api", url, proxy, type(error).__name__, started)
            print(
                f"[InstaAPI] API request failed via {_transport_label(proxy)}: "
                f"{type(error).__name__}"
            )
            continue
        if "json" not in content_type.lower() and body.lstrip()[:1] not in (b"{", b"["):
            _record_diagnostic("api", url, proxy, "non_json", started, status=status)
            print(
                "[InstaAPI] API returned a non-JSON page via "
                f"{_transport_label(proxy)} (login wall or checkpoint)"
            )
            continue
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            _record_diagnostic("api", url, proxy, "invalid_json", started, status=status)
            continue
        if not isinstance(data, dict):
            _record_diagnostic("api", url, proxy, "unexpected_json", started, status=status)
            continue
        outcome = "ok"
        if data.get("require_login") is True or str(data.get("status") or "").lower() == "fail":
            outcome = "json_fail"
        _record_diagnostic("api", url, proxy, outcome, started, status=status)
        _LAST_JSON_PROXY = proxy
        return data
    return None


def _candidate(url, node=None, height=0, width=0):
    return {
        "url": url,
        "height": int(height or (node or {}).get("height") or 0),
        "width": int(width or (node or {}).get("width") or 0),
        "size": None,
    }


def _collect_candidates(node, found):
    if isinstance(node, dict):
        versions = node.get("video_versions")
        if isinstance(versions, list):
            for version in versions:
                if not isinstance(version, dict):
                    continue
                url = version.get("url")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    found.append(_candidate(url, version))
        for key in ("video_url", "contentUrl", "playable_url"):
            url = node.get(key)
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                found.append(_candidate(url, node))
        for value in node.values():
            _collect_candidates(value, found)
    elif isinstance(node, list):
        for value in node:
            _collect_candidates(value, found)


def video_candidates(payload):
    """Return distinct renditions, highest resolution first."""
    found = []
    _collect_candidates(payload, found)
    seen = set()
    ordered = []
    for candidate in sorted(
        found,
        key=lambda item: (item["height"], item["width"]),
        reverse=True,
    ):
        if candidate["url"] not in seen:
            seen.add(candidate["url"])
            ordered.append(candidate)
    return ordered


def video_urls(payload):
    """Return distinct video URLs, highest resolution first."""
    return [candidate["url"] for candidate in video_candidates(payload)]


def _probe_size(url, cookie_header, timeout=PROBE_TIMEOUT):
    """Return a rendition's byte size without downloading its body."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Range": "bytes=0-0",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    prefer = _LAST_JSON_PROXY or None
    for proxy in _transport_proxies(prefer=prefer):
        started = time.monotonic()
        request = urllib.request.Request(url, headers=headers)
        try:
            with _open(request, timeout=timeout, proxy=proxy) as response:
                status = getattr(response, "status", 200)
                content_range = response.headers.get("Content-Range", "")
                if "/" in content_range:
                    total = content_range.rsplit("/", 1)[-1].strip()
                    if total.isdigit():
                        _record_diagnostic("probe", url, proxy, "ok", started, status=status)
                        return int(total)
                length = response.headers.get("Content-Length", "")
                if length.isdigit():
                    _record_diagnostic("probe", url, proxy, "ok", started, status=status)
                    return int(length)
                _record_diagnostic("probe", url, proxy, "no_size", started, status=status)
                return None
        except urllib.error.HTTPError as error:
            _record_diagnostic("probe", url, proxy, "http_error", started, status=error.code)
            if error.code in (401, 403, 408, 425, 429) or error.code >= 500:
                continue
            return None
        except Exception as error:
            _record_diagnostic("probe", url, proxy, type(error).__name__, started)
    return None


def _probe_sizes(candidates, cookie_header, deadline=None):
    """Fill in sizes for the renditions in parallel, bounded by a deadline."""
    if deadline is not None and time.monotonic() >= deadline:
        return
    targets = [candidate for candidate in candidates if not candidate.get("size")][:MAX_PROBES]
    if not targets:
        return
    timeout = PROBE_TIMEOUT
    if deadline is not None:
        timeout = max(1.0, min(timeout, deadline - time.monotonic()))
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = {
            pool.submit(_probe_size, candidate["url"], cookie_header, timeout): candidate
            for candidate in targets
        }
        try:
            for future in concurrent.futures.as_completed(futures, timeout=timeout + 1):
                candidate = futures[future]
                try:
                    candidate["size"] = future.result()
                except Exception:
                    candidate["size"] = None
        except concurrent.futures.TimeoutError:
            pass


def _rank_candidates(candidates, limit, cap):
    """Order renditions so the first download is the fastest useful choice.

    Prefer the best rendition that already fits the Discord budget (no encode).
    Otherwise keep the smallest source so compression has the least work.
    """
    known = [candidate for candidate in candidates if candidate.get("size")]
    fitting = [
        candidate for candidate in known
        if 0 < candidate["size"] <= limit
    ]
    if fitting:
        return sorted(
            fitting,
            key=lambda item: (item["height"], item["width"], item["size"]),
            reverse=True,
        )

    unknown = [candidate for candidate in candidates if not candidate.get("size")]
    if not known:
        # Size probes failed. Keep the previous highest-quality order; one
        # request may still be under the budget.
        return sorted(
            unknown,
            key=lambda item: (item["height"], item["width"]),
            reverse=True,
        )

    usable = [candidate for candidate in known if candidate["size"] <= cap]
    ordered = sorted(usable, key=lambda item: item["size"])
    ordered.extend(sorted(
        (candidate for candidate in known if candidate["size"] > cap),
        key=lambda item: item["size"],
    ))
    ordered.extend(sorted(
        unknown,
        key=lambda item: (item["height"], item["width"]),
    ))
    return ordered


def api_payloads(shortcode, cookie_header, timeout=8, deadline=None):
    """Ask Instagram's API routes until one returns playable renditions."""
    media_id = shortcode_to_media_id(shortcode)
    payloads = []

    def expired():
        return deadline is not None and time.monotonic() >= deadline

    def call(url, headers):
        limit = timeout
        if deadline is not None:
            limit = max(0.5, min(timeout, deadline - time.monotonic()))
        return _json(url, headers, limit, deadline=deadline)

    if media_id and not expired():
        for base in ("https://i.instagram.com", "https://www.instagram.com"):
            if expired():
                break
            payload = call(
                f"{base}/api/v1/media/{media_id}/info/",
                _mobile_headers(cookie_header),
            )
            if payload:
                payloads.append(payload)
                if video_candidates(payload):
                    return payloads

    if not expired():
        variables = json.dumps({
            "shortcode": shortcode,
            "include_reel": True,
            "include_logged_out_extras": False,
            "server_timestamps": True,
        }, separators=(",", ":"))
        query = urllib.parse.urlencode({
            "doc_id": GRAPHQL_DOC_ID,
            "variables": variables,
        })
        payload = call(
            f"https://www.instagram.com/graphql/query/?{query}",
            _desktop_headers(shortcode, cookie_header),
        )
        if payload:
            payloads.append(payload)
            if video_candidates(payload):
                return payloads

    # The older private shortcode endpoint still works from some egress IPs
    # and needs no numeric media id.
    if not expired():
        payload = call(
            f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=dis",
            _desktop_headers(shortcode, cookie_header),
        )
        if payload:
            payloads.append(payload)
    return payloads


def _download_media(url, cookie_header, cap, timeout, *, deadline=None):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if not (
        host == "instagram.com"
        or host.endswith(".instagram.com")
        or host.endswith(".cdninstagram.com")
        or host.endswith(".fbcdn.net")
    ):
        print("[InstaAPI] refused a media URL outside Instagram's domains")
        return None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    prefer = _LAST_JSON_PROXY or None
    for proxy in _transport_proxies(prefer=prefer):
        if deadline is not None and time.monotonic() >= deadline:
            _record_diagnostic("media", url, proxy, "deadline_exhausted", time.monotonic())
            break
        request_timeout = max(1.0, float(timeout))
        if deadline is not None:
            request_timeout = min(request_timeout, max(1.0, deadline - time.monotonic()))
        started = time.monotonic()
        path = None
        keep = False
        try:
            request = urllib.request.Request(url, headers=headers)
            with _open(request, request_timeout, proxy=proxy) as response:
                status = getattr(response, "status", 200)
                length = response.headers.get("Content-Length", "")
                if length.isdigit() and int(length) > cap:
                    _record_diagnostic("media", url, proxy, "too_large", started, status=status)
                    print("[InstaAPI] Reel is larger than the compression source cap")
                    return None
                handle, path = tempfile.mkstemp(prefix="midvox_instagram_api_", suffix=".mp4")
                size = 0
                with os.fdopen(handle, "wb") as output:
                    while True:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise TimeoutError
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > cap:
                            _record_diagnostic("media", url, proxy, "too_large", started, status=status)
                            print("[InstaAPI] Reel exceeded the compression source cap")
                            return None
                        output.write(chunk)
            if size < 1024:
                _record_diagnostic("media", url, proxy, "too_small", started, status=status)
                continue
            with open(path, "rb") as output:
                head = output.read(12)
            if head[4:8] != b"ftyp" and head[:4] != b"\x1aE\xdf\xa3":
                _record_diagnostic("media", url, proxy, "invalid_media", started, status=status)
                continue
            keep = True
            _record_diagnostic("media", url, proxy, "ok", started, status=status)
            return path
        except urllib.error.HTTPError as error:
            _record_diagnostic("media", url, proxy, "http_error", started, status=error.code)
            print(
                f"[InstaAPI] media CDN returned HTTP {error.code} via "
                f"{_transport_label(proxy)}"
            )
        except Exception as error:
            _record_diagnostic("media", url, proxy, type(error).__name__, started)
            print(
                f"[InstaAPI] media download failed via "
                f"{_transport_label(proxy)}: {type(error).__name__}"
            )
        finally:
            if path and not keep and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
    return None


def download(shortcode, limit, *, cookie_header="", timeout=8, deadline=None):
    """Return a Reel path from Instagram's API, even when it needs compression.

    ``limit`` is the Discord upload budget. When a rendition already fits, it is
    downloaded directly and no encode is needed. Otherwise the smallest source
    is kept so the caller can encode it down; only the hard compression cap
    stops a download.
    """
    _reset_diagnostics()
    cap = source_cap(limit)
    if deadline is None:
        deadline = time.monotonic() + 45
    payloads = api_payloads(shortcode, cookie_header, timeout=timeout, deadline=deadline)
    if not payloads and not cookie_header:
        print(f"[InstaAPI] {_NO_COOKIE_HINT}")

    candidates = []
    seen = set()
    for payload in payloads:
        for candidate in video_candidates(payload):
            if candidate["url"] not in seen:
                seen.add(candidate["url"])
                candidates.append(candidate)
    if not candidates:
        print("[InstaAPI] no playable video version in the API response")
        return None

    _probe_sizes(candidates, cookie_header, deadline=deadline)
    for candidate in _rank_candidates(candidates, limit, cap):
        if time.monotonic() >= deadline:
            break
        remaining = max(1.0, deadline - time.monotonic())
        path = _download_media(
            candidate["url"], cookie_header, cap,
            min(timeout, remaining), deadline=deadline,
        )
        if path:
            try:
                size = candidate.get("size") or os.path.getsize(path)
            except OSError:
                size = 0
            print(
                f"[InstaAPI] downloaded Reel through Instagram's API "
                f"({size} bytes, {candidate['height']}p)"
            )
            return path
    return None
