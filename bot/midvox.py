import os
import sys
import subprocess

# Windows consoles default to cp1252 and crash on Unicode box-drawing
# characters (◈ █ …). Force UTF-8 output so the bot runs anywhere.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# os.system("")
import asyncio
import traceback
from threading import Thread
from datetime import datetime
import random
import time

import aiohttp
import discord
from discord import Spotify
from discord.ext import commands, tasks

from core import Context
from core.Cog import Cog
from core.midvox import midvox
from utils.Tools import *
from utils.config import *
from utils.emoji import SUCCESS, ERROR, TICK, CROSS, REACTION_TEST_EMOJIS
from utils.mongo import MongoManager

import jishaku
import cogs


def _optional_channel_id(name: str):
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else None


os.environ["JISHAKU_NO_DM_TRACEBACK"] = "False"
os.environ["JISHAKU_HIDE"] = "True"
os.environ["JISHAKU_NO_UNDERSCORE"] = "True"
os.environ["JISHAKU_FORCE_PAGINATOR"] = "True"

from dotenv import load_dotenv
load_dotenv()


def _bot_token():
    """Normalize the token pasted into Railway.

    Copy/paste routinely adds a newline, wrapping quotes, or a ``Bot `` prefix.
    discord.py accepts none of those and reports them as "Improper token",
    which is indistinguishable from a revoked token in the logs.
    """
    value = (os.getenv("TOKEN") or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    if value.lower().startswith("bot "):
        value = value[4:].strip()
    return value


TOKEN = _bot_token()

# --- Configuration ---
# Optional deployment-specific channels. Leave unset to disable the matching
# status/log output; no customer or owner server IDs belong in the source.
SERVER_COUNT_CHANNEL_ID = _optional_channel_id("SERVER_COUNT_CHANNEL_ID")
USER_COUNT_CHANNEL_ID = _optional_channel_id("USER_COUNT_CHANNEL_ID")
LOG_CHANNEL_ID = _optional_channel_id("LOG_CHANNEL_ID")


client = midvox()
client.mongo_status = "not_configured"
client.mongo_error_type = None
tree = client.tree

# --- Background Task for Stats ---
async def update_stats():
    """A background task to update server and user stats in channel names."""
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            servers = len(client.guilds)
            users = sum(guild.member_count for guild in client.guilds if guild.member_count is not None)

            server_channel = (
                client.get_channel(SERVER_COUNT_CHANNEL_ID)
                if SERVER_COUNT_CHANNEL_ID
                else None
            )
            user_channel = (
                client.get_channel(USER_COUNT_CHANNEL_ID)
                if USER_COUNT_CHANNEL_ID
                else None
            )

            if server_channel:
                await server_channel.edit(name=f"Servers: {servers}")

            if user_channel:
                await user_channel.edit(name=f"Users: {users}")

        except Exception as e:
            print(f"Error updating stats: {e}")

        await asyncio.sleep(600) # Update every 10 minutes

_initial_ready_done = False

# --- Event Handlers ---
@client.event
async def on_ready():
    global _initial_ready_done
    await client.wait_until_ready()
    if _initial_ready_done:
        return
    _initial_ready_done = True

    print("""
        \033[1;31m
 ██████╗ ██████╗ ██████╗ ███████╗██╗  ██╗
██╔════╝██╔═══██╗██╔══██╗██╔════╝╚██╗██╔╝
██║     ██║   ██║██║  ██║█████╗   ╚███╔╝
██║     ██║   ██║██║  ██║██╔══╝   ██╔██╗
╚██████╗╚██████╔╝██████╔╝███████╗██╔╝ ██╗
 ╚═════╝ ╚═════╝ ╚═════╝ ╚══════╝╚═╝  ╚═╝
        \033[0m
       """)
    print("Loaded & Online!")
    print(f"Logged in as: {client.user}")
    print(f"Connected to: {len(client.guilds)} guilds")
    print(f"Connected to: {len(client.users)} users")

    # Sync runtime settings to the online MongoDB store. SQLite/JSON files in
    # this container are only compatibility caches for the existing cogs.
    if hasattr(client, "mongo") and client.mongo:
        try:
            changed = await client.mongo.backup_state()
            print(f"\033[32m◈ Online settings synced ({changed} changed files)\033[0m")
        except Exception as e:
            print(f"\033[33m◈ Online settings sync failed: {e}\033[0m")

    async def periodic_backup():
        while True:
            await asyncio.sleep(5)
            if hasattr(client, "mongo") and client.mongo:
                try:
                    changed = await client.mongo.backup_state()
                    if changed:
                        print(f"\033[32m◈ Online settings synced ({changed} changed files)\033[0m")
                except Exception as e:
                    print(f"\033[33m◈ Online settings sync failed: {e}\033[0m")

    client.loop.create_task(periodic_backup())

    async def sync_commands():
        try:
            synced = await client.tree.sync()
            all_commands = list(client.commands)
            print(f"Synced Total {len(all_commands)} Client Commands and {len(synced)} Slash Commands")
        except Exception as e:
            print(f"Error syncing command tree: {e}")

    client.loop.create_task(sync_commands())
    if SERVER_COUNT_CHANNEL_ID or USER_COUNT_CHANNEL_ID:
        client.loop.create_task(update_stats())


@client.event
async def on_guild_join(guild: discord.Guild):
    # Log when the bot joins a server, only when the operator configured a log
    # channel for this deployment.
    log_channel = client.get_channel(LOG_CHANNEL_ID) if LOG_CHANNEL_ID else None
    if log_channel:
        await log_channel.send(f"{BRAND_NAME} has been added to the server: **{guild.name}** (ID: `{guild.id}`)")

@client.event
async def on_command_completion(context: commands.Context) -> None:
    if context.author.id in OWNER_IDS:
        return

    full_command_name = context.command.qualified_name
    split = full_command_name.split("\n")
    executed_command = str(split[0])
    webhook_url = CMD_WEBHOOK_URL
    if not webhook_url:
        return
    async with aiohttp.ClientSession() as session:
        webhook = discord.Webhook.from_url(webhook_url, session=session)

        embed_color = 0x8A9A5B
        embed = discord.Embed(color=embed_color)
        avatar_url = context.author.display_avatar.url

        embed.set_author(name=f"Cmd Executed: {executed_command}", icon_url=avatar_url)
        embed.set_thumbnail(url=avatar_url)

        if context.guild is not None:
            embed.add_field(name="User", value=f"{context.author.mention} (`{context.author.id}`)", inline=False)
            embed.add_field(name="Server", value=f"{context.guild.name} (`{context.guild.id}`)", inline=False)
            embed.add_field(name="Channel", value=f"{context.channel.mention} (`{context.channel.id}`)", inline=False)
        else:
            embed.add_field(name="User (DM)", value=f"{context.author.mention} (`{context.author.id}`)", inline=False)

        embed.timestamp = discord.utils.utcnow()
        embed.set_footer(text=f"{BRAND_NAME} Development™ ❤️", icon_url=client.user.display_avatar.url)

        try:
            await webhook.send(embed=embed)
        except Exception as e:
            print(f'Command log webhook failed: {e}')


# --- Utility Commands ---
@client.command(name='spotify')
async def spotify(ctx: Context, user: discord.Member = None):
    """Shows what a user is listening to on Spotify."""
    user = user or ctx.author
    spotify_activity = next((activity for activity in user.activities if isinstance(activity, Spotify)), None)

    if not spotify_activity:
        return await ctx.send(f"{user.name} is not listening to Spotify.")

    embed = discord.Embed(
        title=f"{user.name}'s Spotify",
        description=f"**Listening to:** {spotify_activity.title}",
        color=0x1DB954 # Spotify Green
    )
    embed.set_thumbnail(url=spotify_activity.album_cover_url)
    embed.add_field(name="Artist", value=spotify_activity.artist)
    embed.add_field(name="Album", value=spotify_activity.album)
    embed.set_footer(text=f"Song started at {spotify_activity.created_at.strftime('%H:%M')}")
    await ctx.send(embed=embed)


@client.command(name='makeinvite', aliases=['createinvite', 'makeinv'])
@commands.is_owner()
async def make_invite(ctx: Context, guild_id: int = None):
    """Creates an invite for a specified server (owner only)."""
    if guild_id is None:
        return await ctx.send("Please provide a Guild ID.")

    guild = client.get_guild(guild_id)
    if not guild:
        return await ctx.send("Invalid Guild ID. I am not in that server.")

    if guild.system_channel and guild.system_channel.permissions_for(guild.me).create_instant_invite:
        try:
            invite = await guild.system_channel.create_invite(max_age=0, max_uses=0, unique=True, reason="Owner requested invite.")
            return await ctx.send(f"Invite for **{guild.name}**:\n{invite.url}")
        except Exception:
            pass

    for channel in guild.text_channels:
        if channel.permissions_for(guild.me).create_instant_invite:
            try:
                invite = await channel.create_invite(max_age=0, max_uses=0, unique=True, reason="Owner requested invite.")
                return await ctx.send(f"Invite for **{guild.name}** (from #{channel.name}):\n{invite.url}")
            except Exception:
                continue

    await ctx.send(f"I don't have 'Create Instant Invite' permission in any channel in **{guild.name}**.")


# --- Webhook Management Commands ---
@client.command(name='create_hook', aliases=['makehook'])
@commands.has_permissions(administrator=True)
async def create_hook(ctx: Context, *, name: str = None):
    """Creates a webhook in the current channel."""
    if name is None:
        return await ctx.send("Please provide a name for the webhook.")

    try:
        webhook = await ctx.channel.create_webhook(name=name, reason=f"Created by {ctx.author}")
        embed = discord.Embed(
            title=f"{SUCCESS} Webhook Created",
            description=f"A webhook named **{webhook.name}** was created.",
            color=0x8A9A5B
        )
        await ctx.author.send(f"Webhook URL for **{webhook.name}** in **{ctx.channel.name}**:\n||{webhook.url}||", embed=embed)
        await ctx.send("Webhook created. I've sent the URL to your DMs.")
    except discord.Forbidden:
        await ctx.send("I don't have permission to create webhooks here.")
    except Exception:
        await ctx.send(f"Webhook created: **{webhook.name}**\n||{webhook.url}||\n(I could not DM you the URL.)")


@client.command(name='delete_hook', aliases=['delhook'])
@commands.has_permissions(administrator=True)
async def delete_hook(ctx: Context, webhook_url: str = None):
    """Deletes a webhook using its URL."""
    if webhook_url is None:
        return await ctx.send("Please provide the webhook URL to delete.")

    try:
        async with aiohttp.ClientSession() as session:
            webhook = await discord.Webhook.from_url(webhook_url, session=session)
            await webhook.delete(reason=f"Deleted by {ctx.author}")
        await ctx.send(f"{SUCCESS} Webhook deleted successfully.")
    except (discord.NotFound, ValueError):
        await ctx.send(f"{ERROR} Webhook not found or URL is invalid.")


@client.command(name='list_hooks', aliases=['hooks'])
@commands.has_permissions(administrator=True)
async def list_hooks(ctx: Context):
    """Lists all webhooks in the current channel."""
    try:
        webhooks = await ctx.channel.webhooks()
        if not webhooks:
            return await ctx.send("No webhooks found in this channel.")

        embed = discord.Embed(title=f"Webhooks in #{ctx.channel.name}", color=0x8A9A5B)
        description = "\n".join([f"**Name:** {wh.name} | **ID:** `{wh.id}`" for wh in webhooks])
        embed.description = description
        await ctx.send(embed=embed)
    except discord.Forbidden:
        await ctx.send("I don't have permission to view webhooks in this channel.")


# --- Game Command ---
@client.command()
async def reaction(ctx: Context):
    """See how fast you can react to the correct emoji."""
    emojis = ["🍪", "🎉", "🧋", "🍒", "🍑", "💸", "🌙", "💕"]
    correct_emoji = random.choice(emojis)
    random.shuffle(emojis)

    embed = discord.Embed(
        title="Reaction Test",
        description="I will show an emoji in a few seconds. Get ready to click it!",
        color=0x8A9A5B
    )
    message = await ctx.send(embed=embed)

    for emoji in emojis:
        await message.add_reaction(emoji)

    await asyncio.sleep(random.uniform(2.0, 7.0))

    embed.description = f"**GET THE {correct_emoji} EMOJI!**"
    await message.edit(embed=embed)
    start_time = time.time()

    def check(reaction, user):
        return (
            reaction.message.id == message.id
            and str(reaction.emoji) == correct_emoji
            and user == ctx.author
        )

    try:
        reaction, user = await client.wait_for("reaction_add", timeout=15.0, check=check)
        end_time = time.time()
        reaction_time = end_time - start_time

        embed.description = f"{user.mention} got the {correct_emoji} in **{reaction_time:.2f} seconds**!"
        await message.edit(embed=embed)
    except asyncio.TimeoutError:
        embed.description = "Timeout! You were too slow."
        await message.edit(embed=embed)


# ---API Server for Dashboard Backend ---
import uvicorn
from threading import Thread
from api.server import create_app
from api.dependencies import set_bot

fastapi_app = create_app()
fastapi_app.state.bot = client
set_bot(client)

API_ENABLED = os.getenv("API_ENABLED", "true").strip().lower() == "true"
API_PORT = int(os.getenv("API_PORT", "8000"))

def run_api():
    uvicorn.run(fastapi_app, host='127.0.0.1', port=API_PORT, log_level="warning")

def keep_alive():
    if not API_ENABLED:
        print(f"\033[33m◈ API Server: Disabled via API_ENABLED=false\033[0m")
        return
    print(f"\033[32m◈ API Server: Starting on port {API_PORT}\033[0m")
    server = Thread(target=run_api, daemon=True)
    server.start()

keep_alive()

# --- Main Bot Execution ---
def _startup_rate_limit_wait(error, attempt):
    """Wait for Discord's reported window instead of crash-looping the container.

    A login 429 can last several minutes. The old loop gave up after five
    attempts, which restarted the process and immediately spent more requests
    against the same block. Keep the web server (and the process) alive so the
    bot reconnects as soon as Discord clears the limit.
    """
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
        wait = float(retry)
    except (TypeError, ValueError):
        wait = 0.0
    if wait <= 0:
        wait = (2 ** min(attempt, 5)) + random.random()
    # Discord's IP blocks have been reporting 600-800s windows here. Retrying
    # sooner than the window just renews the block and burns an attempt.
    return min(max(wait, 5.0), 900.0)


async def _release_failed_login():
    """Close the HTTP session a failed login left behind.

    discord.py builds a new HTTPClient for every start(). When login raises,
    that session is never closed, so aiohttp prints "Unclosed client session"
    on every retry and the sockets pile up inside a 512 MB container.
    """
    http = getattr(client, "http", None)
    if not hasattr(http, "is_closed"):
        return
    try:
        if http.is_closed():
            return
        await http.close()
    except Exception:
        pass


async def main():
    if not OWNER_IDS:
        raise SystemExit(
            "OWNER_IDS is required. Set at least one Discord user ID before "
            "starting MidVox."
        )

    async with client:
        os.system("clear")
        await client.load_extension("jishaku")

        # Connect to MongoDB if MONGO_URI is set
        mongo_uri = os.getenv("MONGO_URI")
        if mongo_uri and mongo_uri.strip().strip('"').strip("'").strip().startswith(("mongodb://", "mongodb+srv://")):
            try:
                mongo = MongoManager()
                await mongo.connect(mongo_uri)
                client.mongo = mongo
                client.mongo_status = "connected"
                client.mongo_error_type = None
                names = mongo.database_names
                print("\033[32m◈ MongoDB: Connected\033[0m")
                print(
                    "\033[32m◈ Storage: guild="
                    f"{names['guild']} · user={names['user']} · system={names['system']}"
                    "\033[0m"
                )

                # MongoDB is canonical. Restore the temporary runtime files
                # before loading cogs so every guild keeps its own settings.
                try:
                    restored = await mongo.restore_state()
                    print(f"\033[32m◈ Online settings restored ({restored} files)\033[0m")
                except Exception as e:
                    print(f"\033[33m◈ Online settings restore failed (first deploy?): {e}\033[0m")
            except Exception as e:
                client.mongo_status = "connection_failed"
                client.mongo_error_type = type(e).__name__
                print(f"\033[33m◈ MongoDB: Failed to connect — {e}\033[0m")
                print("\033[33m◈ Online settings persistence is unavailable\033[0m")
        else:
            client.mongo_status = "not_configured"
            print("\033[33m◈ MONGO_URI is not set — online settings persistence is disabled\033[0m")

        attempt = 0
        while True:
            try:
                await client.start(TOKEN)
                break
            except discord.RateLimited as error:
                attempt += 1
                wait_time = _startup_rate_limit_wait(error, attempt)
                print(
                    f"Discord rate limit at startup. Retrying in "
                    f"{wait_time:.0f}s (attempt {attempt})..."
                )
                await _release_failed_login()
                await asyncio.sleep(wait_time)
            except discord.HTTPException as error:
                if error.status != 429:
                    raise
                attempt += 1
                wait_time = _startup_rate_limit_wait(error, attempt)
                print(
                    f"Discord rate limit at startup. Retrying in "
                    f"{wait_time:.0f}s (attempt {attempt})..."
                )
                await _release_failed_login()
                await asyncio.sleep(wait_time)

        # Final online sync on graceful shutdown.
        if hasattr(client, "mongo") and client.mongo:
            try:
                await client.mongo.backup_state()
            except Exception as e:
                print(f"\033[33m◈ Final online settings sync failed: {e}\033[0m")

if __name__ == "__main__":
    asyncio.run(main())
"""MidVox application entrypoint.

Made and maintained by Suneo.
"""
