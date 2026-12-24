"""Regression tests for AntiSpam+ targeted-bot deletion and diagnostics."""
import ast
import asyncio
import json
import os
import time
import unittest
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


SOURCE = Path(__file__).resolve().parents[1] / "cogs/commands/antispamplus.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))


class FakeHTTPException(Exception):
    def __init__(self, status=None, message=""):
        super().__init__(message)
        self.status = status


class FakeNotFound(FakeHTTPException):
    pass


class FakeForbidden(FakeHTTPException):
    pass


class FakeCog:
    @staticmethod
    def listener():
        return lambda function: function


def _load_namespace():
    names = {"CONFIG_DEFAULTS", "_retry_after", "_doc_to_config", "AntiSpamPlus"}
    nodes = [
        node for node in TREE.body
        if (getattr(node, "name", "") in names and isinstance(node, (ast.FunctionDef, ast.ClassDef)))
        or (
            isinstance(node, ast.Assign)
            and any(getattr(target, "id", "") == "CONFIG_DEFAULTS" for target in node.targets)
        )
    ]
    namespace = {
        "discord": SimpleNamespace(
            NotFound=FakeNotFound, Forbidden=FakeForbidden, HTTPException=FakeHTTPException,
        ),
        "commands": SimpleNamespace(Cog=FakeCog),
        "aiosqlite": SimpleNamespace(connect=None),
        "asyncio": asyncio,
        "json": json,
        "os": os,
        "time": time,
        "defaultdict": defaultdict,
        "deque": deque,
        "timedelta": timedelta,
        "MongoManager": object,
        "has_valid_mongo_uri": lambda uri: bool(uri),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


NAMESPACE = _load_namespace()


class FakeLoop:
    def create_task(self, coroutine):
        coroutine.close()
        return None


class FakeBot:
    def __init__(self, user_id=1531557678290178138):
        self.loop = FakeLoop()
        self.mongo = None
        self.user = SimpleNamespace(id=user_id)


class FakeAuthor:
    def __init__(self, user_id, bot=True):
        self.id = user_id
        self.bot = bot


class FakeChannel:
    def __init__(self, channel_id, manage_messages=True):
        self.id = channel_id
        self.name = f"channel-{channel_id}"
        self.manage_messages = manage_messages

    def permissions_for(self, member):
        return SimpleNamespace(manage_messages=self.manage_messages)


class FakeGuild:
    def __init__(self, guild_id, bot_id):
        self.id = guild_id
        self.me = SimpleNamespace(id=bot_id)


class FakeMessage:
    def __init__(self, guild, channel, author, message_id=777, error=None):
        self.guild = guild
        self.channel = channel
        self.author = author
        self.id = message_id
        self.error = error
        self.delete_calls = 0

    async def delete(self):
        self.delete_calls += 1
        if self.error is not None:
            raise self.error


class AntiSpamPlusTests(unittest.IsolatedAsyncioTestCase):
    def make_cog(self, **overrides):
        cog = NAMESPACE["AntiSpamPlus"](FakeBot())
        config = {
            "delete_messages": True,
            "delete_delay": 0,
            "target_users": [],
            "excluded_channels": [],
            "target_channels": [],
            "blocked_commands": [],
        }
        config.update(overrides)

        async def get_runtime_config(guild_id):
            return config

        cog.get_runtime_config = get_runtime_config
        return cog

    async def test_deletes_targeted_other_bot_message(self):
        cog = self.make_cog(target_users=["555"])
        guild = FakeGuild(1, cog.bot.user.id)
        channel = FakeChannel(10)
        message = FakeMessage(guild, channel, FakeAuthor(555, bot=True))
        await cog.on_message(message)
        self.assertEqual(message.delete_calls, 1)
        events = cog.diagnostics(guild_id=1)["events"]
        self.assertEqual(events[-1]["outcome"], "deleted")
        self.assertTrue(events[-1]["author_is_bot"])

    async def test_deletes_own_targeted_message(self):
        cog = NAMESPACE["AntiSpamPlus"](FakeBot())
        config = {"delete_messages": True, "delete_delay": 0,
                  "target_users": [str(cog.bot.user.id)],
                  "excluded_channels": [], "target_channels": [],
                  "blocked_commands": []}

        async def get_runtime_config(guild_id):
            return config

        cog.get_runtime_config = get_runtime_config
        guild = FakeGuild(1, cog.bot.user.id)
        message = FakeMessage(guild, FakeChannel(10), FakeAuthor(cog.bot.user.id, bot=True))
        await cog.on_message(message)
        self.assertEqual(message.delete_calls, 1)
        self.assertEqual(cog.diagnostics(guild_id=1)["events"][-1]["outcome"], "deleted")

    async def test_attempts_delete_even_when_cached_permission_is_false(self):
        cog = self.make_cog(target_users=["555"])
        guild = FakeGuild(1, cog.bot.user.id)
        channel = FakeChannel(10, manage_messages=False)
        message = FakeMessage(guild, channel, FakeAuthor(555, bot=True))
        await cog.on_message(message)
        self.assertEqual(message.delete_calls, 1)

    async def test_forbidden_delete_is_recorded(self):
        cog = self.make_cog(target_users=["555"])
        guild = FakeGuild(1, cog.bot.user.id)
        channel = FakeChannel(10, manage_messages=False)
        message = FakeMessage(
            guild, channel, FakeAuthor(555, bot=True),
            error=FakeForbidden(403, "Missing Permissions"),
        )
        await cog.on_message(message)
        event = cog.diagnostics(guild_id=1)["events"][-1]
        self.assertEqual(event["outcome"], "forbidden")
        self.assertEqual(event["author_id"], "555")
        self.assertFalse(event["manage_messages"])
        self.assertIn("Forbidden", event["detail"])

    async def test_excluded_channel_is_recorded_for_targeted_bot(self):
        cog = self.make_cog(target_users=["555"], excluded_channels=["10"])
        guild = FakeGuild(1, cog.bot.user.id)
        message = FakeMessage(guild, FakeChannel(10), FakeAuthor(555, bot=True))
        await cog.on_message(message)
        self.assertEqual(message.delete_calls, 0)
        self.assertEqual(
            cog.diagnostics(guild_id=1)["events"][-1]["outcome"], "skipped_excluded"
        )

    async def test_non_target_bot_is_ignored(self):
        cog = self.make_cog(target_users=["555"])
        guild = FakeGuild(1, cog.bot.user.id)
        message = FakeMessage(guild, FakeChannel(10), FakeAuthor(999, bot=True))
        await cog.on_message(message)
        self.assertEqual(message.delete_calls, 0)
        self.assertEqual(cog.diagnostics(guild_id=1)["events"], [])


class ConfigCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_target_and_excluded_channel_changes_invalidate_cache(self):
        cog = NAMESPACE["AntiSpamPlus"](FakeBot())
        cog._mirror_into = AsyncMock()
        cog._mirror_out = AsyncMock()

        class FakeCollection:
            def __init__(self):
                self.updates = []

            async def update_one(self, *args, **kwargs):
                self.updates.append((args, kwargs))

            async def find_one(self, *args, **kwargs):
                return {"_id": "1", "target_users": ["42"], "excluded_channels": ["99"]}

        collection = FakeCollection()
        cog.bot.mongo = SimpleNamespace(antispamplus_config=collection)

        for label, mutate in (
            ("add_target", lambda: cog.add_target_user(1, 42)),
            ("remove_target", lambda: cog.remove_target_user(1, 42)),
            ("add_excluded", lambda: cog.add_excluded_channel(1, 99)),
            ("remove_excluded", lambda: cog.remove_excluded_channel(1, 99)),
            ("add_target_channel", lambda: cog.add_target_channel(1, 100)),
            ("remove_target_channel", lambda: cog.remove_target_channel(1, 100)),
        ):
            cog.config_cache[1] = (time.monotonic(), {"delete_messages": True})
            await mutate()
            self.assertNotIn(1, cog.config_cache, label)
            self.assertNotIn("1", cog.config_cache, label)


if __name__ == "__main__":
    unittest.main()
