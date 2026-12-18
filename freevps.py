"""Free VPS claim workflow (ticket -> invites -> OS -> vouch -> auto-create) and invite tracking.

Plugs into the existing bot: uses storage.py (SQLite), docker_utils.create_vps and views.vps_embed.
All settings live in config.py / .env (TICKET_*, VOUCH_CHANNEL_ID, INVITE_TIERS, MINIMUM_VOUCH_LENGTH ...).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

import docker_utils as du
import storage
import views
from config import (
    FALCON_BOT_ID, FALCON_COMMAND, FALCON_INVITE_REGEX, FALCON_WAIT_SECONDS, FREE_VPS_NODE, FREE_VPS_ONLY_IF_NO_VPS,
    INVITE_MIN_ACCOUNT_AGE_DAYS, INVITE_SOURCE, INVITE_TIERS, MAX_VPS_PER_USER, MINIMUM_VOUCH_LENGTH, OS_IMAGES,
    TICKET_CATEGORY_ID, TICKET_CHANNEL_PREFIX, VOUCH_CHANNEL_ID, VOUCH_HISTORY_LIMIT, free_tier_for,
)

log = logging.getLogger("apex.freevps")

LIFETIME_MSG = "♾️ This VPS is **LIFETIME** — no monthly renewals or payments, ever."
WAIT_MSG = ("⏳ **Please wait 5 to 10 minutes before logging in/using it, because Docker is being supported "
            "and it takes some time to get initialized.**")


def spec_line(spec: Dict) -> str:
    return f"🧠 **{spec['ram']} GB** RAM · ⚡ **{spec['cpu']} vCPU** · 💾 **{spec['disk']} GB** storage"


# ══════════════════════════════════════════════════════════════════════════
#  Invite tracking
# ══════════════════════════════════════════════════════════════════════════
class InviteTracker(commands.Cog):
    """Works out which invite a new member used by diffing guild.invites() before/after the join."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # guild_id -> code -> (uses, inviter_id, max_uses)
        self.cache: Dict[int, Dict[str, Tuple[int, int, int]]] = {}
        self.deleted: Dict[int, list] = {}
        self.locks: Dict[int, asyncio.Lock] = {}

    async def _fetch(self, guild: discord.Guild) -> Optional[Dict[str, Tuple[int, int, int]]]:
        try:
            invs = await guild.invites()
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Cannot read invites of %s — give the bot the 'Manage Server' permission.", guild.name)
            return None
        return {i.code: (i.uses or 0, i.inviter.id if i.inviter else 0, i.max_uses or 0) for i in invs}

    async def _snapshot(self, guild: discord.Guild) -> None:
        data = await self._fetch(guild)
        if data is not None:
            self.cache[guild.id] = data

    @commands.Cog.listener()
    async def on_ready(self):
        for g in self.bot.guilds:
            await self._snapshot(g)
        log.info("Invite tracker ready for %d guild(s)", len(self.bot.guilds))

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        await self._snapshot(guild)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        if invite.guild:
            self.cache.setdefault(invite.guild.id, {})[invite.code] = (
                invite.uses or 0, invite.inviter.id if invite.inviter else 0, invite.max_uses or 0)

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        if not invite.guild:
            return
        old = self.cache.get(invite.guild.id, {}).pop(invite.code, None)
        # a limited-use invite is deleted right after its last use: remember it for the join handler
        # (expired / manually deleted invites are NOT remembered, so they can never be mis-attributed)
        if old and old[2] and old[0] + 1 >= old[2]:
            self.deleted.setdefault(invite.guild.id, []).append((invite.code, old, time.time()))

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        guild = member.guild
        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            old = self.cache.get(guild.id, {})
            new = await self._fetch(guild)
            if new is None:
                return
            used: Optional[Tuple[str, int]] = None
            grown = [(c, v[1]) for c, v in new.items() if v[0] > old.get(c, (0, 0, 0))[0]]
            if len(grown) == 1:
                used = grown[0]
            elif not grown:  # single-use / max-use invite that vanished on its last use
                now = time.time()
                gone = [(c, v[1]) for c, v, ts in self.deleted.get(guild.id, []) if now - ts < 15 and c not in new]
                gone += [(c, v[1]) for c, v in old.items() if c not in new and v[2] and v[0] + 1 >= v[2]
                         and c not in [g[0] for g in gone]]
                if len(gone) == 1:
                    used = gone[0]
            self.cache[guild.id] = new
            self.deleted[guild.id] = [d for d in self.deleted.get(guild.id, []) if time.time() - d[2] < 15]
        if not used:
            return
        code, inviter_id = used
        if not inviter_id or inviter_id == member.id:
            return
        age_days = (datetime.now(timezone.utc) - member.created_at).days
        fake = INVITE_MIN_ACCOUNT_AGE_DAYS > 0 and age_days < INVITE_MIN_ACCOUNT_AGE_DAYS
        storage.inv_record_join(guild.id, member.id, inviter_id, code, fake)
        log.info("%s joined via %s (inviter %s)%s", member, code, inviter_id, " [too-new account]" if fake else "")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if not member.bot:
            storage.inv_record_leave(member.guild.id, member.id)


