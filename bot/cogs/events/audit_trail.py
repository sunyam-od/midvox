"""Mirror every notable bot/server action to one audit channel.

The regular logging cog skips bot-authored messages and needs per-guild setup.
This cog is an always-on trail: message deletions (including ones the bot makes),
edits, joins/leaves, bans, kicks, timeouts, role/channel changes and command
usage all post to a single channel so the owner can see what the bot did.

Configure with ``AUDIT_LOG_CHANNEL_ID`` (default channel below). Set
``AUDIT_LOG_GUILD_IDS`` to a comma-separated list to limit which guilds report,
and ``AUDIT_LOG_ENABLED=0`` to turn the trail off.
"""

from __future__ import annotations

import asyncio
import os

import discord
from discord.ext import commands

DEFAULT_CHANNEL_ID = 1531581881928384532
MAX_FIELD = 1020
# Discord allows 5 messages / 5 seconds per channel. Leave headroom so the
# trail never consumes the whole allowance that deletes and uploads need.
SEND_SPACING = 2.0
SEND_ATTEMPTS = 3

RED = 0xED4245
ORANGE = 0xE67E22
GREEN = 0x57F287
YELLOW = 0xFEE75C
BLURPLE = 0x5865F2
TEAL = 0x1ABC9C
GREY = 0x95A5A6


def _enabled():
    return (os.getenv("AUDIT_LOG_ENABLED", "1") or "").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _channel_id():
    try:
        return int(os.getenv("AUDIT_LOG_CHANNEL_ID", "") or DEFAULT_CHANNEL_ID)
    except (TypeError, ValueError):
        return DEFAULT_CHANNEL_ID


