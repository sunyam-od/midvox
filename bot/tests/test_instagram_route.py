"""Verify Instagram route ordering, shared budget, and health diagnostics."""
import ast
import asyncio
import os
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from media_quality import DEFAULT_UPLOAD_LIMIT_BYTES, upload_budget

SOURCE = Path(__file__).resolve().parents[1] / "cogs/commands/insta_downloader.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
COG = next(
    node for node in TREE.body
    if isinstance(node, ast.ClassDef) and node.name == "InstaDownloader"
)
METHOD = next(
    node for node in COG.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    and node.name == "_download_and_send_inner"
)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".mp4")
        os.close(handle)
        with open(self.path, "wb") as output:
            output.write(b"\x00" * 2048)
        self.calls = []

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)

    def namespace(self, *, api=None, embed=None, cobalt_error=None):
        def fake_api(shortcode, limit, **kwargs):
            self.calls.append(("api", kwargs))
            return api

        def fake_embed(shortcode, limit, **kwargs):
            self.calls.append(("embed", kwargs))
            return embed

        return {
            "asyncio": asyncio,
            "time": time,
            "os": os,
            "partial": partial,
            "upload_budget": upload_budget,
            "UPLOAD_LIMIT_BYTES": None,
            "instagram_cookie_header": lambda: "sessionid=session",
            "youtube_cookie_file": lambda: None,
            "_env_flag": lambda name: False,
            "INSTAGRAM_API_SECONDS": 20,
            "INSTAGRAM_EMBED_SECONDS": 18,
            "INSTAGRAM_COBALT_SECONDS": 15,
            "INSTAGRAM_HOSTED_SECONDS": 20,
            "INSTAGRAM_YTDLP_SECONDS": 30,
            "INSTAGRAM_TOTAL_SECONDS": 75,
            "download_instagram_api": fake_api,
            "download_instagram_embed": fake_embed,
            "instagram_api_last_error": lambda: "api fail",
            "instagram_embed_last_error": lambda: "embed fail",
            "is_valid_video": lambda path: True,
            "compress_to_budget": lambda *a: None,
            "_trim_process_memory": lambda: None,
            "container_memory_mb": lambda: 740,
            "discord": SimpleNamespace(HTTPException=type("HTTPException", (Exception,), {})),
            "api": api,
            "embed": embed,
            "cobalt_error": cobalt_error,
        }

    def bot(self):
        bot = SimpleNamespace(
            _last_cobalt_error=None,
            _last_failure_reason="",
            _last_download_info={},
            _pending_lock_wait_seconds=0.25,
            _send_media=AsyncMock(return_value=None),
            _send_status=AsyncMock(return_value=None),
            _send_download_failure=AsyncMock(return_value=None),
            _hosted_download=lambda *a, **k: None,
            _ytdlp_download=lambda *a, **k: (None, "yt-dlp failed"),
        )

        def cobalt(url, limit, source, **kwargs):
            self.calls.append(("cobalt", kwargs))
            bot._last_cobalt_error = "error.api.fetch.fail"
            return None

        bot._cobalt_download = cobalt
        return bot

    def run_method(self, bot, namespace):
        exec(
            compile(ast.Module(body=[METHOD], type_ignores=[]), str(SOURCE), "exec"),
            namespace,
        )
        message = SimpleNamespace(
            guild=SimpleNamespace(filesize_limit=None), channel=object(),
        )
        return namespace["_download_and_send_inner"](
            bot, message, "https://www.instagram.com/reel/DcUAiUBzAw0/",
            {}, "instagram",
        )

    async def test_embed_route_wins_before_cobalt_and_reports_status(self):
        namespace = self.namespace(api=None, embed=self.path)
        bot = self.bot()
        started = time.monotonic()
        result = await self.run_method(bot, namespace)
        self.assertTrue(result)
        self.assertEqual([name for name, _ in self.calls], ["api", "embed"])
        api_deadline = self.calls[0][1]["deadline"]
        self.assertLessEqual(api_deadline - started, 20.1)
        embed_deadline = self.calls[1][1]["deadline"]
        self.assertLessEqual(embed_deadline - started, 75.1)
        info = bot._last_download_info
        self.assertEqual(info["status"], "ok")
        self.assertEqual(info["route"], "instagram_embed")
        self.assertEqual(info["bytes"], 2048)
        self.assertEqual(info["lock_wait_seconds"], 0.25)
        self.assertEqual(
            [route["name"] for route in info["routes"]],
            ["instagram_api", "instagram_embed"],
        )
        self.assertTrue(all(route["ok"] is False for route in info["routes"][:1]))
        bot._send_media.assert_awaited_once()
        self.assertFalse(os.path.exists(self.path))

    async def test_all_routes_tried_in_order_with_shared_budget(self):
        namespace = self.namespace(api=None, embed=None)
        bot = self.bot()
        result = await self.run_method(bot, namespace)
        self.assertFalse(result)
        self.assertEqual(
            [name for name, _ in self.calls], ["api", "embed", "cobalt"],
        )
        info = bot._last_download_info
        self.assertEqual(info["status"], "failed")
        self.assertEqual(
            [route["name"] for route in info["routes"]],
            ["instagram_api", "instagram_embed", "cobalt", "hosted", "ytdlp"],
        )
        self.assertTrue(all(
            route["seconds"] >= 0 for route in info["routes"]
        ))
        self.assertEqual(info["ytdlp_error"], "yt-dlp failed")
        self.assertEqual(info["cobalt_error"], "error.api.fetch.fail")
        self.assertEqual(info["routes"][0]["error"], "api fail")
        self.assertEqual(info["routes"][1]["error"], "embed fail")
        self.assertEqual(info["routes"][-1]["error"], "yt-dlp failed")
        self.assertGreaterEqual(info["seconds"], 0)
        bot._send_download_failure.assert_awaited_once()

    async def test_hung_route_is_reported_as_timeout(self):
        import threading

        namespace = self.namespace(api=None, embed=None)
        namespace["INSTAGRAM_API_SECONDS"] = 0.6
        namespace["INSTAGRAM_TOTAL_SECONDS"] = 4
        release = threading.Event()

        def slow_api(shortcode, limit, **kwargs):
            release.wait(1.5)
            return None

        namespace["download_instagram_api"] = slow_api
        namespace["download_instagram_embed"] = lambda *a, **k: None
        bot = self.bot()
        bot._cobalt_download = lambda *a, **k: None
        started = time.monotonic()
        result = await self.run_method(bot, namespace)
        elapsed = time.monotonic() - started
        release.set()
        self.assertFalse(result)
        self.assertLess(elapsed, 2.2)
        info = bot._last_download_info
        self.assertEqual(info["status"], "failed")
        self.assertEqual(info["routes"][0]["error"], "timeout")


if __name__ == "__main__":
    unittest.main()