# ══════════════════════════════════════════════════════════════════════════
#  Reading the Falcon bot's "-i" answer
# ══════════════════════════════════════════════════════════════════════════
_NOISE = re.compile(r"<a?:\w+:\d+>|<@[!&]?\d+>|<#\d+>|<t:\d+(?::\w)?>|https?://\S+")
_MD = re.compile(r"[*_`~|>]")


def message_text(m: discord.Message) -> str:
    """content + every embed part of a message, as one string."""
    parts = [m.content or ""]
    for e in m.embeds:
        parts += [e.title or "", e.description or "", e.footer.text if e.footer else "", e.author.name if e.author else ""]
        for f in e.fields:
            parts += [f.name or "", f.value or ""]
    return "\n".join(p for p in parts if p)


def parse_invite_count(text: str) -> Optional[int]:
    """Pulls the total invite number out of Falcon's reply. A custom regex (FALCON_INVITE_REGEX) wins."""
    t = _MD.sub("", _NOISE.sub(" ", text or "")).replace(",", "")
    if FALCON_INVITE_REGEX:
        try:
            m = re.search(FALCON_INVITE_REGEX, t, re.I | re.S)
            if m:
                return int(m.group(1))
        except (re.error, IndexError, ValueError):
            log.warning("FALCON_INVITE_REGEX is invalid or has no capture group")
    patterns = (
        r"\btotal\s*(?:invites?)?\s*[:=\-–—]?\s*(\d+)",   # "Total invites: 7"
        r"\binvites?\s*[:=\-–—]\s*(\d+)",                 # "Invites: 7"
        r"(\d+)\s+(?:total\s+)?invites?\b",               # "7 invites"
        r"\binvites?\s+(\d+)\b",                          # "Invites 7"
        r"\bhas\s+(?:invited\s+)?(\d+)\b",                # "has invited 7 people"
        r"\b(?:effective|real|valid|regular)\s*[:=\-–—]?\s*(\d+)",
    )
    for pat in patterns:
        m = re.search(pat, t, re.I)
        if m:
            return int(m.group(1))
    return None


