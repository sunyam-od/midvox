from fastapi import FastAPI, Depends, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import os
import time
import json
import logging
import importlib.metadata
import shutil
import subprocess
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from utils.config import *


from api.routes import bot, guilds, admin, billing
from api.dependencies import verify_api_key, limiter, get_bot
from api.db_manager import db_manager
from media_cookies import instagram_cookie_status, youtube_cookie_status

# Configure logging
logger = logging.getLogger("api_request_logs")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(message)s'))
    logger.addHandler(handler)

_RUNTIME_INFO = None


def _runtime_info():
    """Report the download stack Render is actually running.

    Signed-in YouTube downloads silently degrade to storyboards when yt-dlp
    cannot run its JavaScript solver, so expose the exact yt-dlp/EJS/Node
    versions instead of guessing from a build log.
    """
    global _RUNTIME_INFO
    if _RUNTIME_INFO is not None:
        return _RUNTIME_INFO

    def package_version(name):
        try:
            return importlib.metadata.version(name)
        except Exception:
            return "missing"

    node = shutil.which("node")
    node_version = ""
    if node:
        try:
            node_version = subprocess.run(
                [node, "--version"], capture_output=True, text=True, timeout=8,
            ).stdout.strip()
        except Exception as error:
            node_version = f"error:{type(error).__name__}"

    _RUNTIME_INFO = {
        "ytdlp": package_version("yt-dlp"),
        "ytdlp_ejs": package_version("yt-dlp-ejs"),
        "node": f"{node} {node_version}".strip() if node else "missing",
    }
    return _RUNTIME_INFO


def _login_browser_status():
    """Expose the login sidecar's last credential-free start attempts."""
    try:
        with open("/tmp/midvox-login/last-start.json", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _antispamplus_diagnostics(bot):
    """Expose recent AntiSpam+ deletion outcomes without message content."""
    try:
        cog = bot.get_cog("AntiSpamPlus")
        return cog.diagnostics(limit=20) if cog else {}
    except Exception:
        return {}


def _memory_info():
    """Report the bot's own RSS and the container's memory ceiling.

    Signed-in YouTube downloads spawn a Node helper whose heap must stay under
    the instance limit, so both numbers matter when tuning NODE_OPTIONS.
    """
    info = {}
    try:
        for line in open("/proc/self/status", encoding="utf-8"):
            if line.startswith("VmRSS:"):
                info["bot_rss_mb"] = int(line.split()[1]) // 1024
                break
    except Exception:
        pass
    for name, path in (
        ("container_used_mb", "/sys/fs/cgroup/memory.current"),
        ("container_limit_mb", "/sys/fs/cgroup/memory.max"),
    ):
        try:
            raw = open(path, encoding="utf-8").read().strip()
            if raw and raw != "max":
                info[name] = int(raw) // (1024 * 1024)
        except Exception:
            pass
    # memory.current includes reclaimable page cache; pages that actually
    # pressure the limit are the "anon" counters.
    try:
        for line in open("/sys/fs/cgroup/memory.stat", encoding="utf-8"):
            if line.startswith("anon "):
                info["container_anon_mb"] = int(line.split()[1]) // (1024 * 1024)
                break
    except Exception:
        pass
    try:
        for line in open("/sys/fs/cgroup/memory.events", encoding="utf-8"):
            if line.startswith("oom_kill "):
                info["container_oom_kills"] = int(line.split()[1])
                break
    except Exception:
        pass
    return info


def _warp_proxy_info():
    """Return the live WARP proxy published by start.sh's supervisor.

    ``COBALT_PROXY_URL`` is only set when the tunnel came up during boot. The
    supervisor can recover later, so the state file is authoritative.
    """
    env_proxy = (os.getenv("COBALT_PROXY_URL") or "").strip()
    file_proxy = ""
    age = None
    try:
        stat = os.stat("/tmp/midvox-warp-proxy.txt")
        age = round(time.time() - stat.st_mtime, 1)
        file_proxy = open(
            "/tmp/midvox-warp-proxy.txt", encoding="utf-8"
        ).read().strip()
    except Exception:
        pass
    proxy = file_proxy or env_proxy
    info = {
        "warp_proxy": bool(proxy),
        "warp_proxy_source": (
            "file" if file_proxy else ("env" if env_proxy else "")
        ),
        "warp_proxy_age_s": age,
    }
    try:
        pid = int(open(
            "/tmp/midvox-warp/wireproxy.pid", encoding="utf-8"
        ).read().strip())
        os.kill(pid, 0)
        info["warp_wireproxy_alive"] = True
    except Exception:
        info["warp_wireproxy_alive"] = False
    return info


def _warp_status():
    """Return the WARP setup outcome and the largest processes in the container."""
    info = {}
    try:
        status = open("/tmp/midvox-warp-status.txt", encoding="utf-8").read()
        # The tail includes register/try/ready/watchdog events, which is what
        # tells an operator whether the tunnel recovered after boot.
        info["warp_status"] = status.strip()[-1500:]
    except Exception:
        info["warp_status"] = "unknown"
    processes = []
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                name = open(f"/proc/{pid}/comm", encoding="utf-8").read().strip()
                rss = 0
                for line in open(f"/proc/{pid}/status", encoding="utf-8"):
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1]) // 1024
                        break
                if rss:
                    processes.append((rss, name))
            except Exception:
                continue
    except Exception:
        pass
    processes.sort(reverse=True)
    info["top_processes"] = [
        f"{name}:{rss}MB" for rss, name in processes[:6]
    ]
    return info


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Setup: Nothing special needed for now
    yield
    # Shutdown: Close all shared database connections
    await db_manager.close_all()

