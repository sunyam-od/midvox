import ast
import asyncio
import base64
import json
import os
import shutil
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[2] / "docker/youtube_login_server.py"
tree = ast.parse(source.read_text(encoding="utf-8"))


def _function(name):
    return next(node for node in tree.body if getattr(node, "name", "") == name)


cookie_functions = [
    "_cookie_header_value", "stable_cookie_pairs", "instagram_session_token",
    "session_changed", "youtube_cookie_header", "youtube_browser_cookies",
    "_instagram_domain", "instagram_cookie_header", "instagram_browser_cookies",
    "_cookie_domain_matches", "normalize_cookie_header",
]
assignment_names = {"_VOLATILE_COOKIES", "_GOOGLE_AUTH_COOKIES"}
cookie_nodes = [
    node for node in tree.body
    if (getattr(node, "name", "") in cookie_functions)
    or (
        isinstance(node, ast.Assign)
        and any(getattr(target, "id", "") in assignment_names for target in node.targets)
    )
]
namespace = {"json": json, "base64": base64, "os": __import__("os")}
exec(compile(ast.Module(body=cookie_nodes, type_ignores=[]), str(source), "exec"), namespace)
cookie_header = namespace["youtube_cookie_header"]

validation_nodes = [
    _function("_cookie_header_value"),
    _function("_instagram_api_outcome"),
    _function("_instagram_validation_requests"),
    _function("validate_instagram_header"),
]
namespace.update({
    "_DESKTOP_UA": "desktop-browser-agent",
    "_INSTAGRAM_UA": "instagram-mobile-agent",
    "_INSTAGRAM_WEB_APP_ID": "936619743392459",
    "_fetch": lambda *args, **kwargs: (0, "", b""),
})
exec(compile(ast.Module(body=validation_nodes, type_ignores=[]), str(source), "exec"), namespace)

browser_namespace = {"asyncio": asyncio, "time": __import__("time"), "json": json,
                     "os": __import__("os"), "Path": Path,
                     "tempfile": __import__("tempfile"), "HEADLESS_LOGIN": False,
                     "COMMAND_TIMEOUT": 15.0, "CHROME_BIN": "chromium",
                     "LOW_MEMORY": False, "SCREENSHOT_QUALITY": 60,
                     "BROWSER_START_TIMEOUT": 75.0, "BROWSER_START_BUDGET": 165.0,
                     "login_chrome_candidates": lambda: [
                         "/usr/bin/google-chrome-stable", "/usr/bin/chromium",
                     ],
                     "record_browser_status": lambda *args, **kwargs: None,
                     "reap_orphan_browsers": lambda: None,
                     "warp_proxy_url": lambda: "",
                     "BROWSER_LOG_DIR": Path(__import__("tempfile").gettempdir()) / "midvox-test-login"}
classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
exec(compile(ast.Module(body=classes, type_ignores=[]), str(source), "exec"), browser_namespace)


