"""Verify the yt-dlp options used for the YouTube Shorts route."""
import ast
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from media_quality import source_cap

SOURCE = Path(__file__).resolve().parents[1] / "cogs/commands/insta_downloader.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
COG = next(
    node for node in TREE.body
    if isinstance(node, ast.ClassDef) and node.name == "InstaDownloader"
)
METHOD = next(
    node for node in COG.body
    if isinstance(node, ast.FunctionDef) and node.name == "_ytdlp_download"
)


class FakeYoutubeDL:
    calls = []

    def __init__(self, options):
        self.options = options
        FakeYoutubeDL.calls.append(options)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class YouTubeRouteTests(unittest.TestCase):
    def setUp(self):
        FakeYoutubeDL.calls = []
        self.fake_ytdlp = types.SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        self.previous = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = self.fake_ytdlp
        self.folder = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.folder.name, "short.mp4")
        with open(self.path, "wb") as media:
            media.write(b"x" * 2048)

    def tearDown(self):
        if self.previous is None:
            sys.modules.pop("yt_dlp", None)
        else:
            sys.modules["yt_dlp"] = self.previous
        self.folder.cleanup()

    def download(self, result=None, error=None):
        self.youtube_calls = []

        def fake_youtube(*_args, **kwargs):
            self.youtube_calls.append(kwargs)
            if error is not None:
                raise error
            return self.path if result is None else result

        namespace = {
            "os": os,
            "tempfile": tempfile,
            "time": time,
            "youtube_cookie_file": lambda: None,
            "youtube_cookie_status": lambda: {"source": "", "present": False, "cookies": 0},
            "instagram_cookie_file": lambda: None,
            "instagram_credentials": lambda: (None, None),
            "_env_flag": lambda name: (os.getenv(name) or "").strip().lower() in (
                "1", "true", "yes", "on",
            ),
            "download_youtube_video": fake_youtube,
            "download_fitting_video": lambda *_a, **_k: None,
            "is_valid_video": lambda _path: True,
            "source_cap": source_cap,
            "_js_runtime": lambda: {"node": {}},
            "_browser_user_agent": lambda: "Mozilla/5.0 Test",
            "_warp_proxy_url": lambda: (os.getenv("COBALT_PROXY_URL") or "").strip(),
        }
        exec(
            compile(ast.Module(body=[METHOD], type_ignores=[]), str(SOURCE), "exec"),
            namespace,
        )
        return namespace["_ytdlp_download"](
            types.SimpleNamespace(), "https://youtube.com/shorts/abc", 9_500_000, "youtube",
        )

    def test_first_attempt_uses_local_pot_server_and_node(self):
        with patch.dict(os.environ, {
            "YOUTUBE_SESSION_SERVER": "http://127.0.0.1:8081/",
            "MEDIA_SOURCE_MAX_BYTES": "104857600",
            "COBALT_PROXY_URL": "",
            "MIDVOX_LOW_MEMORY": "0",
        }):
            result = self.download()
        self.assertEqual(result, (self.path, None))
        first = FakeYoutubeDL.calls[0]
        self.assertEqual(first["js_runtimes"], {"node": {}})
        self.assertEqual(
            first["extractor_args"]["youtubepot-bgutilhttp"]["base_url"],
            ["http://127.0.0.1:8081"],
        )
        clients = first["extractor_args"]["youtube"]["player_client"]
        self.assertEqual(clients, ["visionos", "android", "mweb"])
        self.assertIn("res", first["format_sort"])
        self.assertEqual(
            first["format"],
            "bv*[vcodec^=avc1]+ba[acodec^=mp4a]/b[ext=mp4]/bv*+ba/b",
        )
        self.assertEqual(first["max_filesize"], 104857600)
        self.assertTrue(first["overwrites"])
        self.assertNotIn("proxy", first)
        self.assertEqual(self.youtube_calls[0]["compress"], True)

    def test_yt_dlp_uses_the_warp_egress_when_configured(self):
        proxy = "http://127.0.0.1:33211"
        with patch.dict(os.environ, {
            "YOUTUBE_SESSION_SERVER": "http://127.0.0.1:8081/",
            "COBALT_PROXY_URL": proxy,
            "MIDVOX_LOW_MEMORY": "0",
        }):
            result = self.download()
        self.assertEqual(result, (self.path, None))
        self.assertTrue(FakeYoutubeDL.calls)
        for options in FakeYoutubeDL.calls:
            # The PoToken server mints on the same proxy, so YouTube sees a
            # token bound to the egress that fetched the video.
            self.assertEqual(options.get("proxy"), proxy)

    def test_low_memory_caps_quality_and_skips_compression(self):
        with patch.dict(os.environ, {
            "YOUTUBE_SESSION_SERVER": "http://127.0.0.1:8081/",
            "COBALT_PROXY_URL": "",
            "MIDVOX_LOW_MEMORY": "1",
        }):
            result = self.download()
        self.assertEqual(result, (self.path, None))
        first = FakeYoutubeDL.calls[0]
        self.assertIn("res:720", first["format_sort"])
        self.assertEqual(first["max_filesize"], 9_500_000)
        self.assertEqual(self.youtube_calls[0]["compress"], False)

    def test_low_memory_falls_back_to_smaller_heights(self):
        with patch.dict(os.environ, {
            "YOUTUBE_SESSION_SERVER": "http://127.0.0.1:8081/",
            "COBALT_PROXY_URL": "",
            "MIDVOX_LOW_MEMORY": "1",
        }):
            result = self.download(result=False)
        self.assertIsNone(result[0])
        self.assertIn("no playable file", result[1])
        self.assertEqual(len(FakeYoutubeDL.calls), 1)

    def test_youtube_auth_failure_stops_height_retries(self):
        with patch.dict(os.environ, {
            "YOUTUBE_SESSION_SERVER": "http://127.0.0.1:8081/",
            "COBALT_PROXY_URL": "",
            "MIDVOX_LOW_MEMORY": "1",
        }):
            result = self.download(
                error=RuntimeError("Sign in to confirm you're not a bot"),
            )
        self.assertIsNone(result[0])
        self.assertIn("Sign in to confirm you're not a bot", result[1])
        # Without cookies one auth failure is enough; lower heights cannot fix
        # an account/IP block and would only spend another few minutes.
        self.assertEqual(len(FakeYoutubeDL.calls), 1)


if __name__ == "__main__":
    unittest.main()