# ══════════════════════════════════════════════════════════════════════════
#  Free VPS claim panel (OS dropdown + Verify Vouch button)
# ══════════════════════════════════════════════════════════════════════════
class FreeClaimView(views._OwnedView):
    def __init__(self, cog: "FreeVpsCog", user: discord.abc.User, started_at: float, count: int = 0):
        super().__init__(user.id, timeout=storage.FREE_PENDING_TTL)
        self.cog, self.user, self.started_at, self.count = cog, user, started_at, count
        self.os_key: Optional[str] = None
        self.busy = False
        self.message: Optional[discord.Message] = None
        self.sel = discord.ui.Select(
            placeholder="🐧 Step 1 — choose your operating system…", row=0,
            options=[discord.SelectOption(label=i["label"], value=k, emoji="🐧") for k, i in OS_IMAGES.items()][:25])
        self.sel.callback = self._os_picked
        self.add_item(self.sel)
        self.verify = discord.ui.Button(label="Verify Vouch & Create VPS", style=discord.ButtonStyle.success, emoji="✅", row=1)
        self.verify.callback = self._verify
        self.add_item(self.verify)

    def _set_disabled(self, value: bool) -> None:
        for child in self.children:
            child.disabled = value

    async def on_timeout(self) -> None:
        self.cog.panels.pop(self.user.id, None)
        self._set_disabled(True)
        if self.message:
            try:
                await self.message.edit(content="⌛ This free-VPS session expired. Type **free vps** again to restart.", view=self)
            except discord.HTTPException:
                pass

    async def _os_picked(self, interaction: discord.Interaction):
        self.os_key = self.sel.values[0]
        await interaction.response.send_message(
            f"🐧 OS set to **{OS_IMAGES[self.os_key]['label']}**. Now post your vouch in <#{VOUCH_CHANNEL_ID}> "
            "and press **Verify Vouch & Create VPS**.", ephemeral=True)

    async def _verify(self, interaction: discord.Interaction):
        if self.busy:
            return await interaction.response.send_message("⏳ Already working on it — please wait.", ephemeral=True)
        if not self.os_key:
            return await interaction.response.send_message("🐧 Pick your operating system first (the dropdown).", ephemeral=True)
        self.busy = True
        keep_busy = False
        try:
            keep_busy = await self.cog.verify_and_create(interaction, self)
        except Exception:
            log.exception("free vps verify crashed")
            storage.free_claim_release(self.user.id)
            try:
                await interaction.followup.send("❌ Something went wrong. Nothing was created — press the button again.", ephemeral=True)
            except discord.HTTPException:
                pass
        finally:
            self.busy = keep_busy  # stay locked after success so a late double-click does nothing