class LoginBrowserLaunchConfigTests(unittest.TestCase):
    def setUp(self):
        self.namespace = {
            "os": os, "shutil": shutil, "time": __import__("time"),
            "Path": Path,
        }
        nodes = [
            _function("login_chrome_candidates"),
            _function("_env_flag"),
            _function("warp_proxy_url"),
        ]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"),
             self.namespace)

    def test_symlinked_chrome_binaries_are_deduplicated_before_chromium(self):
        paths = {
            "google-chrome-stable": "/usr/bin/google-chrome-stable",
            "google-chrome": "/usr/bin/google-chrome",
            "chromium": "/usr/bin/chromium",
        }
        realpaths = {
            "/usr/bin/google-chrome-stable": "/opt/google/chrome/google-chrome",
            "/usr/bin/google-chrome": "/opt/google/chrome/google-chrome",
            "/usr/bin/chromium": "/usr/bin/chromium",
        }
        fake_os = type("Os", (), {
            "getenv": staticmethod(lambda name, default=None: ""),
            "path": type("OsPath", (), {
                "realpath": staticmethod(
                    lambda path: realpaths.get(path, path)
                ),
            })(),
        })()
        with patch.dict(self.namespace, {
            "shutil": type("Shutil", (), {"which": staticmethod(paths.get)})(),
            "os": fake_os,
        }):
            self.assertEqual(
                self.namespace["login_chrome_candidates"](),
                ["/usr/bin/google-chrome-stable", "/usr/bin/chromium"],
            )

    def test_login_browser_is_direct_unless_warp_is_opted_in(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOGIN_USE_WARP", None)
            os.environ.pop("LOGIN_DIRECT", None)
            self.assertEqual(self.namespace["warp_proxy_url"](), "")

    def test_login_browser_opt_in_warp_reads_fresh_proxy_file(self):
        with tempfile.TemporaryDirectory() as directory:
            proxy_file = Path(directory) / "proxy.txt"
            proxy_file.write_text("http://127.0.0.1:33211", encoding="utf-8")
            with patch.dict(self.namespace, {"Path": lambda *_: proxy_file}), \
                    patch.dict(os.environ, {
                        "LOGIN_USE_WARP": "1", "LOGIN_DIRECT": "0",
                    }, clear=False):
                self.assertEqual(
                    self.namespace["warp_proxy_url"](), "http://127.0.0.1:33211"
                )
            with patch.dict(self.namespace, {"Path": lambda *_: proxy_file}), \
                    patch.dict(os.environ, {
                        "LOGIN_USE_WARP": "1", "LOGIN_DIRECT": "1",
                    }, clear=False):
                self.assertEqual(self.namespace["warp_proxy_url"](), "")


class BrowserHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_discord_login_collects_only_its_own_api_authorization(self):
        browser = browser_namespace["LoginBrowser"]("discord")
        browser.capture_account_header({"method": "Network.requestWillBeSentExtraInfo", "params": {
            "requestId": "1", "headers": {"authorization": "selected-session"}}})
        self.assertIsNone(browser.account_token)
        browser.capture_account_header({"method": "Network.requestWillBeSent", "params": {
            "requestId": "1", "request": {"url": "https://discord.com/api/v10/users/@me", "headers": {}}}})
        self.assertEqual(browser.account_token, "selected-session")
        youtube = browser_namespace["LoginBrowser"]()
        self.assertIsNone(youtube.account_token)

    async def test_capture_uses_virtual_display_without_gpu_surface(self):
        from unittest.mock import AsyncMock
        browser = browser_namespace["LoginBrowser"]()
        browser.command = AsyncMock(return_value={"data": "image"})
        self.assertEqual(await browser.screenshot(), {"data": "image"})
        self.assertFalse(browser.command.call_args.args[1]["fromSurface"])

    async def test_protocol_crash_requires_reopen_without_capture_retry(self):
        class Socket:
            closed = False
            calls = 0

            async def send_json(self, data):
                self.calls += 1

            def __aiter__(self):
                return self

            async def __anext__(self):
                import json
                from types import SimpleNamespace
                return SimpleNamespace(data=json.dumps({
                    "method": "Inspector.targetCrashed", "params": {},
                }))

        browser = browser_namespace["LoginBrowser"]()
        browser.socket = Socket()
        with self.assertRaises(browser_namespace["BrowserUnavailable"]):
            await browser.screenshot()
        self.assertEqual(browser.socket.calls, 1)

    async def test_closed_connection_requests_reopen(self):
        from types import SimpleNamespace
        browser = browser_namespace["LoginBrowser"]()
        browser.socket = SimpleNamespace(closed=True)
        with self.assertRaises(browser_namespace["BrowserUnavailable"]):
            await browser.command("Page.captureScreenshot")

    async def test_login_opens_account_instead_of_video_feed(self):
        self.assertEqual(browser_namespace["LoginBrowser"]().url, "https://www.youtube.com/account")
        self.assertEqual(
            browser_namespace["LoginBrowser"]("instagram").url,
            "https://www.instagram.com/accounts/login/",
        )

    async def test_browser_chooses_display_and_debug_port_at_start(self):
        # Fixed displays and ports survive a crashed browser as stale locks and
        # make every later login attempt fail until the container restarts.
        browser = browser_namespace["LoginBrowser"]()
        self.assertIsNone(browser.display_name)
        self.assertIsNone(browser.debug_port)
        self.assertEqual(browser.display_base, 89)

    async def test_start_failure_reports_browser_without_leaking_credentials(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            browser_namespace["BROWSER_LOG_DIR"] = Path(directory)
            (Path(directory) / "youtube-xvfb.log").write_text(
                "Server is already active for display 89\n", encoding="utf-8")
            (Path(directory) / "youtube-chromium.log").write_text(
                "[188177:188177:ERROR:dbus/object_proxy.cc:572] Failed to call method\n"
                "Failed to move to new namespace\nCookie: SID=secret\n", encoding="utf-8")
            detail = browser_namespace["LoginBrowser"]().failure_detail("Chromium exited with code 1")
        self.assertIn("Chromium exited with code 1", detail)
        self.assertIn("Server is already active", detail)
        self.assertIn("Failed to move to new namespace", detail)
        self.assertNotIn("SID=secret", detail)
        self.assertNotIn("Failed to call method", detail)

    async def test_start_retries_fresh_profile_then_chromium(self):
        from unittest.mock import AsyncMock
        browser = browser_namespace["LoginBrowser"]("instagram")
        calls = []

        async def fake_start(timeout=None, binary=None, fresh_profile=False):
            calls.append((browser.headless, binary, fresh_profile))
            if len(calls) < 3:
                raise ValueError("DevTools endpoint did not answer")

        browser._start_once = fake_start
        browser.purge_profile = lambda: None
        browser.stop = AsyncMock()
        await browser.start()
        self.assertEqual(calls, [
            (False, "/usr/bin/google-chrome-stable", False),
            (True, "/usr/bin/google-chrome-stable", True),
            (True, "/usr/bin/chromium", True),
        ])

    async def test_start_failure_cleans_profile_and_restores_preferred_mode(self):
        from unittest.mock import AsyncMock
        browser = browser_namespace["LoginBrowser"]("instagram")
        calls = []

        async def fake_start(timeout=None, binary=None, fresh_profile=False):
            calls.append(binary)
            raise ValueError("DevTools endpoint did not answer")

        browser._start_once = fake_start
        browser.purge_profile = lambda: calls.append("purged")
        browser.stop = AsyncMock()
        with self.assertRaisesRegex(ValueError, "DevTools endpoint"):
            await browser.start()
        self.assertEqual(calls[-1], "purged")
        self.assertFalse(browser.headless)
        self.assertEqual(browser.binary, browser_namespace["CHROME_BIN"])


class YouTubeLoginTests(unittest.TestCase):
    def test_only_youtube_cookies_saved(self):
        cookies = [{"name": "SID", "value": "session", "domain": ".youtube.com"},
                   {"name": "PREF", "value": "preferences", "domain": "www.youtube.com"},
                   {"name": "OTHER", "value": "secret", "domain": ".google.com"},
                   {"name": "OTHER", "value": "secret", "domain": "evilyoutube.com"}]
        self.assertEqual(cookie_header(cookies), "SID=session; PREF=preferences")

    def test_anonymous_session_cannot_be_saved_as_login(self):
        with self.assertRaisesRegex(ValueError, "Finish signing in"):
            cookie_header([{"name": "PREF", "value": "x", "domain": ".youtube.com"}])

    def test_browser_restore_keeps_cookie_values_and_restricts_domain(self):
        cookies = namespace["youtube_browser_cookies"]({"youtube": ["SID=session==; PREF=value"]})
        self.assertEqual(cookies[0]["value"], "session==")
        self.assertTrue(all(c["domain"] == ".youtube.com" and c["secure"] for c in cookies))

    def test_missing_or_malformed_session_restores_no_cookies(self):
        for contents in ({}, {"youtube": []}, {"youtube": "invalid"}, {"youtube": [None]}):
            self.assertEqual(namespace["youtube_browser_cookies"](contents), [])


class InstagramLoginTests(unittest.TestCase):
    def test_only_instagram_cookies_are_saved(self):
        cookies = [
            {"name": "sessionid", "value": "session", "domain": ".instagram.com"},
            {"name": "csrftoken", "value": "csrf", "domain": "www.instagram.com"},
            {"name": "SID", "value": "youtube-secret", "domain": ".youtube.com"},
            {"name": "OTHER", "value": "secret", "domain": "evilinstagram.com"},
        ]
        self.assertEqual(
            namespace["instagram_cookie_header"](cookies),
            "sessionid=session; csrftoken=csrf",
        )

    def test_anonymous_instagram_session_cannot_be_saved(self):
        with self.assertRaisesRegex(ValueError, "Finish signing in"):
            namespace["instagram_cookie_header"](
                [{"name": "csrftoken", "value": "x", "domain": ".instagram.com"}]
            )

    def test_instagram_browser_restore_restricts_domain(self):
        cookies = namespace["instagram_browser_cookies"](
            {"instagram": ["sessionid=session==; csrftoken=value"]}
        )
        self.assertEqual(cookies[0]["value"], "session==")
        self.assertTrue(all(c["domain"] == ".instagram.com" and c["secure"] for c in cookies))

    def test_missing_instagram_session_restores_no_cookies(self):
        for contents in ({}, {"instagram": []}, {"instagram": "invalid"}, {"instagram": [None]}):
            self.assertEqual(namespace["instagram_browser_cookies"](contents), [])

    def test_cookie_churn_with_same_sessionid_is_not_a_new_login(self):
        old = "sessionid=stable; csrftoken=old; mid=first"
        new = "sessionid=stable; csrftoken=new; mid=second"
        self.assertFalse(namespace["session_changed"]("instagram", new, old))

    def test_new_instagram_sessionid_is_detected(self):
        old = "sessionid=old; csrftoken=same"
        new = "sessionid=new; csrftoken=same"
        self.assertTrue(namespace["session_changed"]("instagram", new, old))
        self.assertTrue(namespace["session_changed"]("instagram", "sessionid=new", ""))

    def test_youtube_still_ignores_only_volatile_cookie_rotation(self):
        old = "SID=old; __Secure-1PSIDTS=first"
        same = "SID=old; __Secure-1PSIDTS=second"
        changed = "SID=new; __Secure-1PSIDTS=second"
        self.assertFalse(namespace["session_changed"]("youtube", same, old))
        self.assertTrue(namespace["session_changed"]("youtube", changed, old))

    def test_netscape_httponly_sessionid_is_accepted(self):
        raw = (
            "# Netscape HTTP Cookie File\n"
            "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tabc==\n"
            ".instagram.com\tTRUE\t/\tTRUE\t0\tcsrftoken\tcsrf\n"
        )
        self.assertEqual(
            namespace["normalize_cookie_header"](raw, "instagram"),
            "sessionid=abc==; csrftoken=csrf",
        )


class InstagramValidationTests(unittest.TestCase):
    def validate(self, responses):
        calls = []

        def fake_fetch(url, headers, timeout=20):
            calls.append((url, headers))
            return responses[len(calls) - 1]

        with patch.dict(namespace, {"_fetch": fake_fetch}):
            result = namespace["validate_instagram_header"](
                "sessionid=valid; csrftoken=csrf-token"
            )
        return result, calls

    def test_web_account_endpoint_verifies_the_session_first(self):
        result, calls = self.validate([(200, "", b'{"user": {"pk": 1}}')])
        self.assertEqual(result, (True, ""))
        self.assertEqual(len(calls), 1)
        url, headers = calls[0]
        self.assertEqual(
            url, "https://www.instagram.com/api/v1/accounts/current_user/"
        )
        self.assertEqual(headers["X-IG-App-ID"], "936619743392459")
        self.assertEqual(headers["X-CSRFToken"], "csrf-token")

    def test_definitive_sign_out_is_rejected(self):
        result, calls = self.validate([
            (401, "", b'{"require_login": true, "message": "Please wait"}'),
            (403, "", b'{"status": "fail"}'),
        ])
        self.assertIs(result[0], False)
        self.assertIn("rejected this sessionid", result[1])
        self.assertEqual(len(calls), 2)

    def test_null_user_is_rejected(self):
        result, _ = self.validate([
            (200, "", b'{"user": null, "status": "ok"}'),
            (403, "", b'{"status": "fail"}'),
        ])
        self.assertIs(result[0], False)
        self.assertIn("not signed in", result[1])

    def test_generic_403_challenge_is_not_a_definitive_rejection(self):
        result, _ = self.validate([
            (403, "", b'{"message": "Please wait", "status": "fail"}'),
            (403, "", b'{"message": "Something went wrong", "status": "fail"}'),
        ])
        self.assertIsNone(result[0])
        self.assertIn("could not verify", result[1])

    def test_html_challenge_page_is_not_a_definitive_rejection(self):
        result, _ = self.validate([
            (200, "", b"<!doctype html><html>Login challenge</html>"),
            (200, "", b"<!doctype html><html>Login challenge</html>"),
        ])
        self.assertIsNone(result[0])

    def test_json_rate_limit_page_is_not_a_definitive_rejection(self):
        result, _ = self.validate([
            (200, "", b'{"message": "Please wait a few minutes", "status": "fail"}'),
            (403, "", b'{"message": "Something went wrong", "status": "fail"}'),
        ])
        self.assertIsNone(result[0])
        self.assertIn("could not verify", result[1])

    def test_mobile_endpoint_can_still_verify_when_web_is_ambiguous(self):
        result, calls = self.validate([
            (403, "", b'{"status": "fail"}'),
            (200, "", b'{"user": {"pk": 2}}'),
        ])
        self.assertEqual(result, (True, ""))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0], "https://i.instagram.com/api/v1/accounts/current_user/")

    def test_unreachable_is_inconclusive_with_detail(self):
        result, _ = self.validate([(0, "", b"error"), (0, "", b"error")])
        self.assertIsNone(result[0])
        self.assertIn("could not be reached", result[1])