def _guild_filter():
    raw = os.getenv("AUDIT_LOG_GUILD_IDS", "")
    ids = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def _skip_other_bots():
    """Hide actions from other bots (default: show them, with their names)."""
    return (os.getenv("AUDIT_LOG_SKIP_OTHER_BOTS", "") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _retry_after(error, default=0.0):
    """Seconds Discord asked us to wait, from a 429 or a client-side limit."""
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
        return max(0.0, float(retry))
    except (TypeError, ValueError):
        return default


def _clip(value, limit=MAX_FIELD):
    text = str(value or "")
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "*(empty)*"


def _user(user):
    if user is None:
        return "Unknown"
    ident = getattr(user, "id", "?")
    display = (
        getattr(user, "global_name", None)
        or getattr(user, "name", None)
        or getattr(user, "display_name", None)
    )
    if display:
        return f"{display} (`{ident}`)"
    mention = getattr(user, "mention", None)
    return f"{mention} (`{ident}`)" if mention else f"`{ident}`"


class AuditTrail(commands.Cog):
    """A single, low-noise submission point for the owner's audit channel."""

    def __init__(self, bot):
        self.bot = bot
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._worker: asyncio.Task | None = None
        self._missing = False
        self._guilds = _guild_filter()

    async def cog_load(self):
        if _enabled():
            self._worker = asyncio.create_task(
                self._sender(), name="audit-trail-sender"
            )

    async def cog_unload(self):
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None

    # -- plumbing ----------------------------------------------------------
    def _wants(self, guild_id):
        if not _enabled():
            return False
        return not self._guilds or guild_id in self._guilds

    def _is_other_bot_activity(self, guild, actor, author):
        """True when another bot is the deleter or the message author.

        Other bots' self-deletes (OwO, YAGPDB, etc.) are shown by default with
        their names. Set AUDIT_LOG_SKIP_OTHER_BOTS=1 to hide that noise.
        """
        if not _skip_other_bots():
            return False
        if guild is None or guild.me is None:
            return False
        if not guild.me.guild_permissions.view_audit_log:
            # Without the audit log the deleter is unknown, so do not guess.
            return False
        me_id = getattr(getattr(self.bot, "user", None), "id", None)
        if actor is not None and getattr(actor, "bot", False):
            return getattr(actor, "id", None) != me_id
        if actor is None and author is not None and getattr(author, "bot", False):
            return getattr(author, "id", None) != me_id
        return False

    def _log(self, guild, title, color, fields, *, footer=None):
        if guild is None or not self._wants(guild.id):
            return
        embed = discord.Embed(
            title=title,
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        for name, value, inline in fields:
            if value is None or value == "":
                continue
            embed.add_field(name=name, value=_clip(value, MAX_FIELD), inline=inline)
        embed.set_footer(
            text=footer
            or f"{guild.name} • {guild.id}"
        )
        try:
            self._queue.put_nowait(embed)
        except asyncio.QueueFull:
            pass

    async def _audit_channel(self):
        channel = self.bot.get_channel(_channel_id())
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(_channel_id())
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if channel is None and not self._missing:
            self._missing = True
            print(
                f"[audit] audit channel {_channel_id()} is not visible to the bot; "
                "add the bot to that server or fix AUDIT_LOG_CHANNEL_ID",
                flush=True,
            )
        return channel

    async def _sender(self):
        await self.bot.wait_until_ready()
        channel = await self._audit_channel()
        if channel is not None:
            print(
                f"[audit] logging to #{getattr(channel, 'name', 'unknown')} "
                f"({channel.id}) in {getattr(channel.guild, 'name', 'unknown')}",
                flush=True,
            )
        while True:
            embed = await self._queue.get()
            try:
                for attempt in range(1, SEND_ATTEMPTS + 1):
                    channel = await self._audit_channel()
                    if channel is None:
                        break
                    try:
                        await channel.send(
                            embed=embed,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        status = getattr(error, "status", None)
                        limited = status == 429 or isinstance(
                            error, discord.RateLimited
                        )
                        if not limited:
                            detail = f"{type(error).__name__}"
                            if status is not None:
                                detail += f" {status}"
                            print(f"[audit] could not send log: {detail}")
                            break
                        if attempt == SEND_ATTEMPTS:
                            print(
                                "[audit] dropped a log entry after "
                                f"{SEND_ATTEMPTS} rate-limited attempts"
                            )
                            break
                        # Wait out the window Discord reported instead of
                        # discarding the entry the moment the bucket is dry.
                        wait = min(_retry_after(error, 5.0), 600.0)
                        print(f"[audit] rate limited; retrying in {wait:.1f}s")
                        await asyncio.sleep(wait)
            finally:
                self._queue.task_done()
            # Space sends out so a purge cannot trip the channel rate limit.
            await asyncio.sleep(SEND_SPACING)

    async def _audit_actor(self, guild, action, target_id=None):
        """Best-effort moderator attribution from Discord's audit log."""
        if guild is None or guild.me is None:
            return None
        if not guild.me.guild_permissions.view_audit_log:
            return None

        async def find():
            async for entry in guild.audit_logs(limit=6, action=action):
                target = None
                try:
                    target = entry.target
                except Exception:
                    target = None
                if target_id is None or getattr(target, "id", None) == target_id:
                    return entry
            return None

        try:
            entry = await asyncio.wait_for(find(), timeout=2.0)
        except (asyncio.TimeoutError, discord.HTTPException, discord.Forbidden):
            return None
        except Exception:
            return None
        if entry is None:
            return None
        return entry.user

    async def _message_delete_actor(self, guild, channel_id, author_id, action=None):
        """Who deleted the message: the moderator, a bot, or Discord AutoMod.

        A message deleted by its own author never appears in the audit log, so
        ``None`` means self-delete or AutoMod rather than "the bot did it".
        """
        if guild is None or guild.me is None:
            return None
        if not guild.me.guild_permissions.view_audit_log:
            return None
        action = action or discord.AuditLogAction.message_delete

        async def find():
            async for entry in guild.audit_logs(limit=12, action=action):
                extra = getattr(entry, "extra", None)
                channel = getattr(extra, "channel", None) if extra is not None else None
                if channel is not None and getattr(channel, "id", None) != channel_id:
                    continue
                target = getattr(entry, "target", None)
                if author_id is not None and getattr(target, "id", None) != author_id:
                    continue
                return entry
            return None

        try:
            entry = await asyncio.wait_for(find(), timeout=2.0)
        except (asyncio.TimeoutError, discord.HTTPException, discord.Forbidden):
            return None
        except Exception:
            return None
        return getattr(entry, "user", None) if entry is not None else None

    # -- messages ----------------------------------------------------------
    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None or payload.channel_id == _channel_id():
            return
        channel = self.bot.get_channel(payload.channel_id)
        message = payload.cached_message
        author = message.author if message is not None else None
        actor = None
        if self._wants(guild.id):
            actor = await self._message_delete_actor(
                guild, payload.channel_id,
                getattr(author, "id", None) if author is not None else None,
            )
        if self._is_other_bot_activity(guild, actor, author):
            return
        fields = [
            ("Channel", getattr(channel, "mention", None) or f"`{payload.channel_id}`", True),
            ("Message ID", f"`{payload.message_id}`", True),
        ]
        if message is not None:
            fields.insert(0, ("Author", _user(message.author), False))
            fields.append(("Content", f"```{_clip(message.content, 900)}```", False))
            if guild.me is not None and guild.me.guild_permissions.view_audit_log:
                fields.append((
                    "Deleted by",
                    _user(actor) if actor is not None else
                    "Not in the audit log (author self-delete or Discord AutoMod)",
                    False,
                ))
            else:
                fields.append((
                    "Deleted by",
                    "Unknown — give MidVox the View Audit Log permission",
                    False,
                ))
            if message.attachments:
                names = "\n".join(
                    f"• {att.filename}" for att in message.attachments[:5]
                )
                fields.append(("Attachments", names, False))
            fields.append(("Jump", f"[Open]({message.jump_url})", True))
            if message.author.bot:
                fields.append(("Note", "Message was authored by a bot", False))
        else:
            fields.append(
                ("Content", "*(message was not cached, so content is unavailable)*", False)
            )
        self._log(guild, "Message Deleted", RED, fields)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ):
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None or payload.channel_id == _channel_id():
            return
        channel = self.bot.get_channel(payload.channel_id)
        ids = list(payload.message_ids)
        preview = []
        for message in list(payload.cached_messages)[:10]:
            preview.append(f"• {message.author}: {_clip(message.content, 120)}")
        actor = None
        if self._wants(guild.id):
            actor = await self._message_delete_actor(
                guild, payload.channel_id, None,
                action=discord.AuditLogAction.message_bulk_delete,
            )
        if self._is_other_bot_activity(guild, actor, None):
            return
        fields = [
            ("Channel", getattr(channel, "mention", None) or f"`{payload.channel_id}`", True),
            ("Deleted", f"`{len(ids)}` messages", True),
        ]
        if guild.me is not None and guild.me.guild_permissions.view_audit_log:
            fields.append((
                "Deleted by",
                _user(actor) if actor is not None else
                "Not in the audit log (Discord AutoMod or pruning)",
                False,
            ))
        fields.append(("Preview", "\n".join(preview) or "*(not cached)*", False))
        self._log(
            guild,
            f"Bulk Message Delete ({len(ids)})",
            RED,
            fields,
        )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageEditEvent):
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if guild is None or payload.channel_id == _channel_id():
            return
        data = payload.data or {}
        if "content" not in data:
            # Discord fires this when it adds link embeds; content did not change.
            return
        after = data.get("content") or ""
        message = payload.cached_message
        before = message.content if message is not None else None
        if before == after:
            return
        channel = self.bot.get_channel(payload.channel_id)
        author = message.author if message is not None else data.get("author") or {}
        fields = [
            ("Author", _user(author) if not isinstance(author, dict) else _user(_FakeUser(author)), False),
            ("Channel", getattr(channel, "mention", None) or f"`{payload.channel_id}`", True),
            ("Before", f"```{_clip(before if before is not None else '(unknown)', 900)}```", False),
            ("After", f"```{_clip(after, 900)}```", False),
            ("Jump", f"https://discord.com/channels/{guild.id}/{payload.channel_id}/{payload.message_id}", True),
        ]
        self._log(guild, "Message Edited", YELLOW, fields)

    # -- membership --------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        self._log(
            member.guild,
            "Member Joined",
            GREEN,
            [
                ("Member", _user(member), False),
                ("Account created", discord.utils.format_dt(member.created_at, "R"), True),
            ],
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        actor = await self._audit_actor(
            member.guild, discord.AuditLogAction.kick, member.id
        )
        title = "Member Kicked" if actor is not None else "Member Left"
        fields = [("Member", _user(member), False)]
        if actor is not None:
            fields.append(("Moderator", _user(actor), False))
        self._log(member.guild, title, ORANGE, fields)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        actor = await self._audit_actor(guild, discord.AuditLogAction.ban, user.id)
        fields = [("User", _user(user), False)]
        if actor is not None:
            fields.append(("Moderator", _user(actor), False))
        self._log(guild, "Member Banned", RED, fields)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        actor = await self._audit_actor(guild, discord.AuditLogAction.unban, user.id)
        fields = [("User", _user(user), False)]
        if actor is not None:
            fields.append(("Moderator", _user(actor), False))
        self._log(guild, "Member Unbanned", GREEN, fields)

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ):
        if before.nick != after.nick:
            self._log(
                after.guild,
                "Nickname Changed",
                TEAL,
                [
                    ("Member", _user(after), False),
                    ("Before", _clip(before.nick or before.name, 400), True),
                    ("After", _clip(after.nick or after.name, 400), True),
                ],
            )
        added = [role for role in after.roles if role not in before.roles]
        removed = [role for role in before.roles if role not in after.roles]
        if added or removed:
            fields = [("Member", _user(after), False)]
            if added:
                fields.append(("Roles added", ", ".join(r.mention for r in added), False))
            if removed:
                fields.append(("Roles removed", ", ".join(r.mention for r in removed), False))
            self._log(after.guild, "Member Roles Updated", TEAL, fields)
        if before.timed_out_until != after.timed_out_until:
            if after.timed_out_until is None:
                self._log(
                    after.guild, "Timeout Removed", GREEN,
                    [("Member", _user(after), False)],
                )
            else:
                self._log(
                    after.guild, "Member Timed Out", ORANGE,
                    [
                        ("Member", _user(after), False),
                        ("Until", discord.utils.format_dt(after.timed_out_until, "F"), True),
                    ],
                )

    # -- server structure --------------------------------------------------
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        self._log(
            channel.guild,
            "Channel Created",
            GREEN,
            [
                ("Channel", f"{channel.mention} (`{channel.id}`)", False),
                ("Type", str(channel.type), True),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        self._log(
            channel.guild,
            "Channel Deleted",
            RED,
            [
                ("Channel", f"#{channel.name} (`{channel.id}`)", False),
                ("Type", str(channel.type), True),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ):
        changes = []
        if before.name != after.name:
            changes.append(("Name", f"`{before.name}` → `{after.name}`"))
        if getattr(before, "topic", None) != getattr(after, "topic", None):
            changes.append(("Topic", f"`{_clip(before.topic, 300)}` → `{_clip(after.topic, 300)}`"))
        if getattr(before, "slowmode_delay", None) != getattr(after, "slowmode_delay", None):
            changes.append(("Slowmode", f"{getattr(before, 'slowmode_delay', 0)}s → {getattr(after, 'slowmode_delay', 0)}s"))
        if not changes:
            return
        fields = [("Channel", f"{after.mention} (`{after.id}`)", False)]
        fields.extend((name, value, False) for name, value in changes)
        self._log(after.guild, "Channel Updated", TEAL, fields)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        self._log(
            role.guild,
            "Role Created",
            GREEN,
            [("Role", f"{role.mention} (`{role.id}`)", False)],
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        self._log(
            role.guild,
            "Role Deleted",
            RED,
            [("Role", f"@{role.name} (`{role.id}`)", False)],
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        changes = []
        if before.name != after.name:
            changes.append(("Name", f"`{before.name}` → `{after.name}`"))
        if before.colour != after.colour:
            changes.append(("Colour", f"`{before.colour}` → `{after.colour}`"))
        if before.hoist != after.hoist:
            changes.append(("Hoisted", f"{before.hoist} → {after.hoist}"))
        if before.mentionable != after.mentionable:
            changes.append(("Mentionable", f"{before.mentionable} → {after.mentionable}"))
        if before.permissions != after.permissions:
            changed = bin(
                before.permissions.value ^ after.permissions.value
            ).count("1")
            changes.append(("Permissions", f"{changed} permission(s) changed"))
        if not changes:
            return
        fields = [("Role", f"{after.mention} (`{after.id}`)", False)]
        fields.extend((name, value, False) for name, value in changes)
        self._log(after.guild, "Role Updated", TEAL, fields)

    # -- commands ----------------------------------------------------------
    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context):
        if ctx.guild is None:
            return
        command = getattr(ctx.command, "qualified_name", None) or "unknown"
        self._log(
            ctx.guild,
            "Command Used",
            BLURPLE,
            [
                ("Command", f"`{command}`", True),
                ("User", _user(ctx.author), True),
                ("Channel", getattr(ctx.channel, "mention", None) or "DM", True),
                ("Message", f"```{_clip(ctx.message.content, 900)}```", False),
            ],
        )

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        if interaction.guild is None:
            return
        name = getattr(command, "qualified_name", None) or getattr(command, "name", "unknown")
        self._log(
            interaction.guild,
            "Slash Command Used",
            BLURPLE,
            [
                ("Command", f"`/{name}`", True),
                ("User", _user(interaction.user), True),
                ("Channel", getattr(interaction.channel, "mention", None) or "unknown", True),
            ],
        )


class _FakeUser:
    """Minimal adapter so an author dict can be formatted like a user."""

    def __init__(self, data):
        self.id = data.get("id", "?")
        self.name = data.get("username") or data.get("global_name") or "Unknown"
        self.mention = f"<@{self.id}>"


async def setup(bot):
    await bot.add_cog(AuditTrail(bot))
