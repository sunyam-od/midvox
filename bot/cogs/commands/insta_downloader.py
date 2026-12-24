"""
Media Downloader — when an Instagram link or a YouTube Short is posted in
a configured channel, download the media and repost it to Discord so it
plays inline. Instagram embeds don't render in Discord, hence the bot.

Storage mirrors the AntiSpamPlus pattern: SQLite is always written (a
crash/restart-safe mirror), MongoDB is the durable store when reachable.
"""

import discord
from discord.ext import commands
import aiosqlite
import asyncio
import os
import socket
import time
import tempfile
import urllib.parse
from functools import partial
from cobalt_client import CobaltClient
from hosted_downloads import HostedDownloads
from instagram_api import (
    download as download_instagram_api,
    last_error as instagram_api_last_error,
)
from instagram_embed import (
    download as download_instagram_embed,
    last_error as instagram_embed_last_error,
)
from media_cookies import (
    instagram_cookie_file,
    instagram_cookie_header,
    instagram_credentials,
    youtube_cookie_file,
    youtube_cookie_status,
)
from media_quality import (
    DEFAULT_UPLOAD_LIMIT_BYTES,
    compress_to_budget,
    container_memory_mb,
    download_fitting_video,
    download_youtube_video,
    is_valid_video,
    source_cap,
    upload_budget,
)

from media_links import short_media_link
from utils.plans import (
    PlanLimitError,
    normalize_plan_id,
    plan_limits,
    quota_remaining,
    today_key,
    usage_id,
)

CONFIG_DEFAULTS = {
    "enabled": False,
    "delete_original": True,
}

# Discord's upload limit varies by plan/server. Leave this unset to use each
# guild's actual filesize limit; set DISCORD_UPLOAD_LIMIT only to impose a
# lower hard ceiling on every server.
_UPLOAD_LIMIT_ENV = (os.getenv("DISCORD_UPLOAD_LIMIT") or "").strip()
UPLOAD_LIMIT_BYTES = int(_UPLOAD_LIMIT_ENV) if _UPLOAD_LIMIT_ENV else None


def _env_seconds(name, default):
    try:
        return max(1.0, float(os.getenv(name, default)))
    except (TypeError, ValueError):
        return float(default)


def _env_flag(name):
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


_WARP_PROXY_FILE = "/tmp/midvox-warp-proxy.txt"


def _warp_proxy_url():
    """Return the live WARP proxy, or ``""`` when the tunnel is not usable.

    ``start.sh`` supervises WARP and rewrites the state file when it recovers,
    so the environment variable captured at boot can be stale. A one-second TCP
    probe also stops a dead listener from costing a full yt-dlp socket timeout
    on every download.
    """
    if _env_flag("YTDLP_DISABLE_WARP"):
        return ""
    candidates = []
    try:
        # The supervisor touches this file after every successful health check.
        # A stale file means the supervisor itself is gone, so ignore it.
        if time.time() - os.stat(_WARP_PROXY_FILE).st_mtime <= 90:
            file_proxy = open(_WARP_PROXY_FILE, encoding="utf-8").read().strip()
            if file_proxy:
                candidates.append(file_proxy)
    except OSError:
        pass
    env_proxy = (os.getenv("COBALT_PROXY_URL") or "").strip()
    if env_proxy:
        candidates.append(env_proxy)

    for proxy in dict.fromkeys(candidates):
        try:
            parsed = urllib.parse.urlsplit(proxy)
            host = parsed.hostname or ""
            port = parsed.port or 80
        except ValueError:
            continue
        if not host:
            continue
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return proxy
        except OSError:
            continue
    return ""


def _browser_user_agent():
    """Use the same Chrome fingerprint as the login browser and PoToken server."""
    return (
        os.getenv("MIDVOX_BROWSER_USER_AGENT")
        or os.getenv("DISCORD_USER_AGENT")
        or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
    ).strip()


_JS_RUNTIME = None


def _js_runtime():
    """Return yt-dlp's ``js_runtimes`` for Node, using an absolute path.

    YouTube hides every real format from a signed-in request unless yt-dlp can
    run its JavaScript challenge solver, and that solver needs roughly 250 MB
    (measured: Node aborts against the 128 MB cap, QuickJS peaks around 257 MB).
    A 512 MB instance cannot host it next to the bot, so signed-in YouTube
    attempts are skipped there and the anonymous route is used instead. This
    helper still resolves Node for larger instances and for anonymous clients
    that may need it.
    """
    global _JS_RUNTIME
    if _JS_RUNTIME is not None:
        return _JS_RUNTIME

    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        for candidate in ("/usr/local/bin/node", "/usr/bin/node"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                node = candidate
                break

    config = {}
    if node:
        try:
            version = subprocess.run(
                [node, "--version"], capture_output=True, text=True, timeout=8,
            ).stdout.strip()
        except Exception as error:
            print(
                f"[InstaDL] yt-dlp JS runtime node failed to run: "
                f"{type(error).__name__}"
            )
            node = None
        else:
            config = {"node": {"path": node}}
            print(f"[InstaDL] yt-dlp JS runtime: node={node} version={version}")
    if not config:
        print(
            "[InstaDL] yt-dlp JS runtime: node unavailable; signed-in "
            "downloads may only expose storyboards"
        )
    _JS_RUNTIME = config
    return config


def _trim_process_memory():
    """Give freed download buffers back to the OS.

    yt-dlp allocates large buffers during extraction. glibc keeps the freed
    pages in its arenas, so the bot's RSS stays high even after Python no
    longer needs them. On a 512 MB container that idle memory is the
    difference between finishing a download and being OOM-killed.
    """
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


# Instagram downloads are bounded per route so a single rate-limited fallback
# cannot hold the "Downloading…" status open for minutes. The routes share one
# overall deadline and the fast public embed page runs before local Cobalt.
# YouTube keeps its longer budget because yt-dlp may need to mint a fresh PoToken.
INSTAGRAM_API_SECONDS = _env_seconds("INSTAGRAM_API_TIMEOUT", 20)
INSTAGRAM_EMBED_SECONDS = _env_seconds("INSTAGRAM_EMBED_TIMEOUT", 18)
INSTAGRAM_COBALT_SECONDS = _env_seconds("INSTAGRAM_COBALT_TIMEOUT", 15)
INSTAGRAM_HOSTED_SECONDS = _env_seconds("INSTAGRAM_HOSTED_TIMEOUT", 20)
INSTAGRAM_YTDLP_SECONDS = _env_seconds("INSTAGRAM_YTDLP_TIMEOUT", 30)
INSTAGRAM_TOTAL_SECONDS = _env_seconds("INSTAGRAM_DOWNLOAD_TIMEOUT", 75)

# A single hung yt-dlp/WARP call used to hold the shared download lock until the
# process restarted, which looked like "downloads work once and then stop".
DOWNLOAD_LOCK_SECONDS = _env_seconds("MEDIA_DOWNLOAD_LOCK_TIMEOUT", 300)
UPLOAD_ATTEMPTS = 3


def _retry_after(error, default=5.0):
    """Seconds Discord asked us to wait, capped so one upload cannot hang."""
    retry = getattr(error, "retry_after", None)
    if retry is None:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None) or {}
        for key in ("Retry-After", "X-RateLimit-Reset-After"):
            try:
                retry = float(headers.get(key))
                break
            except (TypeError, ValueError):
                continue
    try:
        return min(max(0.5, float(retry)), 600.0)
    except (TypeError, ValueError):
        return default


