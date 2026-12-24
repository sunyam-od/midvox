from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from api.dependencies import get_bot
from api.schemas import AdminStats, AdminNodeStatus, AdminConfig, AdminConfigUpdate, AdminNotification
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
import os, aiosqlite, asyncio

if TYPE_CHECKING:
    from core.midvox import midvox

router = APIRouter()

CONFIG_DB = "db/admin_config.db"

async def init_db():
    async with aiosqlite.connect(CONFIG_DB) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT)")
        # Default values
        await db.execute("INSERT OR IGNORE INTO config (key, value) VALUES ('maintenance_mode', 'false')")
        await db.execute("INSERT OR IGNORE INTO config (key, value) VALUES ('global_notification', '')")
        await db.commit()

import psutil
import time

@router.get("/stats", response_model=AdminStats)
async def get_admin_stats(bot: "midvox" = Depends(get_bot)):
    # Calculate DB size and shard info
    total_size: float = 0.0
    db_count = 0
    db_dir = "db"
    if os.path.exists(db_dir):
        for f in os.listdir(db_dir):
            if f.endswith(".db"):
                total_size += float(os.path.getsize(os.path.join(db_dir, f)))
                db_count += 1

    mb_size = total_size / (1024 * 1024)
    db_size_str = f"{mb_size:.2f} MB"
    if mb_size > 1024:
        db_size_str = f"{(mb_size / 1024):.2f} GB"

    # System Metrics
    process = psutil.Process(os.getpid())
    # Use a non-blocking interval check or global state for CPU
    cpu_usage = psutil.cpu_percent()
    ram_raw = process.memory_info().rss
    ram_mb = ram_raw / (1024 * 1024)

    total_commands = len(bot.commands)
    loaded_cogs = len(bot.cogs or {})

    # Node Healths
    nodes = [
        AdminNodeStatus(
            name="Primary API Cluster",
            status="Healthy",
            load=f"CPU: {cpu_usage}% | RAM: {ram_mb:.1f}MB",
            icon="Globe"
        ),
        AdminNodeStatus(
            name="Database Shards",
            status="Healthy" if db_count > 0 else "Warning",
            load=f"{db_count} SQLite DBs | {db_size_str}",
            icon="Database"
        ),
        AdminNodeStatus(
            name="Bot Microservices",
            status="Healthy" if bot.is_ready() else "Booting",
            load=f"{loaded_cogs} Modules",
            icon="Cpu"
        ),
        AdminNodeStatus(
            name="Auth Sockets",
            status="Healthy",
            load=f"Shard: {bot.shard_count} | Latency: {round(bot.latency * 1000)}ms",
            icon="Lock"
        )
    ]

    total_members = sum(g.member_count or 0 for g in bot.guilds)

    return AdminStats(
        total_users=str(total_members),
        active_servers=str(len(bot.guilds)),
        api_latency=f"{round(bot.latency * 1000, 2)}ms",
        db_size=db_size_str,
        nodes=nodes
    )

@router.get("/notification", response_model=AdminNotification)
async def get_admin_notification():
    """Return only the public dashboard announcement.

    This endpoint is intentionally narrower than ``/config`` so every signed-in
    user can read the announcement without exposing maintenance state or
    administrative settings.
    """
    await init_db()
    async with aiosqlite.connect(CONFIG_DB) as db:
        async with db.execute("SELECT value FROM config WHERE key = 'global_notification'") as cursor:
            row = await cursor.fetchone()

    value = row[0] if row and row[0] else None
    return AdminNotification(global_notification=value)


@router.get("/config", response_model=AdminConfig)
async def get_admin_config():
    await init_db()
    async with aiosqlite.connect(CONFIG_DB) as db:
        async with db.execute("SELECT value FROM config WHERE key = 'maintenance_mode'") as cursor:
            mm = await cursor.fetchone()
        async with db.execute("SELECT value FROM config WHERE key = 'global_notification'") as cursor:
            gn = await cursor.fetchone()

    return AdminConfig(
        maintenance_mode=mm[0].lower() == 'true' if mm else False,
        global_notification=gn[0] if gn else None
    )

@router.patch("/config")
async def patch_admin_config(data: AdminConfigUpdate):
    await init_db()
    async with aiosqlite.connect(CONFIG_DB) as db:
        if data.maintenance_mode is not None:
            await db.execute("UPDATE config SET value = ? WHERE key = 'maintenance_mode'", (str(data.maintenance_mode).lower(),))
        if data.global_notification is not None:
            await db.execute("UPDATE config SET value = ? WHERE key = 'global_notification'", (data.global_notification,))
        await db.commit()
    return {"status": "success"}