def create_app() -> FastAPI:
    """
    Initializes the FastAPI application for the CodeX Bot Dashboard.
    The bot instance is attached to app.state.bot by midvox.py at runtime.
    """
    app = FastAPI(
        title=f"{BRAND_NAME} Bot API",
        description=f"REST API to manage the {BRAND_NAME} Discord Bot features",
        version="1.0",
        lifespan=lifespan
    )

    # Structured Logging Middleware
    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        start_time = time.time()
        response = await call_next(request)
        process_time = time.time() - start_time

        log_data = {
            "timestamp": time.strftime('%Y-%m-%d %H:%M:%S'),
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_ms": round(process_time * 1000, 2),
            "client_ip": request.client.host if request.client else "unknown"
        }

        logger.info(json.dumps(log_data))
        return response

    # Attach limiter and handler
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(SlowAPIMiddleware)

    # Build allowed origins from env + hardcoded fallbacks
    _extra_origins = [
        o.strip()
        for o in os.getenv("CORS_ORIGINS", "").split(",")
        if o.strip()
    ]
    _allowed_origins = list(dict.fromkeys([
        "http://localhost:3000",
        "https://localhost:3000",
        *_extra_origins,
    ]))

    # Enable CORS for Next.js dashboard
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Register Routers
    app.include_router(bot.router, prefix="/api/v1/bot", tags=["Bot"], dependencies=[Depends(verify_api_key)])
    app.include_router(guilds.router, prefix="/api/v1/guilds", tags=["Guilds"], dependencies=[Depends(verify_api_key)])
    app.include_router(admin.router, prefix="/api/v1/admin", tags=["Admin"], dependencies=[Depends(verify_api_key)])
    app.include_router(billing.router, prefix="/api/v1/billing", tags=["Billing"], dependencies=[Depends(verify_api_key)])

    @app.get("/", summary="API Root", description="Returns basic API information and online status.")
    async def root():
        return {
            "status": "online",
            "bot_name": {BRAND_NAME},
            "api_version": "1.0"
        }

    @app.get("/health", summary="Health Check", description="Performs a health check for container orchestration and uptime monitoring.")
    async def health():
        # Report the deployed revision and media stack even while the bot is
        # offline, so a bad bot token can be diagnosed without the dashboard.
        base_runtime = {
            **_runtime_info(),
            **_memory_info(),
            **_warp_status(),
            # Render/Railway expose the deployed revision. Showing it here
            # makes it obvious whether a restart picked up the latest push.
            "commit": (
                os.getenv("RAILWAY_GIT_COMMIT_SHA")
                or os.getenv("RENDER_GIT_COMMIT")
                or ""
            ).strip()[:12],
            "discord_browser_version": (
                os.getenv("DISCORD_BROWSER_VERSION") or ""
            ).strip(),
            "low_memory": (os.getenv("MIDVOX_LOW_MEMORY") or "0").strip(),
            "container_memory_mb": (
                os.getenv("MIDVOX_CONTAINER_MEMORY_MB") or ""
            ).strip(),
            "youtube_cookies": youtube_cookie_status(),
            "instagram_cookies": instagram_cookie_status(),
            "cobalt_disabled": (os.getenv("COBALT_DISABLED") or "0").strip(),
            "cobalt_local": bool((os.getenv("COBALT_API_URL") or "").strip()),
            **_warp_proxy_info(),
            "ytdlp_proxy": bool(
                (os.getenv("YTDLP_PROXY") or os.getenv("MEDIA_PROXY_URL") or "").strip()
            ),
            "ytdlp_warp_fallback": not (
                (os.getenv("YTDLP_DISABLE_WARP") or "").strip().lower()
                in ("1", "true", "yes", "on")
            ),
            "youtube_session_server": bool((os.getenv("YOUTUBE_SESSION_SERVER") or "").strip()),
            "bump_worker_file": os.path.exists("/tmp/midvox-bump-worker.pid"),
            "discord_login_file": os.path.exists("/tmp/midvox-discord-login.json"),
            "login_browser": _login_browser_status(),
        }
        try:
            bot = get_bot()
        except HTTPException:
            return {
                "status": "starting",
                "detail": "Bot instance not yet initialized",
                "runtime": base_runtime,
            }
        if bot.user is None or not bot.is_ready():
            return {
                "status": "starting",
                "detail": "Bot not yet connected to Discord",
                "runtime": base_runtime,
            }
        return {
            "status": "ok",
            "bot_id": str(bot.user.id),
            "bot_name": bot.user.name,
            "guild_count": len(bot.guilds),
            "user_count": sum(g.member_count or 0 for g in bot.guilds),
            "database": {
                "status": getattr(bot, "mongo_status", "unknown"),
                "error_type": getattr(bot, "mongo_error_type", None),
                "last_sync_at": (
                    getattr(getattr(bot, "mongo", None), "last_state_sync_at", None).isoformat()
                    if getattr(getattr(bot, "mongo", None), "last_state_sync_at", None)
                    else None
                ),
            },
            "runtime": {
                **base_runtime,
                "message_content_intent": bool(
                    getattr(getattr(bot, "intents", None), "message_content", False)
                ),
                "media_cog_loaded": bot.get_cog("InstaDownloader") is not None,
                "last_media_download": getattr(
                    bot.get_cog("InstaDownloader"), "_last_download_info", {}
                ),
                "antispamplus": _antispamplus_diagnostics(bot),
            },
        }

    return app