class InstaDownloader(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._download_lock = asyncio.Lock()
        self._active_status_id = None
        self._hosted_downloads = HostedDownloads()
        self._failed_downloads = set()
        self._pending_downloads = set()
        self._handled_messages = set()
        self._recent_posts = {}
        self._duplicate_window = 120
        self._last_cobalt_error = None
        self._last_failure_reason = ""
        self._last_attempt_log = []
        self._last_download_info = {}
        self._pending_lock_wait_seconds = 0.0
        self._status_label = "Downloading"
        # Commercial quota cache. Plan lookups are cheap (one document per
        # guild) but the download listener runs on every media link, so keep a
        # short cache and update it in memory after each counted download.
        self._plan_cache = {}
        self._plan_notice_at = {}

    @property
    def mongo(self):
        return getattr(self.bot, "mongo", None)

    async def _ensure_mongo(self):
        """Lazy-connect Mongo on demand so reads never fall back to an
        empty SQLite mirror right after a redeploy."""
        if self.mongo:
            return True
        from utils.mongo import has_valid_mongo_uri
        mongo_uri = os.getenv("MONGO_URI")
        if not has_valid_mongo_uri(mongo_uri):
            return False
        try:
            from utils.mongo import MongoManager
            mongo = MongoManager()
            await mongo.connect(mongo_uri, server_selection_timeout=5000)
            self.bot.mongo = mongo
            print("\033[32m◈ MongoDB: Connected (lazy, InstaDL)\033[0m")
            return True
        except Exception as e:
            print(f"\033[33m◈ MongoDB: lazy connect failed (InstaDL) — {e}\033[0m")
            return False

    # ── SQLite mirror ──────────────────────────────────────────────────

    def _billing_url(self):
        base = (
            os.getenv("NEXTAUTH_URL")
            or os.getenv("PROJECT_URL")
            or os.getenv("RENDER_EXTERNAL_URL")
            or ""
        ).strip().rstrip("/")
        return f"{base}/dashboard/billing" if base else "the dashboard"

    async def _plan_snapshot(self, guild_id):
        """Return the guild plan plus today's counter, cached for 60 seconds."""
        now = time.monotonic()
        cached = self._plan_cache.get(guild_id)
        if cached and cached["expires"] > now:
            return cached

        plan_id = "free"
        downloads = 0
        if self.mongo:
            try:
                doc = await self.mongo.guild_plans.find_one({"_id": str(guild_id)})
                plan_id = normalize_plan_id((doc or {}).get("plan"))
                usage = await self.mongo.plan_usage.find_one(
                    {"_id": usage_id(guild_id)}
                )
                downloads = int((usage or {}).get("downloads") or 0)
            except Exception as error:
                print(f"[InstaDL] plan lookup failed for {guild_id}: {error}")

        snapshot = {
            "plan": plan_id,
            "limits": plan_limits(plan_id),
            "downloads": downloads,
            "expires": now + 60,
        }
        self._plan_cache[guild_id] = snapshot
        return snapshot

    async def _consume_download(self, guild_id):
        """Count one download against the guild's daily quota.

        Counting happens before extraction so a flood of failing links cannot
        bypass the free limit. MongoDB failures fail open: a billing outage must
        never stop downloads.
        """
        snapshot = await self._plan_snapshot(guild_id)
        limit = int(snapshot["limits"]["downloads_per_day"])
        if limit > 0 and snapshot["downloads"] >= limit:
            return False, snapshot

        snapshot["downloads"] += 1
        if self.mongo:
            try:
                await self.mongo.plan_usage.update_one(
                    {"_id": usage_id(guild_id)},
                    {
                        "$inc": {"downloads": 1},
                        "$setOnInsert": {
                            "guild_id": int(guild_id),
                            "date": today_key(),
                            "sources": {},
                        },
                    },
                    upsert=True,
                )
            except Exception as error:
                print(f"[InstaDL] usage counter failed for {guild_id}: {error}")
        return True, snapshot

    async def _send_plan_limit(self, message, snapshot):
        """Tell the channel once per hour that the free quota is exhausted."""
        guild_id = message.guild.id
        now = time.monotonic()
        if now - self._plan_notice_at.get(guild_id, 0.0) < 3600:
            return
        self._plan_notice_at[guild_id] = now

        limit = int(snapshot["limits"]["downloads_per_day"])
        remaining = quota_remaining(snapshot["plan"], snapshot["downloads"])
        text = (
            f"**Daily download limit reached** — this server has used "
            f"**{snapshot['downloads']}/{limit}** downloads today"
            + ("" if remaining is None else f" ({remaining} left)")
            + ".\n"
            f"Pro raises the limit to **750 downloads per day** and unlocks "
            f"up to 10 channels. Upgrade or ask a server manager to review the "
            f"plan: {self._billing_url()}"
        )
        try:
            await self._send_status(message.channel, text, reference=None, auto_delete=45)
        except Exception:
            pass

    # ── SQLite mirror ──────────────────────────────────────────────────

    def _sqlite_conn(self):
        os.makedirs("db", exist_ok=True)
        return aiosqlite.connect("db/instadl.db")

    async def _ensure_tables(self, db):
        tables = [
            """CREATE TABLE IF NOT EXISTS config (
                guild_id INTEGER PRIMARY KEY,
                enabled INTEGER DEFAULT 0,
                delete_original INTEGER DEFAULT 0
            )""",
            """CREATE TABLE IF NOT EXISTS channels (
                guild_id INTEGER, channel_id INTEGER, PRIMARY KEY (guild_id, channel_id)
            )""",
        ]
        for t in tables:
            await db.execute(t)
        await db.commit()

    async def _sqlite_get_config(self, guild_id):
        async with self._sqlite_conn() as db:
            await self._ensure_tables(db)
            cursor = await db.execute(
                "SELECT enabled, delete_original FROM config WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cursor.fetchone()
            if not row:
                await db.execute(
                    "INSERT INTO config (guild_id, delete_original) VALUES (?, 1)",
                    (guild_id,),
                )
                await db.commit()
                row = (0, 1)
            elif row[0] and not row[1]:
                # Older installs defaulted to keeping the link. Migrate an
                # enabled downloader to the current always-clean behavior.
                await db.execute(
                    "UPDATE config SET delete_original = 1 WHERE guild_id = ?",
                    (guild_id,),
                )
                await db.commit()
                row = (row[0], 1)
            cursor = await db.execute(
                "SELECT channel_id FROM channels WHERE guild_id = ?", (guild_id,)
            )
            channels = [r[0] for r in await cursor.fetchall()]
            return {
                "guild_id": guild_id,
                "enabled": bool(row[0]),
                "delete_original": bool(row[1]),
                "channels": [str(c) for c in channels],
            }

    # ── Mongo (durable) ────────────────────────────────────────────────

    def _default_doc(self, guild_id):
        return {
            "_id": str(guild_id),
            "guild_id": guild_id,
            **CONFIG_DEFAULTS,
            "channels": [],
        }

    async def _flush_to_mongo(self, guild_id, sqlite_cfg):
        """Push the SQLite mirror state into Mongo (lazy flush on read)."""
        if not self.mongo:
            return
        try:
            doc = self._default_doc(guild_id)
            doc.update(sqlite_cfg)
            doc["guild_id"] = int(guild_id)
            doc["_id"] = str(guild_id)
            doc.pop("_doc_id", None)
            await self.mongo.instadl_config.replace_one(
                {"_id": str(guild_id)}, doc, upsert=True
            )
        except Exception as e:
            print(f"[InstaDL] Mongo flush failed for {guild_id}: {e}")

    async def _mongo_get(self, guild_id):
        if not self.mongo:
            return None
        try:
            return await self.mongo.instadl_config.find_one({"_id": str(guild_id)})
        except Exception as e:
            print(f"[InstaDL] Mongo read failed: {e}")
            return None

    # ── Public API (used by bot/api routes) ────────────────────────────

    async def get_config(self, guild_id):
        await self._ensure_mongo()
        doc = await self._mongo_get(guild_id)
        if doc:
            if doc.get("enabled") and not doc.get("delete_original", False):
                try:
                    await self.mongo.instadl_config.update_one(
                        {"_id": str(guild_id)}, {"$set": {"delete_original": True}}
                    )
                    doc["delete_original"] = True
                except Exception as e:
                    print(f"[InstaDL] delete-original migration failed: {e}")
            return {
                "guild_id": guild_id,
                "enabled": bool(doc.get("enabled", False)),
                "delete_original": bool(doc.get("delete_original", False)),
                "channels": [str(c) for c in doc.get("channels", [])],
            }
        cfg = await self._sqlite_get_config(guild_id)
        # Lazy flush: if Mongo is reachable but the doc is missing, push
        # the mirror state so nothing saved during an outage is lost.
        if self.mongo and (cfg["enabled"] or cfg["channels"] or cfg["delete_original"]):
            await self._flush_to_mongo(guild_id, cfg)
        return cfg

    async def update_config(self, guild_id, data):
        async with self._sqlite_conn() as db:
            await self._ensure_tables(db)
            row = await (await db.execute(
                "SELECT enabled, delete_original FROM config WHERE guild_id = ?",
                (guild_id,),
            )).fetchone()
            enabled = row[0] if row else 0
            delete_original = row[1] if row else 0
            if "enabled" in data:
                enabled = 1 if data["enabled"] else 0
                if enabled and "delete_original" not in data:
                    delete_original = 1
            if "delete_original" in data:
                delete_original = 1 if data["delete_original"] else 0
            await db.execute(
                """INSERT OR REPLACE INTO config (guild_id, enabled, delete_original)
                   VALUES (?, ?, ?)""",
                (guild_id, enabled, delete_original),
            )
            await db.commit()

        await self._ensure_mongo()
        if self.mongo:
            doc = await self._mongo_get(guild_id)
            if doc:
                doc["enabled"] = bool(enabled)
                doc["delete_original"] = bool(delete_original)
                try:
                    await self.mongo.instadl_config.replace_one(
                        {"_id": str(guild_id)}, doc, upsert=True
                    )
                except Exception as e:
                    print(f"[InstaDL] Mongo update failed (mirror kept): {e}")
            else:
                await self._flush_to_mongo(guild_id, await self._sqlite_get_config(guild_id))
        return await self.get_config(guild_id)

    async def add_channel(self, guild_id, channel_id):
        await self._ensure_mongo()
        current = await self.get_config(guild_id)
        snapshot = await self._plan_snapshot(guild_id)
        limit = int(snapshot["limits"]["channels"])
        channels = current.get("channels") or []
        if (
            limit > 0
            and str(channel_id) not in channels
            and len(channels) >= limit
        ):
            raise PlanLimitError(
                f"The {snapshot['plan'].capitalize()} plan allows {limit} download "
                "channel(s). Upgrade the server plan to add more."
            )
        try:
            async with self._sqlite_conn() as db:
                await self._ensure_tables(db)
                await db.execute(
                    "INSERT OR IGNORE INTO channels (guild_id, channel_id) VALUES (?, ?)",
                    (guild_id, channel_id),
                )
                await db.commit()
        except Exception as e:
            print(f"[InstaDL] SQLite mirror write failed: {e}")
        await self._ensure_mongo()
        if self.mongo:
            try:
                await self.mongo.instadl_config.update_one(
                    {"_id": str(guild_id)},
                    {"$addToSet": {"channels": str(channel_id)}},
                    upsert=True,
                )
            except Exception as e:
                print(f"[InstaDL] Mongo channel add failed (mirror kept): {e}")
        return await self.get_config(guild_id)

    async def remove_channel(self, guild_id, channel_id):
        try:
            async with self._sqlite_conn() as db:
                await self._ensure_tables(db)
                await db.execute(
                    "DELETE FROM channels WHERE guild_id = ? AND channel_id = ?",
                    (guild_id, channel_id),
                )
                await db.commit()
        except Exception as e:
            print(f"[InstaDL] SQLite mirror delete failed: {e}")
        await self._ensure_mongo()
        if self.mongo:
            try:
                await self.mongo.instadl_config.update_one(
                    {"_id": str(guild_id)},
                    {"$pull": {"channels": str(channel_id)}},
                )
            except Exception as e:
                print(f"[InstaDL] Mongo channel remove failed (mirror kept): {e}")
        return await self.get_config(guild_id)

    # ── Downloader ─────────────────────────────────────────────────────

    async def _auto_delete(self, msg, delay=60):
        """Delete a bot status message after `delay` seconds (media posts
        are never auto-deleted — only status/error messages use this)."""

        async def _delete_later():
            try:
                await asyncio.sleep(delay)
                await msg.delete()
            except Exception:
                pass

        try:
            asyncio.get_running_loop().create_task(_delete_later())
        except Exception:
            pass

    async def _send_status(self, channel, text, reference=None, auto_delete=60):
        try:
            msg = await channel.send(text, reference=reference)
        except Exception:
            try:
                msg = await channel.send(text)
            except Exception:
                return None
        if auto_delete:
            await self._auto_delete(msg, auto_delete)
        return msg

    @commands.Cog.listener()
    async def on_message(self, message):
        try:
            if message.author.bot or not message.guild:
                return
            if not isinstance(message.channel, discord.TextChannel):
                return

            config = await self.get_config(message.guild.id)
            if not config.get("enabled"):
                return
            if str(message.channel.id) not in config.get("channels", []):
                return

            content = message.content or ""
            media = short_media_link(content)
            if not media:
                return
            source, url, media_id = media

            # Discord can redeliver MESSAGE_CREATE after a gateway resume, and
            # a rolling deploy briefly runs two bot containers. Remember the
            # message ID so one link is not downloaded twice by this process.
            if message.id in self._handled_messages:
                return
            self._handled_messages.add(message.id)
            if len(self._handled_messages) > 4096:
                self._handled_messages.clear()

            print(f"[InstaDL] downloading {source} url {url} for guild {message.guild.id}")
            await self._download_and_send(message, url, config, source)
        except Exception as e:
            print(f"[InstaDL] on_message error: {e}")

    @commands.Cog.listener(name="on_message")
    async def _cleanup_bot_messages(self, message):
        """Auto-delete the bot's own status/error messages in configured
        channels. Media posts (videos/images) are never deleted."""
        try:
            if message.author.id != self.bot.user.id:
                return
            if not message.guild or not isinstance(message.channel, discord.TextChannel):
                return
            config = await self.get_config(message.guild.id)
            if not config.get("enabled"):
                return
            if str(message.channel.id) not in config.get("channels", []):
                return
            if message.attachments or (message.embeds and not message.content):
                return
            if self._active_status_id == message.id:
                return

            await asyncio.sleep(20)

            async def _delete_later():
                try:
                    await message.delete()
                except Exception:
                    pass

            asyncio.get_running_loop().create_task(_delete_later())
        except Exception as e:
            print(f"[InstaDL] cleanup error: {e}")

    def _cobalt_download(self, url, upload_limit=None, source="youtube", deadline_seconds=None):
        """Download through the bundled Cobalt instance.

        Cobalt extracts and proxies the media, so the bot never has to follow
        a googlevideo/Instagram redirect signed for a different egress IP.
        """
        if _env_flag("COBALT_DISABLED"):
            return None
        upload_limit = upload_limit or DEFAULT_UPLOAD_LIMIT_BYTES
        base_url = os.getenv(
            "COBALT_API_URL", "http://127.0.0.1:9000"
        ).strip().rstrip("/")
        options = {}
        if source == "instagram":
            # Instagram's extractor answers (or fails) quickly. Do not spend
            # the YouTube budget cycling qualities when the API/embed routes
            # can answer instead.
            seconds = INSTAGRAM_COBALT_SECONDS
            if deadline_seconds is not None:
                seconds = max(1.0, min(seconds, float(deadline_seconds)))
            options = {
                "deadline_seconds": seconds,
                "request_timeout": min(10.0, seconds),
            }
        client = CobaltClient(base_url, os.getenv("COBALT_API_KEY", ""), **options)
        path = client.download(url, upload_limit, source=source)
        if not path:
            self._last_cobalt_error = client.last_error
        return path

    def _hosted_download(self, url, upload_limit, source, deadline=None):
        try:
            return self._hosted_downloads.download(
                url, upload_limit, source=source, deadline=deadline
            )
        except Exception as error:
            print(f"[InstaDL] hosted download failed: {type(error).__name__}")
            return None

    def _ytdlp_download(
        self, url, upload_limit, source, budget=None, debug=False,
        extract_only=False, clients=None, use_cookies=None,
    ):
        """Download with yt-dlp, using owner cookies when they are worth trying."""
        try:
            import yt_dlp
        except ImportError:
            return None, "Media Downloader is missing the `yt-dlp` dependency."

        low_memory = _env_flag("MIDVOX_LOW_MEMORY")

        # The pinned provider plugin defaults to a 20-second token request.
        # A cold BotGuard mint can take longer on Railway, so allow it to wait
        # for the same local session server Cobalt uses.
        try:
            from yt_dlp_plugins.extractor.getpot_bgutil import BgUtilPTPBase
            BgUtilPTPBase._GETPOT_TIMEOUT = max(BgUtilPTPBase._GETPOT_TIMEOUT, 60.0)
        except Exception:
            pass

        base = {
            "outtmpl": os.path.join(
                tempfile.gettempdir(),
                f"midvox_{int(time.time() * 1000)}_%(id)s.%(ext)s",
            ),
            "format": "b",
            "format_sort": [
                "res", "fps", "vcodec:h264", "vcodec:vp9", "vcodec:av01",
            ],
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "max_filesize": upload_limit,
            "overwrites": True,
            "socket_timeout": 40,
            "retries": 5,
            "fragment_retries": 5,
            "extractor_retries": 3,
            "file_access_retries": 3,
            "concurrent_fragment_downloads": 4,
            "geo_bypass": True,
            # Node ships with the production image. yt-dlp only enables Deno
            # by default, and YouTube's clients need the JavaScript challenge
            # solver for n-sig/sig. Use an absolute path so the bot process
            # does not depend on its inherited PATH.
            "js_runtimes": _js_runtime(),
            "http_headers": {
                "User-Agent": _browser_user_agent(),
                "Accept-Language": "en-US,en;q=0.9",
            },
        }

        attempts = []
        seen = set()

        def add(label, options):
            key = tuple(sorted((name, str(value)) for name, value in options.items()))
            if key not in seen:
                seen.add(key)
                attempts.append((label, options))

        # Anonymous Instagram and YouTube traffic from Render's datacenter IP
        # is usually rejected, so a live WARP tunnel is tried first. It is
        # skipped entirely when the supervisor says it is unhealthy, and the
        # host's own IP plus any YTDLP_PROXY fallbacks remain available.
        def _proxy_list(value):
            return [entry.strip() for entry in (value or "").split(",") if entry.strip()]

        egresses = []
        warp_proxy = _warp_proxy_url()
        if warp_proxy:
            egresses.append(("warp", {"proxy": warp_proxy}))
        egresses.append(("direct", {}))
        for index, proxy in enumerate(_proxy_list(
            os.getenv("YTDLP_PROXY") or os.getenv("MEDIA_PROXY_URL")
        )):
            egresses.append((f"proxy{index + 1}", {"proxy": proxy}))
        if source == "instagram":
            # The saved session is validated from the direct egress and works
            # there; a WARP exit can be rate-limited or stall Instagram's API
            # for tens of seconds. Try the container's direct route first and
            # keep WARP as the fallback.
            egress_order = {"direct": 0, "warp": 1}
            egresses.sort(key=lambda item: egress_order.get(item[0], 2))

        if source == "youtube":
            # A signed-in YouTube request needs yt-dlp's JavaScript challenge
            # solver, which needs roughly 250 MB. A 512 MB instance cannot host
            # it next to the bot, and a larger Node heap made the container get
            # OOM-killed, so skip the login there and use the anonymous route
            # (direct is bot-checked, WARP serves formats). Set
            # YTDLP_YOUTUBE_COOKIES=1 to force it on a bigger instance.
            if use_cookies is None:
                use_cookies = not low_memory or _env_flag("YTDLP_YOUTUBE_COOKIES")
                if low_memory and not use_cookies:
                    cookie_state = youtube_cookie_status()
                    if cookie_state["present"]:
                        print(
                            "[InstaDL] YouTube cookies disabled in low-memory mode "
                            f"(available source={cookie_state['source']}); set "
                            "YTDLP_YOUTUBE_COOKIES=1 to force them on a larger instance"
                        )
                    else:
                        print(
                            "[InstaDL] YouTube cookies disabled: the JS challenge "
                            "solver exceeds this instance's memory headroom"
                        )
            cookie_file = youtube_cookie_file() if use_cookies else None
            if use_cookies:
                cookie_state = youtube_cookie_status()
                if cookie_file:
                    print(
                        "[InstaDL] YouTube cookies enabled "
                        f"source={cookie_state['source']} "
                        f"count={cookie_state['cookies']}"
                    )
                else:
                    print(
                        "[InstaDL] YouTube cookies enabled but no saved or "
                        "configured cookies were found"
                    )

            # Portrait Shorts report height as the long edge (1080x1920 =>
            # height 1920), so a numeric height cap removes every format and
            # yt-dlp answers "Requested format is not available". Prefer ~720p
            # with format_sort instead, then let max_filesize drop renditions
            # that cannot fit the upload budget.
            format_sort = (
                ["res:720", "fps", "vcodec:h264", "vcodec:vp9", "vcodec:av01"]
                if low_memory
                else ["res", "fps", "vcodec:h264", "vcodec:vp9", "vcodec:av01"]
            )
            # Prefer the 720p H.264/AAC DASH pair; format_sort already prefers
            # ~720p, and max_filesize drops renditions that cannot fit the
            # upload budget, so a missing or oversized 720p stream falls back to
            # the pre-muxed MP4 instead of failing.
            youtube_format = (
                "bv*[vcodec^=avc1]+ba[acodec^=mp4a]/"
                "b[ext=mp4]/"
                "bv*+ba/b"
            )
            max_size = upload_limit if low_memory else source_cap(upload_limit)

            pot_server = (
                os.getenv("YOUTUBE_POT_SERVER")
                or os.getenv("YOUTUBE_SESSION_SERVER")
                or "http://127.0.0.1:8081"
            ).strip().rstrip("/")

            def youtube_options(egress, clients, cookiefile=None):
                options = {
                    **base,
                    **egress,
                    "format": youtube_format,
                    "format_sort": format_sort,
                    "merge_output_format": "mp4",
                    "max_filesize": max_size,
                    "js_runtimes": js_config,
                    "extractor_args": {
                        # The bgutil provider supplies the GVS/player PoTokens
                        # that YouTube now requires from datacenter IPs.
                        "youtube": {"player_client": clients},
                        "youtubepot-bgutilhttp": {
                            "base_url": [pot_server],
                        },
                    },
                }
                if cookiefile:
                    options["cookiefile"] = cookiefile
                if egress.get("proxy"):
                    # WARP/HTTP proxies can keep a connection open after the
                    # tunnel dies. Bound the retry chain so one dead route
                    # cannot consume the whole download budget.
                    options.update({
                        "socket_timeout": 20,
                        "retries": 2,
                        "fragment_retries": 2,
                    })
                return options

            # A signed-in request needs Node's JS challenge solver or YouTube
            # returns storyboards only. The saved login is tried first because
            # it lets a datacenter IP through. On a datacenter IP the direct
            # route answers anonymous requests with "Sign in to confirm you're
            # not a bot", so the WARP exit is the first anonymous attempt; the
            # direct route and any configured proxies stay as fallbacks.
            cookie_clients = list(clients) if clients else ["web_safari"]
            anon_clients = list(clients) if clients else ["visionos", "android", "mweb"]
            js_config = _js_runtime()
            node_ready = bool(js_config)
            # Node cannot finish the challenge in this instance (it aborts
            # against the heap cap after ~25s), and yt-dlp then continues with
            # the same anonymous clients anyway. Skip the solver when no login
            # is used so a download does not pay that dead time first.
            if low_memory and cookie_file is None:
                js_config = {}
            if cookie_file and not node_ready:
                print(
                    "[InstaDL] YouTube cookies skipped: the JS challenge "
                    "runtime is unavailable, so signed-in clients would only "
                    "return storyboards",
                    flush=True,
                )
            direct_egress = next(
                (egress for name, egress in egresses if name == "direct"), {},
            )
            warp_egress = next(
                (egress for name, egress in egresses if name == "warp"), None,
            )
            proxy_egresses = [
                (name, egress) for name, egress in egresses
                if name.startswith("proxy")
            ]
            if cookie_file and node_ready:
                add(
                    "direct+cookies",
                    youtube_options(direct_egress, cookie_clients, cookie_file),
                )
                if warp_egress is not None:
                    add(
                        "warp+cookies",
                        youtube_options(warp_egress, cookie_clients, cookie_file),
                    )
                for name, egress in proxy_egresses:
                    add(
                        f"{name}+cookies",
                        youtube_options(egress, cookie_clients, cookie_file),
                    )
            if warp_egress is not None:
                add("warp", youtube_options(warp_egress, anon_clients))
            add("direct", youtube_options(direct_egress, anon_clients))
            for name, egress in proxy_egresses:
                add(name, youtube_options(egress, anon_clients))
        else:
            cookie_file = instagram_cookie_file()
            username, password = instagram_credentials()
            # Instagram extraction is lightweight compared with YouTube. Keep
            # a dead CDN or extractor request from spending minutes inside
            # yt-dlp's default retry ladder before another route is tried.
            instagram_base = {
                **base,
                "socket_timeout": 8,
                "retries": 0,
                "fragment_retries": 0,
                "extractor_retries": 0,
                "file_access_retries": 0,
            }
            for label, egress in egresses:
                direct = {**instagram_base, **egress}
                if cookie_file:
                    add(f"{label}+cookies", {**direct, "cookiefile": cookie_file})
                elif username:
                    add(f"{label}+login", {
                        **direct,
                        "username": username,
                        "password": password,
                    })
                add(label, dict(direct))

        last_error = None
        attempt_log = []
        self._last_attempt_log = attempt_log
        egress_failures = {}
        blocked_egress = set()
        if budget is not None:
            try:
                attempt_seconds = float(budget)
            except (TypeError, ValueError):
                attempt_seconds = 240.0
        else:
            try:
                attempt_seconds = float(os.getenv("YTDLP_SECONDS", "240"))
            except (TypeError, ValueError):
                attempt_seconds = 240.0
        min_budget = 30.0 if source == "youtube" else 1.0
        deadline = time.monotonic() + max(min_budget, attempt_seconds)
        auth_markers = (
            "sign in", "not a bot", "confirm you", "page needs to be reloaded",
            "login required", "cookies for the authentication",
        )
        # A timeout or reset usually means the whole egress is unusable, not
        # that one rendition is bad, so fail over instead of trying every
        # height on a dead route.
        transport_markers = (
            "timed out", "timeout", "connection reset", "connection aborted",
            "connection refused", "network is unreachable",
            "temporary failure in name resolution",
        )
        def egress_family(name):
            # "direct+cookies" and "direct" share one IP, so a rejected IP
            # must stop both variants instead of retrying the same dead route.
            return name.split("+", 1)[0]

        egress_order = list(dict.fromkeys(egress_family(l) for l, _ in attempts))
        last_label = ""
        for label, options in attempts:
            family = egress_family(label)
            if family in blocked_egress:
                continue
            last_label = label
            started = time.monotonic()
            if time.monotonic() >= deadline:
                if last_error is None:
                    last_error = (
                        f"yt-dlp exceeded the {int(attempt_seconds)}s download budget"
                    )
                break
            captured = []
            if debug:
                # yt-dlp's warnings explain why a client was skipped (missing
                # JS runtime, EJS version mismatch, PoToken failure). Keep only
                # the interesting lines so the probe response stays small.

                class _AttemptLogger:
                    def debug(self, message):
                        text = str(message).strip()
                        if text.startswith("[debug]"):
                            return
                        self._keep(text)

                    def info(self, message):
                        self._keep(str(message).strip())

                    def warning(self, message):
                        self._keep("WARNING " + str(message).strip())

                    def error(self, message):
                        self._keep("ERROR " + str(message).strip())

                    def _keep(self, text):
                        lowered = text.lower()
                        if not text or len(captured) >= 40:
                            return
                        if any(marker in lowered for marker in (
                            "ejs", "javascript", "runtime", "node", "pot",
                            "nsig", "n-sig", "signature", "challenge",
                            "skipping", "unable", "failed", "unsupported",
                        )):
                            captured.append(text[:300])

                options = {
                    **options,
                    "quiet": False,
                    "no_warnings": False,
                    "logger": _AttemptLogger(),
                }
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    if extract_only:
                        # A format listing is enough to tell whether a route
                        # can serve this video, and it costs seconds instead of
                        # a full download. Keep going so every route is shown.
                        info = ydl.extract_info(url, download=False) or {}
                        formats = info.get("formats") or []
                        video = [
                            item for item in formats
                            if item.get("vcodec") not in (None, "none")
                            and item.get("height")
                        ]
                        heights = sorted(
                            {item.get("height") for item in video}, reverse=True,
                        )
                        attempt_log.append(
                            f"{label} ({time.monotonic() - started:.0f}s): "
                            f"formats={len(formats)} video={len(video)} "
                            f"selected={info.get('format_id')} "
                            f"heights={heights[:5]}"
                        )
                        if debug and captured:
                            attempt_log.extend(
                                f"{label} log: {line}" for line in captured
                            )
                        continue
                    if source == "youtube":
                        path = download_youtube_video(
                            ydl, url, upload_limit, compress=not low_memory
                        )
                    else:
                        path = download_fitting_video(
                            ydl, url, upload_limit, compress=True
                        )
                if path and os.path.isfile(path) and is_valid_video(path):
                    print(f"[InstaDL] yt-dlp downloaded {source} via {label}")
                    return path, None
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                note = (
                    "yt-dlp returned no playable file "
                    "(format unavailable or over max_filesize)"
                )
                if last_error is None:
                    last_error = note
                attempt_log.append(
                    f"{label} ({time.monotonic() - started:.0f}s): {note}"
                )
                if debug and captured:
                    attempt_log.extend(
                        f"{label} log: {line}" for line in captured
                    )
            except Exception as error:
                last_error = error
                attempt_log.append(
                    f"{label} ({time.monotonic() - started:.0f}s): {error}"
                )
                if debug and captured:
                    attempt_log.extend(
                        f"{label} log: {line}" for line in captured
                    )
                print(f"[InstaDL] yt-dlp attempt failed via {label} for {url}: {error}")
                lowered = str(error).lower()
                if any(marker in lowered for marker in auth_markers + transport_markers):
                    egress_failures[family] = egress_failures.get(family, 0) + 1
                    # A login/IP block or a dead network path is not format
                    # specific: once both variants on one egress fail, move to
                    # the next egress instead of burning the whole budget.
                    needed = 2 if (source == "youtube" and cookie_file) else 1
                    if egress_failures[family] >= needed:
                        blocked_egress.add(family)
                        upcoming = [
                            name for name in egress_order
                            if name not in blocked_egress
                        ]
                        if upcoming:
                            print(
                                f"[InstaDL] {family} egress rejected; "
                                f"trying {upcoming[0]}"
                            )
                        else:
                            print(
                                f"[InstaDL] every egress ({', '.join(egress_order)}) "
                                "was rejected; refresh the login or set YTDLP_PROXY"
                            )
                else:
                    egress_failures[family] = 0

        if last_error:
            reason = "; ".join(attempt_log[-6:]) or str(last_error)
            return None, reason.strip()[:600] or type(last_error).__name__
        if attempt_log:
            return None, "; ".join(attempt_log[-6:])[:600]
        return None, None

    async def _download_and_send(self, message, url, config, source="instagram"):
        """Delete the source link first, then download and repost the media."""
        failure_key = f"{message.guild.id}:{source}:{url}"
        posted_at = self._recent_posts.get(failure_key)
        if posted_at and time.monotonic() - posted_at < self._duplicate_window:
            print(f"[InstaDL] ignoring duplicate {source} link (already posted)")
            return
        if failure_key in self._pending_downloads:
            print(f"[InstaDL] ignoring duplicate {source} link (already downloading)")
            if config.get("delete_original"):
                try:
                    await message.delete()
                except Exception:
                    pass
            return
        # Claim the media before the first await so a second event cannot start
        # another download while this one is still in flight.
        self._pending_downloads.add(failure_key)

        allowed, plan_snapshot = await self._consume_download(message.guild.id)
        if not allowed:
            self._pending_downloads.discard(failure_key)
            if config.get("delete_original"):
                try:
                    await message.delete()
                except Exception:
                    pass
            print(
                f"[InstaDL] free quota reached for guild {message.guild.id} "
                f"({plan_snapshot['downloads']} downloads today)"
            )
            await self._send_plan_limit(message, plan_snapshot)
            return

        self._status_label = "Downloading"
        status = await self._send_status(
            message.channel, "Downloading ⏳", reference=None, auto_delete=0
        )
        self._active_status_id = status.id if status else None
        animation = None
        if status:
            # Animate "Downloading . / .. / ..." until the download finishes.
            animation = asyncio.get_running_loop().create_task(
                self._animate_loading(status)
            )

        previously_failed = failure_key in self._failed_downloads
        if self.mongo and not previously_failed:
            try:
                previously_failed = bool(await self.mongo.media_download_failures.find_one({"_id": failure_key}))
            except Exception:
                previously_failed = True
        if config.get("delete_original") and not previously_failed:
            try:
                await message.delete()
            except Exception as e:
                print(f"[InstaDL] could not delete source message {message.id}: {e}")

        succeeded = False
        lock_wait_started = time.monotonic()
        try:
            # Serialize expensive extraction/encoding to bound peak memory.
            async with self._download_lock:
                self._pending_lock_wait_seconds = time.monotonic() - lock_wait_started
                try:
                    succeeded = bool(
                        await asyncio.wait_for(
                            self._download_and_send_inner(
                                message, url, config, source
                            ),
                            timeout=DOWNLOAD_LOCK_SECONDS,
                        )
                    )
                except asyncio.TimeoutError:
                    print(
                        f"[InstaDL] download for {url} exceeded "
                        f"{DOWNLOAD_LOCK_SECONDS}s; releasing the download lock",
                        flush=True,
                    )
                    raise
        except Exception as error:
            print(f"[InstaDL] download crashed for {url}: {type(error).__name__}")
            self._last_failure_reason = (
                f"crash={type(error).__name__}: {str(error)[:400]}"
            )
            info = getattr(self, "_last_download_info", None)
            if isinstance(info, dict) and info.get("status") == "running":
                info.update({
                    "status": "failed",
                    "error": type(error).__name__,
                    "seconds": round(
                        time.time() - float(info.get("started_at") or time.time()),
                        2,
                    ),
                })
            try:
                await self._send_status(
                    message.channel,
                    "Couldn't download that link right now. Try again shortly.",
                    reference=message,
                )
            except Exception:
                pass
        finally:
            info = getattr(self, "_last_download_info", None)
            if isinstance(info, dict) and info.get("status") == "running":
                info.update({
                    "status": "incomplete",
                    "seconds": round(
                        time.time() - float(info.get("started_at") or time.time()),
                        2,
                    ),
                })
            self._pending_downloads.discard(failure_key)
            if succeeded:
                self._failed_downloads.discard(failure_key)
                if len(self._recent_posts) >= 512:
                    cutoff = time.monotonic() - self._duplicate_window
                    self._recent_posts = {
                        key: stamp for key, stamp in self._recent_posts.items()
                        if stamp >= cutoff
                    }
                self._recent_posts[failure_key] = time.monotonic()
            else:
                if len(self._failed_downloads) >= 2048:
                    self._failed_downloads.pop()
                self._failed_downloads.add(failure_key)
            if self.mongo:
                try:
                    if succeeded:
                        await self.mongo.media_download_failures.delete_one({"_id": failure_key})
                    else:
                        await self.mongo.media_download_failures.update_one(
                            {"_id": failure_key},
                            {"$set": {
                                "failed": True,
                                "source": source,
                                "reason": (self._last_failure_reason or "")[:800],
                            }},
                            upsert=True,
                        )
                except Exception as error:
                    print(f"[InstaDL] could not persist download failure history: {error}")
            self._active_status_id = None
            if animation:
                animation.cancel()
            if status:
                try:
                    await status.delete()
                except Exception:
                    pass

    async def _animate_loading(self, status, interval=0.6):
        """Spin 'Downloading' through . → .. → ... while a download runs."""
        dots = ["", ".", "..", "..."]
        i = 0
        try:
            while True:
                await status.edit(content=f"{self._status_label} {dots[i]} ⏳")
                i = (i + 1) % len(dots)
                await asyncio.sleep(interval)
        except (discord.NotFound, discord.HTTPException):
            return
        except Exception:
            return

    async def _send_download_failure(self, message, source, ytdlp_error):
        cobalt_error = self._last_cobalt_error
        lowered = str(ytdlp_error or "").lower()
        ytdlp_needs_login = bool(ytdlp_error) and any(term in lowered for term in (
            "login", "sign in", "confirm you", "bot check", "cookies",
        ))
        if source == "instagram" and ytdlp_error and any(term in lowered for term in (
            "login", "rate-limit", "rate limit", "empty media response",
            "redirected", "checkpoint", "cookies",
        )):
            if instagram_cookie_header():
                text = (
                    "Instagram refused the download even with the saved "
                    "session. The session may have expired; sign in again "
                    "from the dashboard's Instagram login, or try again later."
                )
            else:
                text = (
                    "Instagram is blocking anonymous Reel downloads. Sign "
                    "in from Admin Panel → Instagram login (or add "
                    "`INSTAGRAM_COOKIES` in Railway Variables), then try "
                    "this link again."
                )
        elif ytdlp_needs_login:
            # A signed-in route only exists where the JS challenge solver fits.
            # On this instance the anonymous WARP tunnel is the route, so a
            # bot-check while it is down is not something the owner can fix by
            # connecting a session.
            cookie_state = youtube_cookie_status() if source == "youtube" else {}
            cookies_saved = bool(cookie_state.get("present"))
            cookies_enabled = (
                not _env_flag("MIDVOX_LOW_MEMORY")
                or _env_flag("YTDLP_YOUTUBE_COOKIES")
            )
            if source == "youtube" and cookies_saved and not cookies_enabled:
                text = (
                    "YouTube blocked the anonymous route, and the saved "
                    "cookies cannot run in low-memory mode. Set "
                    "`YTDLP_YOUTUBE_COOKIES=1` on an instance with enough RAM, "
                    "then try this link again."
                )
            elif source == "youtube" and cookies_saved:
                text = (
                    "YouTube refused the saved cookies. The session may have "
                    "expired; sign in again from Admin Panel → YouTube login, "
                    "then try this link again."
                )
            elif (
                source == "youtube"
                and not cookies_enabled
                and not _warp_proxy_url()
            ):
                text = (
                    "YouTube is temporarily blocking the bot's connection. "
                    "The download route recovers automatically — try this "
                    "link again in about a minute."
                )
            else:
                # yt-dlp's error is more specific than Cobalt's generic fetch
                # failure. Prefer it so the owner knows a session is required.
                text = (
                    "The platform is asking the bot to sign in. Connect a "
                    "session in the dashboard and try the link again."
                )
        elif cobalt_error and cobalt_error.user_message:
            text = cobalt_error.user_message
        elif ytdlp_error:
            if any(term in lowered for term in (
                "not available", "private", "removed", "unavailable",
            )):
                text = (
                    "Couldn't download that link: it may be private, removed, "
                    "or restricted for the bot's connection."
                )
            else:
                text = "Couldn't download that link right now. Try again shortly."
        else:
            text = "Couldn't download that link right now. Try again shortly."
        await self._send_status(message.channel, text, reference=message)

    async def _send_media(self, message, file_path, source, ext):
        """Upload the finished media, waiting out a rate limit instead of
        dropping the file. A 429 here used to lose the whole download."""
        for attempt in range(1, UPLOAD_ATTEMPTS + 1):
            try:
                await message.channel.send(
                    file=discord.File(
                        file_path, filename=f"{source}_{int(time.time())}{ext}"
                    )
                )
                return
            except discord.HTTPException as error:
                limited = getattr(error, "status", None) == 429
                if not limited or attempt == UPLOAD_ATTEMPTS:
                    raise
                wait = _retry_after(error, 5.0)
                print(
                    f"[InstaDL] upload rate limited; retrying in {wait:.1f}s "
                    f"(attempt {attempt}/{UPLOAD_ATTEMPTS})",
                    flush=True,
                )
                await asyncio.sleep(wait)

    async def _download_and_send_inner(self, message, url, config, source="instagram"):
        """Download through every available route, then repost the media inline.

        Instagram asks its own API when a saved session exists, then tries the
        public embed page before local Cobalt, hosted Cobalt, and cookie-aware
        yt-dlp. All Instagram routes share one bounded deadline so a blocked
        fallback cannot hold the status message open for minutes. YouTube tries
        yt-dlp with the saved owner cookies first, then local Cobalt and hosted
        Cobalt as fallbacks. Any route may return a file larger than the Discord
        budget; it is compressed before upload instead of being discarded.
        Low-memory deployments skip local Cobalt and compression so the container
        stays under 512 MB.
        """
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        self._last_cobalt_error = None
        self._last_failure_reason = ""
        self._last_download_info = {
            "started_at": time.time(),
            "source": source,
            "status": "running",
            "lock_wait_seconds": round(
                float(getattr(self, "_pending_lock_wait_seconds", 0) or 0), 2
            ),
            "routes": [],
        }
        download_info = self._last_download_info
        routes = download_info["routes"]
        file_path = None
        ytdlp_error = None
        route_name = ""
        upload_limit = upload_budget(
            UPLOAD_LIMIT_BYTES, getattr(message.guild, "filesize_limit", None),
        )
        print(
            f"[InstaDL] {source} upload budget {upload_limit / 1_000_000:.1f} MB "
            f"(guild limit {getattr(message.guild, 'filesize_limit', None) or 'unknown'})"
        )
        shortcode = url.rstrip("/").rsplit("/", 1)[-1] if source == "instagram" else ""
        instagram_cookies = instagram_cookie_header() if source == "instagram" else ""
        cobalt_disabled = _env_flag("COBALT_DISABLED")
        overall_deadline = (
            started + INSTAGRAM_TOTAL_SECONDS if source == "instagram" else None
        )

        def instagram_budget(cap):
            if overall_deadline is None:
                return cap
            return max(0.0, min(cap, overall_deadline - time.monotonic()))

        async def attempt_route(
            name, func, *args, returns_pair=False, route_timeout=None, **kwargs
        ):
            entry = {"name": name, "ok": False, "seconds": 0.0}
            routes.append(entry)
            route_started = time.monotonic()
            future = loop.run_in_executor(None, partial(func, *args, **kwargs))
            try:
                if route_timeout is not None:
                    result = await asyncio.wait_for(
                        future, timeout=max(0.5, float(route_timeout))
                    )
                else:
                    result = await future
            except asyncio.TimeoutError:
                entry["seconds"] = round(time.monotonic() - route_started, 2)
                entry["error"] = "timeout"
                print(f"[InstaDL] {name} route timed out after {entry['seconds']}s")
                return (None, "timeout") if returns_pair else None
            except Exception as error:
                entry["seconds"] = round(time.monotonic() - route_started, 2)
                entry["error"] = type(error).__name__
                print(f"[InstaDL] {name} route failed: {type(error).__name__}")
                return (None, str(error)) if returns_pair else None
            entry["seconds"] = round(time.monotonic() - route_started, 2)
            if returns_pair:
                path, error = (
                    result if isinstance(result, tuple) and len(result) == 2
                    else (result, None)
                )
                entry["ok"] = bool(path)
                if not path:
                    entry["error"] = str(error or "no media")[:200]
                return path, error
            entry["ok"] = bool(result)
            return result

        if source == "instagram":
            if instagram_cookies:
                budget = instagram_budget(INSTAGRAM_API_SECONDS)
                if budget > 0.5:
                    file_path = await attempt_route(
                        "instagram_api",
                        download_instagram_api,
                        shortcode,
                        upload_limit,
                        cookie_header=instagram_cookies,
                        deadline=time.monotonic() + budget,
                        route_timeout=budget + 0.5,
                    )
                    if file_path:
                        route_name = "instagram_api"
                        print("[InstaDL] Instagram API downloaded successfully")
                    else:
                        routes[-1].setdefault(
                            "error", instagram_api_last_error() or "no media"
                        )

            if not file_path:
                budget = instagram_budget(INSTAGRAM_EMBED_SECONDS)
                if budget > 0.5:
                    file_path = await attempt_route(
                        "instagram_embed",
                        download_instagram_embed,
                        shortcode,
                        upload_limit,
                        cookie_header=instagram_cookies,
                        timeout=min(12.0, budget),
                        deadline=time.monotonic() + budget,
                        route_timeout=budget + 0.5,
                    )
                    if file_path:
                        route_name = "instagram_embed"
                        print("[InstaDL] Instagram embed downloaded successfully")
                    else:
                        routes[-1].setdefault(
                            "error", instagram_embed_last_error() or "no media"
                        )

            if not file_path and not cobalt_disabled:
                budget = instagram_budget(INSTAGRAM_COBALT_SECONDS)
                if budget > 0.5:
                    file_path = await attempt_route(
                        "cobalt",
                        self._cobalt_download,
                        url,
                        upload_limit,
                        source,
                        deadline_seconds=budget,
                        route_timeout=budget + 0.5,
                    )
                    if file_path:
                        route_name = "cobalt"
                    else:
                        routes[-1].setdefault(
                            "error",
                            str(self._last_cobalt_error or "no media")[:200],
                        )

            if not file_path:
                budget = instagram_budget(INSTAGRAM_HOSTED_SECONDS)
                if budget > 0.5:
                    file_path = await attempt_route(
                        "hosted",
                        self._hosted_download,
                        url,
                        upload_limit,
                        source,
                        deadline=time.monotonic() + budget,
                        route_timeout=budget + 0.5,
                    )
                    if file_path:
                        route_name = "hosted"

            if not file_path:
                budget = instagram_budget(INSTAGRAM_YTDLP_SECONDS)
                if budget > 0.5:
                    file_path, ytdlp_error = await attempt_route(
                        "ytdlp",
                        self._ytdlp_download,
                        url,
                        upload_limit,
                        source,
                        budget=budget,
                        returns_pair=True,
                        route_timeout=budget + 0.5,
                    )
                    if file_path:
                        route_name = "ytdlp"
                        print(f"[InstaDL] yt-dlp downloaded {source} successfully")
                    else:
                        print(
                            f"[InstaDL] yt-dlp returned no media for {source} "
                            f"({ytdlp_error or 'no error'})"
                        )
        else:
            # yt-dlp is the simplest route for YouTube and uses the saved owner
            # cookies directly. Cobalt is a fallback only.
            file_path, ytdlp_error = await attempt_route(
                "ytdlp",
                self._ytdlp_download,
                url,
                upload_limit,
                source,
                returns_pair=True,
            )
            if file_path:
                route_name = "ytdlp"
                print(f"[InstaDL] yt-dlp downloaded {source} successfully")
            else:
                print(
                    f"[InstaDL] yt-dlp returned no media for {source} "
                    f"({ytdlp_error or 'no error'})"
                )
            if not file_path and not cobalt_disabled:
                file_path = await attempt_route(
                    "cobalt", self._cobalt_download, url, upload_limit, source
                )
                if file_path:
                    route_name = "cobalt"
            if not file_path:
                file_path = await attempt_route(
                    "hosted", self._hosted_download, url, upload_limit, source
                )
                if file_path:
                    route_name = "hosted"

        if not file_path:
            cookie_status = "yes" if (
                instagram_cookies if source == "instagram"
                else youtube_cookie_file()
            ) else "no"
            self._last_failure_reason = (
                f"source={source}; yt-dlp={ytdlp_error or 'none'}; "
                f"cobalt={self._last_cobalt_error or 'not tried'}; "
                f"cobalt_disabled={cobalt_disabled}; cookies={cookie_status}; "
                f"upload_limit={upload_limit}"
            )
            download_info.update({
                "status": "failed",
                "route": route_name or None,
                "seconds": round(time.monotonic() - started, 2),
                "cobalt_disabled": cobalt_disabled,
                "cookie_present": bool(instagram_cookies) if source == "instagram" else bool(cookie_status == "yes"),
                "upload_limit": upload_limit,
                "ytdlp_error": (ytdlp_error or "")[:300] or None,
                "cobalt_error": (self._last_cobalt_error or "")[:300] or None,
            })
            print(
                f"[InstaDL] all download routes failed for {url} "
                f"(yt-dlp: {ytdlp_error or 'no error'}, "
                f"cobalt: {self._last_cobalt_error or 'not tried'}, "
                f"container: {container_memory_mb() or 0:.0f} MB, "
                f"routes: {routes})"
            )
            await self._send_download_failure(message, source, ytdlp_error)
            return

        if not os.path.exists(file_path) or not is_valid_video(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass
            download_info.update({
                "status": "invalid_media",
                "route": route_name,
                "seconds": round(time.monotonic() - started, 2),
            })
            print(f"[InstaDL] rejected invalid media returned for {url}")
            await self._send_status(
                message.channel,
                "The platform returned an invalid media file. Try again shortly.",
                reference=message,
            )
            return

        compress_seconds = 0.0
        upload_seconds = 0.0
        compressed = False
        try:
            size = os.path.getsize(file_path)
            source_bytes = size
            if size > upload_limit:
                self._status_label = "Compressing"
                compress_started = time.monotonic()
                compressed_path = await loop.run_in_executor(
                    None, compress_to_budget, file_path, upload_limit,
                )
                compress_seconds += time.monotonic() - compress_started
                if not compressed_path:
                    download_info.update({
                        "status": "too_large",
                        "route": route_name,
                        "source_bytes": source_bytes,
                        "bytes": size,
                        "compress_seconds": round(compress_seconds, 2),
                        "seconds": round(time.monotonic() - started, 2),
                    })
                    await self._send_status(
                        message.channel,
                        "That video is too large to upload here, even after "
                        "compression. Try a shorter video or raise the server's "
                        "upload limit.",
                        reference=message,
                    )
                    return
                try:
                    os.remove(file_path)
                except OSError:
                    pass
                file_path = compressed_path
                compressed = True
                size = os.path.getsize(file_path)
                print(f"[InstaDL] compressed media to {size} bytes")

            ext = os.path.splitext(file_path)[1].lower()
            if ext not in (".mp4", ".webm", ".mov", ".m4v"):
                ext = ".mp4"

            self._status_label = "Uploading"
            upload_started = time.monotonic()
            try:
                await self._send_media(message, file_path, source, ext)
                upload_seconds += time.monotonic() - upload_started
                download_info.update({
                    "status": "ok",
                    "route": route_name,
                    "source_bytes": source_bytes,
                    "bytes": size,
                    "compressed": compressed,
                    "compress_seconds": round(compress_seconds, 2),
                    "upload_seconds": round(upload_seconds, 2),
                    "seconds": round(time.monotonic() - started, 2),
                })
                return True
            except discord.HTTPException as error:
                upload_seconds += time.monotonic() - upload_started
                print(f"[InstaDL] Discord upload failed: {error}")
                lowered = str(error).lower()
                too_large = (
                    getattr(error, "code", None) in (40005, 413)
                    or "too large" in lowered
                )
                if too_large:
                    try:
                        retry_limit = min(
                            upload_limit,
                            max(1_000_000, int(os.path.getsize(file_path) * 0.7)),
                        )
                    except OSError:
                        retry_limit = upload_limit
                    self._status_label = "Compressing"
                    compress_started = time.monotonic()
                    compressed_path = await loop.run_in_executor(
                        None, compress_to_budget, file_path, retry_limit,
                    )
                    compress_seconds += time.monotonic() - compress_started
                    if compressed_path:
                        try:
                            os.remove(file_path)
                        except OSError:
                            pass
                        file_path = compressed_path
                        compressed = True
                        try:
                            size = os.path.getsize(file_path)
                        except OSError:
                            size = 0
                        self._status_label = "Uploading"
                        upload_started = time.monotonic()
                        try:
                            await self._send_media(message, file_path, source, ext)
                            upload_seconds += time.monotonic() - upload_started
                            download_info.update({
                                "status": "ok",
                                "route": route_name,
                                "source_bytes": source_bytes,
                                "bytes": size,
                                "compressed": True,
                                "compress_seconds": round(compress_seconds, 2),
                                "upload_seconds": round(upload_seconds, 2),
                                "seconds": round(time.monotonic() - started, 2),
                            })
                            return True
                        except discord.HTTPException as retry_error:
                            upload_seconds += time.monotonic() - upload_started
                            print(f"[InstaDL] compressed upload failed: {retry_error}")
                download_info.update({
                    "status": "upload_failed",
                    "route": route_name,
                    "source_bytes": source_bytes,
                    "bytes": size,
                    "compressed": compressed,
                    "compress_seconds": round(compress_seconds, 2),
                    "upload_seconds": round(upload_seconds, 2),
                    "upload_error": type(error).__name__,
                    "seconds": round(time.monotonic() - started, 2),
                })
                await self._send_status(
                    message.channel,
                    "Discord rejected the upload. Try again shortly.",
                    reference=message,
                )
                return
        finally:
            if download_info.get("status") == "running":
                download_info.update({
                    "status": "incomplete",
                    "route": route_name,
                    "compress_seconds": round(compress_seconds, 2),
                    "upload_seconds": round(upload_seconds, 2),
                    "seconds": round(time.monotonic() - started, 2),
                })
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            _trim_process_memory()


def setup(bot):
    bot.add_cog(InstaDownloader(bot))
