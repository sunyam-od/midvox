import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import instagram_api


class InstagramApiTests(unittest.TestCase):
    def setUp(self):
        instagram_api._reset_diagnostics()

    def test_shortcode_maps_to_the_numeric_media_id(self):
        self.assertEqual(
            instagram_api.shortcode_to_media_id("DcUAiUBzAw0"),
            "3968799529587444788",
        )

    def test_invalid_shortcode_is_rejected(self):
        self.assertIsNone(instagram_api.shortcode_to_media_id("not/a/shortcode"))
        self.assertIsNone(instagram_api.shortcode_to_media_id(""))

    def test_video_urls_are_deduplicated_and_highest_first(self):
        payload = {
            "items": [{
                "video_versions": [
                    {"url": "https://cdn.example/low.mp4", "width": 640, "height": 360},
                    {"url": "https://cdn.example/high.mp4", "width": 1080, "height": 1920},
                    {"url": "https://cdn.example/high.mp4", "width": 1080, "height": 1920},
                ],
            }],
            "data": {"x": {"video_url": "https://cdn.example/also.mp4"}},
        }
        self.assertEqual(
            instagram_api.video_urls(payload),
            ["https://cdn.example/high.mp4", "https://cdn.example/low.mp4",
             "https://cdn.example/also.mp4"],
        )

    def test_image_payload_has_no_video(self):
        payload = {"items": [{"image_versions2": {"candidates": [
            {"url": "https://cdn.example/image.jpg", "width": 1080, "height": 1920},
        ]}}]}
        self.assertEqual(instagram_api.video_urls(payload), [])

    def test_api_requests_use_the_saved_session(self):
        calls = []

        def fake_json(url, headers, timeout=15, deadline=None):
            calls.append((url, headers))
            return None

        cookie = "sessionid=session; csrftoken=csrf"
        with patch.object(instagram_api, "_json", side_effect=fake_json):
            instagram_api.api_payloads("DcUAiUBzAw0", cookie)

        self.assertTrue(calls)
        for _, headers in calls:
            self.assertEqual(headers["Cookie"], cookie)
        desktop = [headers for url, headers in calls if "graphql" in url]
        self.assertTrue(desktop)
        self.assertEqual(desktop[0]["X-CSRFToken"], "csrf")
        self.assertEqual(desktop[0]["X-IG-App-ID"], instagram_api.APP_ID)
        mobile = [headers for url, headers in calls if "/api/v1/media/" in url]
        self.assertTrue(mobile)
        self.assertEqual(mobile[0]["X-CSRFToken"], "csrf")

    def test_stops_after_a_payload_with_playable_renditions(self):
        calls = []

        def fake_json(url, headers, timeout=15, deadline=None):
            calls.append(url)
            return {"items": [{"video_versions": [
                {"url": "https://cdn.example/reel.mp4", "width": 720, "height": 1280},
            ]}]}

        with patch.object(instagram_api, "_json", side_effect=fake_json):
            payloads = instagram_api.api_payloads("DcUAiUBzAw0", "sessionid=session")

        self.assertEqual(len(calls), 1)
        self.assertTrue(payloads)

    def test_json_prefers_direct_then_falls_back_to_warp(self):
        calls = []

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "application/json"}

            def __init__(self, body):
                self.body = body

            def read(self, limit=-1):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(request, timeout, proxy=None):
            calls.append(proxy)
            if not proxy:
                raise instagram_api.urllib.error.URLError("direct blocked")
            return FakeResponse(b'{"items": []}')

        with patch.object(instagram_api, "_proxy_url", return_value="http://127.0.0.1:33211"), \
             patch.object(instagram_api, "_open", side_effect=fake_open):
            data = instagram_api._json(
                "https://www.instagram.com/api/v1/media/1/info/", {},
                timeout=5, deadline=time.monotonic() + 5,
            )

        self.assertEqual(data, {"items": []})
        self.assertEqual(calls, ["", "http://127.0.0.1:33211"])
        self.assertIn("api:direct@www.instagram.com", instagram_api.last_error())
        self.assertIn("api:warp@www.instagram.com", instagram_api.last_error())
        self.assertNotIn("session", instagram_api.last_error())

    def test_json_does_not_retry_warp_after_valid_fail_payload(self):
        calls = []

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "application/json"}

            def read(self, limit=-1):
                return b'{"status":"fail","message":"login wall"}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(request, timeout, proxy=None):
            calls.append(proxy)
            return FakeResponse()

        with patch.object(instagram_api, "_proxy_url", return_value="http://127.0.0.1:33211"), \
             patch.object(instagram_api, "_open", side_effect=fake_open):
            data = instagram_api._json(
                "https://i.instagram.com/api/v1/media/1/info/", {},
                timeout=5, deadline=time.monotonic() + 5,
            )

        self.assertEqual(data["status"], "fail")
        self.assertEqual(calls, [""])

    def test_prefers_a_rendition_that_already_fits(self):
        payload = {"items": [{"video_versions": [
            {"url": "https://cdn.example/high.mp4", "width": 1080, "height": 1920},
            {"url": "https://cdn.example/low.mp4", "width": 640, "height": 360},
        ]}]}
        sizes = {
            "https://cdn.example/high.mp4": 20_000_000,
            "https://cdn.example/low.mp4": 4_000_000,
        }
        with patch.object(instagram_api, "api_payloads", return_value=[payload]), \
             patch.object(instagram_api, "_probe_size", side_effect=lambda url, cookie, timeout=0: sizes.get(url)), \
             patch.object(instagram_api, "_download_media", return_value="/tmp/reel.mp4") as media:
            result = instagram_api.download("DcUAiUBzAw0", 9_500_000)

        self.assertEqual(result, "/tmp/reel.mp4")
        self.assertEqual(media.call_args.args[0], "https://cdn.example/low.mp4")

    def test_uses_the_smallest_source_when_no_rendition_fits(self):
        payload = {"items": [{"video_versions": [
            {"url": "https://cdn.example/high.mp4", "width": 1080, "height": 1920},
            {"url": "https://cdn.example/low.mp4", "width": 720, "height": 1280},
        ]}]}
        sizes = {
            "https://cdn.example/high.mp4": 40_000_000,
            "https://cdn.example/low.mp4": 12_000_000,
        }
        with patch.object(instagram_api, "api_payloads", return_value=[payload]), \
             patch.object(instagram_api, "_probe_size", side_effect=lambda url, cookie, timeout=0: sizes.get(url)), \
             patch.object(instagram_api, "_download_media", return_value="/tmp/reel.mp4") as media:
            result = instagram_api.download("DcUAiUBzAw0", 9_500_000)

        self.assertEqual(result, "/tmp/reel.mp4")
        self.assertEqual(media.call_args.args[0], "https://cdn.example/low.mp4")

    def test_api_payloads_stop_at_the_deadline(self):
        calls = []
        with patch.object(
            instagram_api, "_json", side_effect=lambda *a, **k: calls.append(1)
        ):
            payloads = instagram_api.api_payloads(
                "DcUAiUBzAw0", "sessionid=session", deadline=time.monotonic() - 1,
            )
        self.assertEqual(payloads, [])
        self.assertEqual(calls, [])

    def test_download_skips_media_once_deadline_passed(self):
        payload = {"items": [{"video_versions": [
            {"url": "https://cdn.example/reel.mp4", "width": 720, "height": 1280},
        ]}]}
        with patch.object(instagram_api, "api_payloads", return_value=[payload]), \
             patch.object(instagram_api, "_probe_sizes"), \
             patch.object(instagram_api, "_download_media") as media:
            result = instagram_api.download(
                "DcUAiUBzAw0", 9_500_000, deadline=time.monotonic() - 1,
            )
        self.assertIsNone(result)
        media.assert_not_called()

    def test_api_uses_live_warp_proxy_when_available(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "warp-proxy.txt")
            with open(path, "w", encoding="utf-8") as output:
                output.write("http://127.0.0.1:33211")
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(instagram_api, "_WARP_PROXY_FILE", path):
                self.assertEqual(
                    instagram_api._proxy_url(), "http://127.0.0.1:33211"
                )
                stale = time.time() - 1000
                os.utime(path, (stale, stale))
                self.assertEqual(instagram_api._proxy_url(), "")

    def test_refuses_media_from_foreign_hosts(self):
        with patch.object(instagram_api.urllib.request, "urlopen") as fetch:
            self.assertIsNone(instagram_api._download_media(
                "https://evil.example/reel.mp4", "sessionid=session", 100, 5,
            ))
        fetch.assert_not_called()

    def test_download_returns_the_first_working_source_for_compression(self):
        with patch.object(instagram_api, "api_payloads", return_value=[{
            "items": [{"video_versions": [
                {"url": "https://cdn.example/big.mp4", "width": 1080, "height": 1920},
            ]}],
        }]), patch.object(instagram_api, "_download_media", return_value="/tmp/reel.mp4") as media, \
             patch("instagram_api.os.path.getsize", return_value=200):
            result = instagram_api.download("DcUAiUBzAw0", 9_500_000)
        self.assertEqual(result, "/tmp/reel.mp4")
        self.assertEqual(media.call_args.args[0], "https://cdn.example/big.mp4")
        self.assertGreaterEqual(media.call_args.args[2], 9_500_000)


if __name__ == "__main__":
    unittest.main()