# ══════════════════════════════════════════════════════════════════════════
#  Cog: trigger, checks, vouch verification, provisioning
# ══════════════════════════════════════════════════════════════════════════
class FreeVpsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.panels: Dict[int, FreeClaimView] = {}
        self.last_reply: Dict[int, float] = {}
        self.awaiting: Dict[int, Dict] = {}           # user_id -> {"channel": id, "ts": t}  (waiting for the user to run -i)
        self.last_cmd: Dict[int, Tuple[int, float]] = {}  # channel_id -> (author_id, ts) of the last exact "-i"
        self.last_falcon: Dict = {}                   # for /freevps falcontest

    # ── helpers ──
    @staticmethod
    def is_ticket(ch) -> bool:
        if not isinstance(ch, discord.TextChannel):
            return False
        if TICKET_CATEGORY_ID and ch.category_id == TICKET_CATEGORY_ID:
            return True
        return bool(TICKET_CHANNEL_PREFIX) and ch.name.lower().startswith(TICKET_CHANNEL_PREFIX.lower())

    @staticmethod
    def tiers_text() -> str:
        return "\n".join(f"**{n} invites** → {spec_line(s)}" for n, s in sorted(INVITE_TIERS.items()))

    @staticmethod
    def is_falcon(m: discord.Message) -> bool:
        if not m.author.bot or m.webhook_id:
            return False
        if FALCON_BOT_ID:
            return m.author.id == FALCON_BOT_ID
        return m.author.name.lower().startswith("falcon")

    @staticmethod
    def blocked_by_existing_vps(user: discord.abc.User) -> Optional[str]:
        """Free VPS is only for people without a VPS (admins exempt so they can test)."""
        if views.is_admin_id(user.id):
            return None
        mine = storage.get_user_vps(user.id)
        if FREE_VPS_ONLY_IF_NO_VPS and mine:
            return "❌ You already have a VPS, so you can't claim a free one. The free VPS is only for people who don't have one yet."
        if len(mine) >= MAX_VPS_PER_USER:
            return f"❌ You already have the maximum of {MAX_VPS_PER_USER} VPS."
        return None

    async def find_vouch(self, guild: discord.Guild, user_id: int, since: float) -> Optional[discord.Message]:
        """A message by THIS user id in the vouch channel, posted after the claim started, long enough."""
        ch = guild.get_channel(VOUCH_CHANNEL_ID)
        if ch is None:
            try:
                ch = await guild.fetch_channel(VOUCH_CHANNEL_ID)
            except discord.HTTPException:
                return None
        after = datetime.fromtimestamp(since, tz=timezone.utc) - timedelta(seconds=2)
        async for msg in ch.history(limit=VOUCH_HISTORY_LIMIT, after=after, oldest_first=False):
            if msg.author.id == user_id and len((msg.content or "").strip()) >= MINIMUM_VOUCH_LENGTH:
                return msg
        return None

    # ── message router ──
    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if not m.guild:
            return
        try:
            if INVITE_SOURCE == "falcon" and self.is_falcon(m):
                if self.is_ticket(m.channel):
                    await self.handle_falcon_reply(m)
                return
            if m.author.bot:
                return
            text = (m.content or "").strip().lower()
            if INVITE_SOURCE == "falcon" and text == FALCON_COMMAND.lower() and self.is_ticket(m.channel):
                self.last_cmd[m.channel.id] = (m.author.id, time.time())  # exact "-i" only: no arguments, so nobody can read another user's count
                return
            if "free vps" not in text or not self.is_ticket(m.channel):
                return  # completely ignored outside ticket channels
            now = time.time()
            if now - self.last_reply.get(m.author.id, 0) < 15:  # anti-spam
                return
            self.last_reply[m.author.id] = now
            await self.start_claim(m)
        except Exception:
            log.exception("free vps listener failed")

    # ── step 1: trigger ──
    async def start_claim(self, m: discord.Message) -> None:
        user, guild = m.author, m.guild
        if not VOUCH_CHANNEL_ID:
            return await m.reply("⚠️ Free VPS isn't configured yet (admin: set `VOUCH_CHANNEL_ID`).", mention_author=False)

        claim = storage.free_claim_get(user.id)
        if claim and claim["status"] == "done":
            return await m.reply(f"❌ {user.mention} you already claimed your free VPS (`{claim['vps_name']}`). "
                                 "It's one free VPS per person.", mention_author=False)
        if claim and claim["status"] == "creating" and time.time() - claim["updated_at"] < storage.FREE_CREATING_TTL:
            return await m.reply("⏳ Your VPS is being created right now — please wait.", mention_author=False)
        why = self.blocked_by_existing_vps(user)
        if why:
            return await m.reply(why, mention_author=False)

        if INVITE_SOURCE == "falcon":
            self.awaiting[user.id] = {"channel": m.channel.id, "ts": time.time()}
            return await m.reply(
                f"🎁 {user.mention} let's check your invites! Please type **`{FALCON_COMMAND}`** in this channel now "
                f"(just that, nothing else). I'll read Falcon's answer — you have {FALCON_WAIT_SECONDS // 60} minutes.\n\n"
                f"{self.tiers_text()}", mention_author=False)

        count = storage.inv_count(guild.id, user.id)
        await self.offer(m.channel, user, count, reply_to=m)

    # ── step 1b: Falcon answered ──
    async def handle_falcon_reply(self, m: discord.Message) -> None:
        text = message_text(m)
        if "invit" not in text.lower():
            return  # not an invite answer
        parsed = parse_invite_count(text)
        self.last_falcon = {"channel": m.channel.id, "text": text[:1500], "parsed": parsed, "ts": time.time()}
        log.info("Falcon reply in %s -> parsed=%s | %r", m.channel, parsed, text[:300])

        # who ran -i? the message Falcon replied to, else the last exact "-i" in this channel
        uid = None
        ref = m.reference.resolved if m.reference else None
        if isinstance(ref, discord.Message) and (ref.content or "").strip().lower() == FALCON_COMMAND.lower():
            uid = ref.author.id
        else:
            lc = self.last_cmd.get(m.channel.id)
            if lc and time.time() - lc[1] <= 25:
                uid = lc[0]
        if uid is None:
            return
        aw = self.awaiting.get(uid)
        if not aw or aw["channel"] != m.channel.id or time.time() - aw["ts"] > FALCON_WAIT_SECONDS:
            return
        self.awaiting.pop(uid, None)
        self.last_cmd.pop(m.channel.id, None)
        member = m.guild.get_member(uid)
        if member is None:
            try:
                member = await m.guild.fetch_member(uid)
            except discord.HTTPException:
                return
        if parsed is None:
            return await m.channel.send(
                f"⚠️ {member.mention} I couldn't read the number from Falcon's answer. Staff can fix this: "
                "run `/freevps falcontest` (shows what I read) or give you bonus invites with `/freevps addinvites`.")
        # claim state / VPS may have changed while waiting
        why = self.blocked_by_existing_vps(member)
        if why:
            return await m.channel.send(f"{member.mention} {why}")
        await self.offer(m.channel, member, parsed + storage.inv_bonus(member.id))

    # ── step 2: tier + panel ──
    async def offer(self, channel: discord.TextChannel, user: discord.abc.User, count: int,
                    reply_to: Optional[discord.Message] = None) -> None:
        async def say(**kw):
            if reply_to is not None:
                return await reply_to.reply(mention_author=False, **kw)
            return await channel.send(**kw)

        got = free_tier_for(count)
        if not got:
            lowest = min(INVITE_TIERS)
            e = discord.Embed(title="🎁 Free VPS — not enough invites yet", color=0xE67E22, description=(
                f"{user.mention} you have **{count}** invite(s).\n"
                f"You need **{lowest - count}** more to unlock the first reward ({lowest} invites).\n\n{self.tiers_text()}"))
            return await say(embed=e)

        need, spec = got
        state, row = storage.free_claim_start(user.id, channel.id, need)
        if state == "done":
            return await say(content="❌ You already claimed your free VPS.")
        if state == "creating":
            return await say(content="⏳ Your VPS is being created right now — please wait.")
        if state == "active" and user.id in self.panels:
            return await say(content="⚠️ You already have an active free-VPS session — use the buttons on my earlier message "
                                     "(it expires after 30 minutes).")

        # "new", or "active" but the panel died with a bot restart -> (re)send the panel, keep the original start time
        old = self.panels.pop(user.id, None)
        if old:
            old.stop()
        started_at = float(row["started_at"])
        e = discord.Embed(title="🎁 Free VPS unlocked!", color=0x2ECC71, description=(
            f"Thank you for inviting **{count}** people, {user.mention}! 💚\n"
            f"You qualified for the **{need}-invite** reward:\n{spec_line(spec)}\n\n"
            f"**How to claim:**\n"
            f"1️⃣ Post a vouch (at least {MINIMUM_VOUCH_LENGTH} characters) in <#{VOUCH_CHANNEL_ID}>\n"
            f"2️⃣ Choose your operating system below\n"
            f"3️⃣ Press **Verify Vouch & Create VPS**\n\n{LIFETIME_MSG}"))
        e.set_footer(text="Docker • Shared IPv4 • Full root • Free session expires in 30 minutes")
        view = FreeClaimView(self, user, started_at, count)
        view.message = await channel.send(content=user.mention, embed=e, view=view)
        self.panels[user.id] = view

    # ── step 3+4: verify + create ──
    async def verify_and_create(self, interaction: discord.Interaction, view: FreeClaimView) -> bool:
        """Returns True when a VPS was created (panel stays locked)."""
        user, guild, channel = view.user, interaction.guild, interaction.channel
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            vouch = await self.find_vouch(guild, user.id, view.started_at)
        except (discord.Forbidden, AttributeError):
            await interaction.followup.send(f"⚠️ I can't read <#{VOUCH_CHANNEL_ID}>. Please tell staff to give me "
                                            "**View Channel + Read Message History** there.", ephemeral=True)
            return False
        if vouch is None:
            await interaction.followup.send(
                f"❌ I couldn't find your vouch yet. Please post it in <#{VOUCH_CHANNEL_ID}> "
                f"(at least {MINIMUM_VOUCH_LENGTH} characters, written **by you**, after this session started), "
                "then press the button again.", ephemeral=True)
            return False

        if not storage.free_claim_lock(user.id):  # atomic: a second click / second session loses here
            await interaction.followup.send("⏳ Your claim is already being processed (or was completed).", ephemeral=True)
            return False

        # re-check right before creating
        count = view.count if INVITE_SOURCE == "falcon" else storage.inv_count(guild.id, user.id)
        got = free_tier_for(count)
        if not got:
            storage.free_claim_release(user.id)
            await interaction.followup.send("❌ Your invite count is below the first tier. Invite more people and type **free vps** again.", ephemeral=True)
            return False
        need, spec = got
        why = self.blocked_by_existing_vps(user)
        if why:
            storage.free_claim_release(user.id)
            await interaction.followup.send(why, ephemeral=True)
            return False
        if user.id in self.bot.deploying:
            storage.free_claim_release(user.id)
            await interaction.followup.send("⏳ Another deployment is running for you. Try again in a minute.", ephemeral=True)
            return False

        node = FREE_VPS_NODE if FREE_VPS_NODE and storage.get_node(FREE_VPS_NODE) else storage.local_node()["name"]
        os_label = OS_IMAGES[view.os_key]["label"]
        await interaction.followup.send("✅ Vouch verified — creating your VPS now!", ephemeral=True)
        view._set_disabled(True)
        try:
            await interaction.message.edit(view=view)
        except discord.HTTPException:
            pass
        status = await channel.send(f"{user.mention} ✅ **Vouch verified — thank you!**\n"
                                   f"⚙️ Creating your **{spec['ram']}GB / {spec['cpu']} vCPU / {spec['disk']}GB** · `{os_label}`…")

        async def progress(msg: str):  # channel message (bot token) -> no 15-minute interaction-token limit
            try:
                await status.edit(content=f"{user.mention} ⚙️ Creating your VPS · `{os_label}`\n{msg}")
            except discord.HTTPException:
                pass

        self.bot.deploying.add(user.id)
        try:
            ok, info, err = await du.create_vps(node, user.id, spec["ram"], spec["cpu"], spec["disk"], view.os_key, progress)
        except Exception as ex:
            log.exception("free vps create crashed")
            ok, info, err = False, {}, f"Internal error: {ex}"
        finally:
            self.bot.deploying.discard(user.id)

        if not ok:
            storage.free_claim_release(user.id)  # claim stays usable: they can retry
            view._set_disabled(False)
            try:
                await interaction.message.edit(view=view)
            except discord.HTTPException:
                pass
            try:
                await status.edit(content=f"{user.mention} ❌ **Creating your VPS failed** (your claim is still valid — press "
                                          f"**Verify** again, or ask staff):\n```{err[-700:]}```")
            except discord.HTTPException:
                pass
            return False

        try:
            storage.add_vps(user.id, info)
        except Exception:
            log.exception("could not save free VPS %s", info.get("container_name"))
        storage.free_claim_done(user.id, info["container_name"])
        self.panels.pop(user.id, None)
        view.stop()

        dm = views.vps_embed(info, "running", show_password=True)
        dm.title = f"🎁 Your FREE VPS is ready — {info['container_name']}"
        dm.description = f"{LIFETIME_MSG}\n\n{WAIT_MSG}"
        dm.add_field(name="🖥️ System", value=f"```{info.get('fetch_output', '')[:900]}```", inline=False)
        sent_dm = True
        try:
            await user.send(embed=dm)
        except discord.HTTPException:  # closed DMs
            sent_dm = False
        where = ("📩 Your login details were sent to your **DMs**." if sent_dm else
                 "⚠️ I couldn't DM you (DMs closed). Press **Details** below — only you can see the login there.")
        try:
            await status.edit(
                content=(f"{user.mention} 🎉 **Your free VPS `{info['container_name']}` is created!**\n{where}\n\n"
                         f"{LIFETIME_MSG}\n{WAIT_MSG}"),
                embed=views.vps_embed(info, "running"), view=views.vps_control_view(info))
        except discord.HTTPException:
            # ticket deleted meanwhile: the VPS is saved, the user can always use /myvps
            log.warning("ticket message gone for %s; VPS %s is saved", user, info["container_name"])
        return True

    # ── commands ──
    @commands.guild_only()
    @commands.hybrid_command(name="invites", description="Show your invite count and the VPS reward you have unlocked")
    @app_commands.describe(user="Check someone else (default: you)")
    async def invites(self, ctx: commands.Context, user: Optional[discord.Member] = None):
        user = user or ctx.author
        if INVITE_SOURCE == "falcon":
            bonus = storage.inv_bonus(user.id)
            return await ctx.send(
                f"👥 Invites are read from **Falcon**: open a ticket, say **free vps**, then type `{FALCON_COMMAND}`.\n"
                + (f"➕ You also have **{bonus:+d}** bonus invite(s) from staff.\n" if bonus else "")
                + f"\n{self.tiers_text()}", ephemeral=True)
        b = storage.inv_breakdown(ctx.guild.id, user.id)
        got = free_tier_for(b["total"])
        nxt = next((n for n in sorted(INVITE_TIERS) if n > b["total"]), None)
        lines = [f"👥 **{b['total']}** valid invite(s) — {b['valid']} joined & still here"
                 + (f", {b['bonus']:+d} bonus" if b["bonus"] else "")
                 + f"\n🚪 {b['left']} left the server · 🕒 {b['fake']} too-new account(s) (not counted)"]
        lines.append(f"🎁 Unlocked: {spec_line(got[1])}" if got else "🎁 No reward unlocked yet.")
        if nxt:
            lines.append(f"➡️ {nxt - b['total']} more invite(s) for the {nxt}-invite reward.")
        await ctx.send("\n".join(lines), ephemeral=True)

    @commands.guild_only()
    @commands.hybrid_group(name="freevps", description="Free VPS admin tools")
    async def freevps(self, ctx: commands.Context):
        await ctx.send("Use `/freevps addinvites`, `/freevps reset` or `/freevps falcontest`.", ephemeral=True)

    @freevps.command(name="addinvites", description="[Admin] Add or remove bonus invites for a user")
    @app_commands.describe(user="The user", amount="Positive to add, negative to remove")
    async def addinvites(self, ctx: commands.Context, user: discord.Member, amount: int):
        if not views.is_admin_id(ctx.author.id):
            return await ctx.send("❌ Admins only.", ephemeral=True)
        total = storage.inv_adjust(user.id, amount)
        await ctx.send(f"✅ {user.mention} now has **{total:+d}** bonus invite(s) (added on top of Falcon's count).", ephemeral=True)

    @freevps.command(name="reset", description="[Admin] Let a user claim a free VPS again")
    @app_commands.describe(user="The user")
    async def reset(self, ctx: commands.Context, user: discord.Member):
        if not views.is_admin_id(ctx.author.id):
            return await ctx.send("❌ Admins only.", ephemeral=True)
        self.panels.pop(user.id, None)
        self.awaiting.pop(user.id, None)
        await ctx.send("✅ Claim reset." if storage.free_claim_reset(user.id) else "ℹ️ That user has no claim.", ephemeral=True)

    @freevps.command(name="falcontest", description="[Admin] Show how I read Falcon's last invite answer")
    async def falcontest(self, ctx: commands.Context):
        if not views.is_admin_id(ctx.author.id):
            return await ctx.send("❌ Admins only.", ephemeral=True)
        lf = self.last_falcon
        if not lf:
            return await ctx.send(f"ℹ️ No Falcon answer seen yet. In a ticket run `{FALCON_COMMAND}` and try again.", ephemeral=True)
        await ctx.send(f"**Parsed invites:** `{lf['parsed']}`\n**Raw text I read:**\n```{lf['text'][:1500]}```"
                       "If the number is wrong or `None`, set `FALCON_INVITE_REGEX` in `.env` (one capture group around the number).",
                       ephemeral=True)