class MediaDiagnoseRequest(BaseModel):
    url: str
    source: str = "youtube"
    limit: int = 51380224
    budget: float = 120
    mode: str = "extract"
    clients: list[str] | None = None
    cookies: bool | None = None


_ALLOWED_MEDIA_HOSTS = (
    "youtube.com", "youtu.be", "instagram.com", "instagr.am",
)


@router.post("/media-diagnose")
async def media_diagnose(
    payload: MediaDiagnoseRequest,
    bot: "midvox" = Depends(get_bot),
):
    """Run one yt-dlp attempt inside the live container and return the errors.

    This is the only way to see the real datacenter egress and cookie result
    without waiting for a Discord link, and it never exposes the download to
    the public: the admin router already requires the dashboard API key.
    """
    parsed = urlsplit(payload.url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not any(
        host == allowed or host.endswith("." + allowed)
        for allowed in _ALLOWED_MEDIA_HOSTS
    ):
        raise HTTPException(status_code=400, detail="Unsupported media host.")
    if payload.source not in ("youtube", "instagram"):
        raise HTTPException(status_code=400, detail="source must be youtube or instagram.")

    if payload.mode == "history":
        # Failure records are deleted as soon as a link succeeds, so this is
        # the live list of links that currently fail, not a stale archive.
        mongo = getattr(bot, "mongo", None)
        if mongo is None:
            return {
                "ok": False,
                "mode": "history",
                "error": "MongoDB is unavailable",
                "failures": [],
            }
        try:
            documents = await mongo.media_download_failures.find({}).to_list(100)
        except Exception as error:
            return {
                "ok": False,
                "mode": "history",
                "error": f"{type(error).__name__}: {error}",
                "failures": [],
            }
        failures = [
            {
                "id": document.get("_id"),
                "source": document.get("source"),
                "reason": document.get("reason"),
            }
            for document in documents
        ]
        return {
            "ok": True,
            "mode": "history",
            "count": len(failures),
            "failures": failures,
        }

    cog = bot.get_cog("InstaDownloader")
    if cog is None:
        raise HTTPException(status_code=503, detail="InstaDownloader cog is not loaded.")

    limit = max(1_000_000, min(int(payload.limit), 200_000_000))
    budget = max(20.0, min(float(payload.budget), 180.0))
    if payload.mode == "routes":
        if payload.source != "instagram":
            raise HTTPException(
                status_code=400,
                detail="routes mode is only available for Instagram.",
            )
        from media_cookies import instagram_cookie_header
        import instagram_api
        shortcode = payload.url.rstrip("/").rsplit("/", 1)[-1]
        header = instagram_cookie_header()
        started = time.monotonic()
        path = await asyncio.to_thread(
            instagram_api.download,
            shortcode,
            limit,
            cookie_header=header,
            timeout=10,
            deadline=time.monotonic() + min(budget, 40.0),
        )
        seconds = round(time.monotonic() - started, 2)
        size = 0
        if path:
            try:
                size = os.path.getsize(path)
            except OSError:
                pass
            try:
                os.remove(path)
            except OSError:
                pass
        return {
            "ok": bool(path),
            "mode": payload.mode,
            "source": payload.source,
            "seconds": seconds,
            "bytes": size,
            "cookie_present": bool(header),
            "error": "" if path else (instagram_api.last_error() or "no media"),
            "diagnostics": instagram_api.latest_diagnostics(),
        }
    extract_only = payload.mode != "download"
    clients = None
    if payload.clients:
        clients = [
            name.strip() for name in payload.clients[:8]
            if name.strip().replace("_", "").isalnum()
        ] or None
    path, error = await asyncio.to_thread(
        cog._ytdlp_download, payload.url, limit, payload.source, budget, True,
        extract_only, clients, payload.cookies,
    )
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
        try:
            from cogs.commands.insta_downloader import _trim_process_memory
            _trim_process_memory()
        except Exception:
            pass
    try:
        import yt_dlp
        version = getattr(
            getattr(yt_dlp, "version", None), "__version__", "unknown"
        )
    except Exception:
        version = "missing"
    try:
        from cogs.commands.insta_downloader import _js_runtime
        js_runtime = _js_runtime()
    except Exception as error:
        js_runtime = f"error:{type(error).__name__}"
    return {
        "ok": bool(path),
        "mode": payload.mode,
        "error": error,
        "yt_dlp": version,
        "js_runtime": js_runtime,
        "attempts": list(getattr(cog, "_last_attempt_log", [])),
    }

