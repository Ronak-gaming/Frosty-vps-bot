"""Administrator VPS purge system: /admin purgeall, /admin purgeinactive and the improved /admin vpslist.

Safety rules implemented here:
  * Only containers that are registered in the bot's own `vps` table are ever touched, and only if they carry the
    `frosty.vps` label (or the bot's own `vps-<id>-<hex>` name pattern). No prune, no wildcard, no `docker rm $(docker ps)`.
  * A database record is removed only AFTER its container is confirmed gone. Failed or skipped items keep their record.
  * Discord lookups that fail for any reason are UNKNOWN and never eligible for deletion.
  * Only one purge can run at a time. Every item is written to the `purge_audit` table.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import discord

import docker_utils as du
import storage
import views
from config import BOT_BRAND, BOT_VERSION, SYNC_GUILD_ID

log = logging.getLogger("apex.purge")

ACTIVE, LEFT, DELETED, UNKNOWN = "ACTIVE", "LEFT", "DELETED", "UNKNOWN"
ICON = {ACTIVE: "🟢", LEFT: "🔴", DELETED: "⚫", UNKNOWN: "🟡"}
LABEL = {ACTIVE: "Active member", LEFT: "Left server", DELETED: "Deleted account", UNKNOWN: "Unverified"}
ELIGIBLE = (LEFT, DELETED)

DISCORD_CALL_TIMEOUT = 20
DISCORD_CONCURRENCY = 4
CONFIRM_TIMEOUT = 120
PURGE_ALL_PHRASE = "PURGE ALL"
BOT_NAME_RE = re.compile(r"^vps-\d+-[0-9a-f]+$")
DELETED_NAME_RE = re.compile(r"^(deleted_user_[0-9a-f]+|deleted user [0-9a-f]+)$", re.IGNORECASE)


# ═══════════════════════════ single-purge guard ══════════════════════════
_active: Optional[Dict[str, Any]] = None  # only touched from the event loop, no await between check and set


def active_purge() -> Optional[Dict[str, Any]]:
    return _active


def _acquire(admin_id: int, command: str) -> bool:
    global _active
    if _active is not None:
        return False
    _active = {"admin": admin_id, "command": command, "since": time.time()}
    return True


def _release() -> None:
    global _active
    _active = None


def _busy_text() -> str:
    a = _active or {}
    return (f"⏳ A purge (`{a.get('command', '?')}`, started by <@{a.get('admin', 0)}>) is already running. "
            "Wait until it finishes.")


# ═══════════════════════════ Discord membership ══════════════════════════
@dataclass
class OwnerInfo:
    uid: str
    status: str
    name: str = ""
    reason: str = ""


def resolve_guild(bot: discord.Client, ctx_guild: Optional[discord.Guild]) -> Tuple[Optional[discord.Guild], str]:
    """The server whose membership decides ACTIVE/LEFT. SYNC_GUILD_ID wins when set."""
    if SYNC_GUILD_ID:
        g = bot.get_guild(SYNC_GUILD_ID)
        if g is None:
            return None, f"The configured server (SYNC_GUILD_ID {SYNC_GUILD_ID}) is not visible to the bot."
        if ctx_guild is not None and ctx_guild.id != SYNC_GUILD_ID:
            return None, f"Run this command inside the configured server ({g.name})."
        return g, ""
    if ctx_guild is not None:
        return ctx_guild, ""
    if len(bot.guilds) == 1:
        return bot.guilds[0], ""
    return None, "Run this command inside your Discord server (the bot cannot tell which server to check)."


async def classify_owner(bot: discord.Client, guild: Optional[discord.Guild], owner_id: str) -> OwnerInfo:
    """Authoritative HTTP lookups only (never the cache). Any doubt -> UNKNOWN."""
    uid_s = str(owner_id)
    if guild is None:
        return OwnerInfo(uid_s, UNKNOWN, reason="no server to check")
    try:
        uid = int(uid_s)
    except ValueError:
        return OwnerInfo(uid_s, UNKNOWN, reason="owner id is not numeric")
    if uid <= 0:
        return OwnerInfo(uid_s, UNKNOWN, reason="invalid owner id")

    try:
        m = await asyncio.wait_for(guild.fetch_member(uid), DISCORD_CALL_TIMEOUT)
        return OwnerInfo(uid_s, ACTIVE, name=m.name)
    except discord.NotFound as e:
        if getattr(e, "code", 0) != 10007:  # 10007 = Unknown Member. Anything else (e.g. unknown guild) is not proof.
            return OwnerInfo(uid_s, UNKNOWN, reason=f"member lookup: NotFound code {getattr(e, 'code', '?')}")
    except discord.Forbidden:
        return OwnerInfo(uid_s, UNKNOWN, reason="member lookup: missing permissions")
    except discord.HTTPException as e:
        return OwnerInfo(uid_s, UNKNOWN, reason=f"member lookup: HTTP {getattr(e, 'status', '?')}")
    except asyncio.TimeoutError:
        return OwnerInfo(uid_s, UNKNOWN, reason="member lookup: timeout")
    except Exception as e:  # network errors, anything unexpected
        return OwnerInfo(uid_s, UNKNOWN, reason=f"member lookup: {type(e).__name__}")

    # Not a member of this server: does the account itself still exist?
    try:
        u = await asyncio.wait_for(bot.fetch_user(uid), DISCORD_CALL_TIMEOUT)
    except discord.NotFound as e:
        if getattr(e, "code", 0) == 10013:  # Unknown User
            return OwnerInfo(uid_s, DELETED, reason="account does not exist")
        return OwnerInfo(uid_s, UNKNOWN, reason=f"user lookup: NotFound code {getattr(e, 'code', '?')}")
    except discord.Forbidden:
        return OwnerInfo(uid_s, UNKNOWN, reason="user lookup: missing permissions")
    except discord.HTTPException as e:
        return OwnerInfo(uid_s, UNKNOWN, reason=f"user lookup: HTTP {getattr(e, 'status', '?')}")
    except asyncio.TimeoutError:
        return OwnerInfo(uid_s, UNKNOWN, reason="user lookup: timeout")
    except Exception as e:
        return OwnerInfo(uid_s, UNKNOWN, reason=f"user lookup: {type(e).__name__}")
    if DELETED_NAME_RE.match(u.name or ""):  # Discord renames deleted accounts to deleted_user_<hex>
        return OwnerInfo(uid_s, DELETED, name=u.name, reason="account was deleted (anonymised by Discord)")
    return OwnerInfo(uid_s, LEFT, name=u.name, reason="account exists, not a member of this server")


async def classify_many(bot: discord.Client, guild: Optional[discord.Guild], owner_ids: List[str]) -> Dict[str, OwnerInfo]:
    sem = asyncio.Semaphore(DISCORD_CONCURRENCY)

    async def one(oid: str) -> OwnerInfo:
        async with sem:
            res = await classify_owner(bot, guild, oid)
            await asyncio.sleep(0.05)  # gentle pacing on top of discord.py's own rate-limit handling
            return res

    ids = sorted(set(str(o) for o in owner_ids))
    infos = await asyncio.gather(*(one(o) for o in ids))
    return {i.uid: i for i in infos}


# ═══════════════════════════ docker helpers ══════════════════════════════
async def node_ready(node_name: str) -> Tuple[bool, str]:
    """Registered + Docker daemon answers. Never falls back to the local node for an unknown node name."""
    if storage.get_node(node_name) is None:
        return False, f"node '{node_name}' is not registered"
    rc, _, err = await du.run(node_name, ["docker", "version", "--format", "{{.Server.Version}}"], timeout=25)
    if rc != 0:
        return False, f"node unreachable or Docker down: {(err or 'no answer')[-120:]}"
    return True, ""


async def inspect_container(node: str, name: str) -> Tuple[str, str, bool]:
    """Returns (state, detail, bot_managed). state is a docker status, 'missing' (confirmed absent) or 'error'."""
    rc, out, err = await du.run(
        node, ["docker", "inspect", "-f", '{{.State.Status}}|{{index .Config.Labels "frosty.vps"}}', name], timeout=25)
    if rc == 0:
        state, _, label = (out.splitlines() or [""])[-1].partition("|")
        managed = label.strip() == "1" or bool(BOT_NAME_RE.match(name))
        return state.strip() or "unknown", "", managed
    low = f"{err} {out}".lower()
    if "no such object" in low or "no such container" in low:
        return "missing", "", False
    return "error", (err or out or "inspect failed")[-120:], False


# ═══════════════════════════ deletion engine ═════════════════════════════
@dataclass
class Result:
    name: str
    owner: str
    node: str
    status: str  # DELETED | FAILED | SKIPPED
    detail: str = ""


def _audit(run_id: str, admin_id: int, command: str, r: Result) -> None:
    try:
        storage.audit_add(run_id, admin_id, command, r.name, r.owner, r.node, r.status, r.detail)
    except Exception:
        log.exception("audit write failed for %s", r.name)
    log.info("purge[%s] %s admin=%s vps=%s owner=%s node=%s %s %s", run_id, command, admin_id, r.name, r.owner, r.node,
             r.status, r.detail)


class PurgeRun:
    def __init__(self, bot: discord.Client, admin_id: int, command: str, targets: List[Dict[str, Any]]):
        self.bot, self.admin_id, self.command = bot, admin_id, command
        self.targets = targets
        self.run_id = f"{int(time.time())}-{secrets.token_hex(2)}"
        self.results: List[Result] = []
        self.current = ""
        self.started = time.time()
        self.finished = 0.0

    def record(self, r: Result) -> None:
        self.results.append(r)
        _audit(self.run_id, self.admin_id, self.command, r)

    async def run(self, progress: Optional[Callable[["PurgeRun"], Awaitable[None]]] = None) -> None:
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for v in self.targets:
            by_node.setdefault(v["node"], []).append(v)
        try:
            storage.audit_add(self.run_id, self.admin_id, self.command, "-", "-", "-", "RUN_START",
                              f"{len(self.targets)} VPS selected")
        except Exception:
            log.exception("audit start failed")

        async def tick():
            if progress:
                try:
                    await progress(self)
                except Exception:
                    log.debug("progress callback failed", exc_info=True)

        async def node_worker(node: str, items: List[Dict[str, Any]]):
            ok, why = await node_ready(node)
            if not ok:
                for v in items:
                    self.record(Result(v["container_name"], v["owner_id"], node, "SKIPPED", why))
                await tick()
                return
            for v in items:
                self.current = v["container_name"]
                self.record(await self._delete_one(v))
                await tick()

        await asyncio.gather(*(node_worker(n, vs) for n, vs in by_node.items()))
        self.finished = time.time()
        try:
            c = self.counts()
            storage.audit_add(self.run_id, self.admin_id, self.command, "-", "-", "-", "RUN_END",
                              f"deleted={c[0]} failed={c[1]} skipped={c[2]}")
        except Exception:
            log.exception("audit end failed")

    async def _delete_one(self, snap: Dict[str, Any]) -> Result:
        name, owner, node = snap["container_name"], snap["owner_id"], snap["node"]

        def res(status: str, detail: str = "") -> Result:
            return Result(name, owner, node, status, detail)

        # re-read the record: it must still exist, with the same owner and node as in the snapshot
        v = storage.get_vps(name)
        if v is None:
            return res("SKIPPED", "record no longer exists")
        if v["owner_id"] != owner or v["node"] != node:
            return res("SKIPPED", "owner or node changed since preview")
        if not du.NAME_RE.match(name):
            return res("SKIPPED", "unsafe container name")
        try:
            owner_int = int(owner)
        except ValueError:
            owner_int = 0
        deploying = getattr(self.bot, "deploying", None)
        if deploying is not None and owner_int in deploying:
            return res("SKIPPED", "deploy or resize in progress for this owner")

        locked = False
        if deploying is not None and owner_int:
            deploying.add(owner_int)  # blocks a new deploy/resize for this owner while we delete
            locked = True
        try:
            state, detail, managed = await inspect_container(node, name)
            if state == "error":
                return res("FAILED", f"cannot inspect container: {detail}")
            if state == "missing":
                storage.delete_vps(name)  # nothing to delete on the node: idempotent record cleanup
                return res("DELETED", "container already absent, record removed")
            if not managed:
                return res("SKIPPED", "container is not bot-managed (no frosty.vps label), left untouched")
            ok, msg = await du.power(node, name, "delete")
            if not ok and "no such container" not in (msg or "").lower():
                return res("FAILED", (msg or "docker rm failed")[-160:])
            state2, detail2, _ = await inspect_container(node, name)
            if state2 not in ("missing", "error"):
                return res("FAILED", f"container still present after delete ({state2})")
            storage.delete_vps(name)  # frees the SSH port reservation too (ports are derived from this table)
            return res("DELETED", "container removed" + (" (could not re-verify)" if state2 == "error" else ""))
        except Exception as e:
            log.exception("delete crashed for %s", name)
            return res("FAILED", f"internal error: {type(e).__name__}: {e}"[:160])
        finally:
            if locked:
                deploying.discard(owner_int)

    def counts(self) -> Tuple[int, int, int]:
        d = sum(1 for r in self.results if r.status == "DELETED")
        f = sum(1 for r in self.results if r.status == "FAILED")
        s = sum(1 for r in self.results if r.status == "SKIPPED")
        return d, f, s


# ═══════════════════════════ reports / embeds ════════════════════════════
def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if ts else "-"


def _trunc(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def report_text(run: PurgeRun, extra: List[Result], note: str = "") -> str:
    allr = run.results + extra
    d = sum(1 for r in allr if r.status == "DELETED")
    f = sum(1 for r in allr if r.status == "FAILED")
    s = sum(1 for r in allr if r.status == "SKIPPED")
    lines = [
        f"{BOT_BRAND} v{BOT_VERSION} - VPS purge report",
        f"Run ID:   {run.run_id}", f"Command:  /admin {run.command}", f"Admin ID: {run.admin_id}",
        f"Started:  {_utc(run.started)}", f"Finished: {_utc(run.finished or time.time())}",
        f"Result:   deleted={d} failed={f} skipped={s} total={len(allr)}",
    ]
    if note:
        lines.append(note)
    lines.append("")
    for status in ("DELETED", "FAILED", "SKIPPED"):
        group = [r for r in allr if r.status == status]
        if not group:
            continue
        lines.append(f"== {status} ({len(group)}) ==")
        lines += [f"{r.name} | owner {r.owner} | node {r.node} | {r.detail}" for r in group]
        lines.append("")
    return "\n".join(lines)


def _progress_embed(title: str, run: Optional[PurgeRun], total: int, phase: str = "") -> discord.Embed:
    e = discord.Embed(title=title, color=views.GOLD)
    if run is None:
        e.description = phase or "Working…"
    else:
        d, f, s = run.counts()
        done = d + f + s
        e.description = (f"{phase}\n" if phase else "") + f"**{done}/{total}** processed\n" \
            f"✅ deleted `{d}` · ❌ failed `{f}` · ⏭️ skipped `{s}`"
        if run.current and done < total:
            e.description += f"\n⏳ working on `{run.current}`"
    e.set_footer(text=f"{BOT_BRAND} v{BOT_VERSION}")
    return e


def _final_embed(title: str, run: PurgeRun, extra: List[Result]) -> discord.Embed:
    allr = run.results + extra
    d = sum(1 for r in allr if r.status == "DELETED")
    f = sum(1 for r in allr if r.status == "FAILED")
    s = sum(1 for r in allr if r.status == "SKIPPED")
    color = views.GREEN if f == 0 else (views.GOLD if d else views.RED)
    e = discord.Embed(title=title, color=color,
                      description=f"✅ Deleted **{d}** · ❌ Failed **{f}** · ⏭️ Skipped **{s}** · Total **{len(allr)}**")
    per_node: Dict[str, List[int]] = {}
    for r in allr:
        p = per_node.setdefault(r.node, [0, 0, 0])
        p["DELETED FAILED SKIPPED".split().index(r.status)] += 1
    if per_node:
        e.add_field(name="🛰️ Per node", inline=False,
                    value=_trunc("\n".join(f"`{n}` — ✅ {p[0]} · ❌ {p[1]} · ⏭️ {p[2]}" for n, p in sorted(per_node.items())), 1024))
    bad = [r for r in allr if r.status == "FAILED"]
    if bad:
        e.add_field(name="❌ Failed (records kept, safe to retry)", inline=False,
                    value=_trunc("\n".join(f"`{r.name}` — {_trunc(r.detail, 80)}" for r in bad[:8])
                                 + (f"\n…and {len(bad) - 8} more (see report)" if len(bad) > 8 else ""), 1024))
    skipped = [r for r in allr if r.status == "SKIPPED"]
    if skipped:
        e.add_field(name="⏭️ Skipped", inline=False,
                    value=_trunc("\n".join(f"`{r.name}` — {_trunc(r.detail, 80)}" for r in skipped[:6])
                                 + (f"\n…and {len(skipped) - 6} more (see report)" if len(skipped) > 6 else ""), 1024))
    e.set_footer(text=f"Run {run.run_id} · full report attached · {BOT_BRAND} v{BOT_VERSION}")
    return e


async def _execute_and_report(interaction: discord.Interaction, bot: discord.Client, command: str, title: str,
                              targets: List[Dict[str, Any]], pre_skipped: List[Result], note: str = "") -> None:
    """Runs the purge (caller already holds the purge guard), edits the message with progress, delivers the report."""
    admin_id = interaction.user.id
    run = PurgeRun(bot, admin_id, command, targets)
    for r in pre_skipped:  # revalidation skips are audited under the same run id
        _audit(run.run_id, admin_id, command, r)
    total = len(targets)
    state = {"last": 0.0, "dead": False}

    async def progress(r: PurgeRun) -> None:
        now = time.time()
        if state["dead"] or now - state["last"] < 3:
            return
        state["last"] = now
        try:
            await interaction.edit_original_response(embed=_progress_embed(title, r, total), view=None)
        except discord.HTTPException:
            state["dead"] = True  # interaction token expired (15 min) - final report goes by DM

    await run.run(progress)
    text = report_text(run, pre_skipped, note)
    embed = _final_embed(title, run, pre_skipped)
    try:
        await interaction.edit_original_response(
            embed=embed, view=None, attachments=[discord.File(io.BytesIO(text.encode()), filename=f"purge-{run.run_id}.txt")])
    except discord.HTTPException:
        try:
            await interaction.user.send(embed=embed, file=discord.File(io.BytesIO(text.encode()), filename=f"purge-{run.run_id}.txt"))
        except discord.HTTPException:
            log.error("could not deliver purge report for run %s", run.run_id)


# ═══════════════════════════ confirmation UI ═════════════════════════════
class _AdminOnlyView(discord.ui.View):
    def __init__(self, admin_id: int):
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.admin_id = admin_id
        self.message: Optional[Any] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.admin_id or not views.is_admin_id(interaction.user.id):
            await interaction.response.send_message("❌ Only the administrator who ran this command can use these buttons.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True  # type: ignore[attr-defined]
        if self.message is not None:
            try:
                await self.message.edit(content="⌛ Confirmation expired. Nothing was deleted.", view=self)
            except discord.HTTPException:
                pass


class PurgeAllModal(discord.ui.Modal, title="Final confirmation"):
    phrase = discord.ui.TextInput(label=f"Type {PURGE_ALL_PHRASE} to delete every VPS", placeholder=PURGE_ALL_PHRASE,
                                  required=True, min_length=1, max_length=30)

    def __init__(self, bot: discord.Client, admin_id: int, snapshot: Dict[str, Tuple[str, str]], parent: "PurgeAllView"):
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.bot, self.admin_id, self.snapshot, self.parent = bot, admin_id, snapshot, parent

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.admin_id or not views.is_admin_id(interaction.user.id):
            return await interaction.response.send_message("❌ Not allowed.", ephemeral=True)
        if self.phrase.value.strip() != PURGE_ALL_PHRASE:
            return await interaction.response.send_message(f"❌ Text did not match `{PURGE_ALL_PHRASE}`. Nothing was deleted.", ephemeral=True)
        if not _acquire(self.admin_id, "purgeall"):
            return await interaction.response.send_message(_busy_text(), ephemeral=True)
        try:
            self.parent.stop()
            await interaction.response.edit_message(embed=_progress_embed("🧨 Purging all VPS", None, 0, "Starting…"), view=None)
            targets, skipped = [], []
            for name, (owner, node) in self.snapshot.items():
                v = storage.get_vps(name)
                if v is None:
                    skipped.append(Result(name, owner, node, "SKIPPED", "record no longer exists"))
                else:
                    targets.append(v)
            extra = len({v["container_name"] for v in storage.get_all_vps()} - set(self.snapshot))
            note = f"{extra} VPS created after the preview were NOT touched." if extra else ""
            await _execute_and_report(interaction, self.bot, "purgeall", "🧨 Purge ALL — finished", targets, skipped, note)
        except Exception:
            log.exception("purgeall crashed")
        finally:
            _release()

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("purgeall modal error: %s", error)


class PurgeAllView(_AdminOnlyView):
    def __init__(self, bot: discord.Client, admin_id: int, snapshot: Dict[str, Tuple[str, str]]):
        super().__init__(admin_id)
        self.bot, self.snapshot = bot, snapshot

    @discord.ui.button(label="Confirm Purge", style=discord.ButtonStyle.danger, emoji="🧨")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if _active is not None:
            return await interaction.response.send_message(_busy_text(), ephemeral=True)
        await interaction.response.send_modal(PurgeAllModal(self.bot, self.admin_id, self.snapshot, self))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was deleted.", embed=None, view=None)


class PurgeInactiveView(_AdminOnlyView):
    def __init__(self, bot: discord.Client, admin_id: int, ctx_guild: Optional[discord.Guild],
                 snapshot: Dict[str, Tuple[str, str]], can_confirm: bool):
        super().__init__(admin_id)
        self.bot, self.ctx_guild, self.snapshot = bot, ctx_guild, snapshot
        self.confirm.disabled = not can_confirm  # type: ignore[attr-defined]

    @discord.ui.button(label="Confirm Delete Inactive VPS", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _acquire(self.admin_id, "purgeinactive"):
            return await interaction.response.send_message(_busy_text(), ephemeral=True)
        try:
            self.stop()
            await interaction.response.edit_message(embed=_progress_embed("🗑️ Purging inactive VPS", None, 0, "🔎 Re-checking every owner with Discord…"), view=None)
            guild, why = resolve_guild(self.bot, self.ctx_guild)
            targets, skipped = await revalidate_inactive(self.bot, guild, self.snapshot, why)
            if not targets:
                run = PurgeRun(self.bot, self.admin_id, "purgeinactive", [])
                for r in skipped:
                    _audit(run.run_id, self.admin_id, "purgeinactive", r)
                run.finished = time.time()
                await interaction.edit_original_response(
                    embed=_final_embed("🗑️ Purge inactive — nothing to delete", run, skipped), view=None,
                    attachments=[discord.File(io.BytesIO(report_text(run, skipped).encode()), filename=f"purge-{run.run_id}.txt")])
                return
            await _execute_and_report(interaction, self.bot, "purgeinactive", "🗑️ Purge inactive — finished", targets, skipped)
        except Exception:
            log.exception("purgeinactive crashed")
        finally:
            _release()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was deleted.", embed=None, view=None)


async def revalidate_inactive(bot: discord.Client, guild: Optional[discord.Guild], snapshot: Dict[str, Tuple[str, str]],
                              guild_error: str = "") -> Tuple[List[Dict[str, Any]], List[Result]]:
    """Fresh membership check right before deletion. Only VPS still owned by a LEFT/DELETED owner stay selected."""
    owners = sorted({o for o, _ in snapshot.values()})
    infos = await classify_many(bot, guild, owners) if guild is not None else {}
    targets: List[Dict[str, Any]] = []
    skipped: List[Result] = []
    for name, (owner, node) in snapshot.items():
        v = storage.get_vps(name)
        if v is None:
            skipped.append(Result(name, owner, node, "SKIPPED", "record no longer exists"))
        elif v["owner_id"] != owner or v["node"] != node:
            skipped.append(Result(name, owner, node, "SKIPPED", "owner or node changed since preview"))
        elif guild is None:
            skipped.append(Result(name, owner, node, "SKIPPED", f"server not resolvable: {guild_error}"))
        else:
            info = infos.get(owner)
            if info is None or info.status not in ELIGIBLE:
                st = info.status if info else UNKNOWN
                skipped.append(Result(name, owner, node, "SKIPPED", f"owner is now {st} on re-check ({info.reason if info else 'no data'})"))
            else:
                targets.append(v)
    return targets, skipped


# ═══════════════════════════ command entry points ════════════════════════
def _nodes_line(rows: List[Dict[str, Any]]) -> str:
    cnt: Dict[str, int] = {}
    for r in rows:
        cnt[r["node"]] = cnt.get(r["node"], 0) + 1
    return "\n".join(f"`{n}` — {c} VPS" for n, c in sorted(cnt.items())) or "—"


async def start_purgeall(bot: discord.Client, ctx) -> None:
    if _active is not None:
        return await ctx.send(_busy_text(), ephemeral=True)
    await ctx.defer(ephemeral=True)
    rows = storage.get_all_vps()
    if not rows:
        return await ctx.send("📭 No VPS registered. Nothing to purge.", ephemeral=True)
    owners = {r["owner_id"] for r in rows}
    e = discord.Embed(title="🧨 Purge ALL VPS — confirmation required", color=views.RED,
                      description="This will **permanently delete every VPS** registered to this bot on **all nodes**, "
                                  "including their data. It cannot be undone.")
    e.add_field(name="VPS to delete", value=f"**{len(rows)}**", inline=True)
    e.add_field(name="Affected users", value=f"**{len(owners)}**", inline=True)
    e.add_field(name="🛰️ Nodes", value=_trunc(_nodes_line(rows), 1024), inline=False)
    e.add_field(name="What is removed", inline=False,
                value="Each bot-managed container (`docker rm -f -v`), its anonymous volumes, resize snapshot images, "
                      "its database record and its SSH port reservation.")
    e.add_field(name="What is never touched", inline=False,
                value="The bot itself, unlabeled or unrelated containers, named volumes, nodes, credits, and users' wallets. "
                      "Unreachable nodes are skipped and keep their records.")
    e.add_field(name="Next step", inline=False,
                value=f"Press **Confirm Purge**, then type `{PURGE_ALL_PHRASE}`. Buttons expire in {CONFIRM_TIMEOUT}s.")
    e.set_footer(text=f"{BOT_BRAND} v{BOT_VERSION}")
    snapshot = {r["container_name"]: (r["owner_id"], r["node"]) for r in rows}
    view = PurgeAllView(bot, ctx.author.id, snapshot)
    view.message = await ctx.send(embed=e, view=view, ephemeral=True)


async def start_purgeinactive(bot: discord.Client, ctx) -> None:
    if _active is not None:
        return await ctx.send(_busy_text(), ephemeral=True)
    guild, why = resolve_guild(bot, ctx.guild)
    if guild is None:
        return await ctx.send(f"❌ {why}", ephemeral=True)
    await ctx.defer(ephemeral=True)
    rows = storage.get_all_vps()
    if not rows:
        return await ctx.send("📭 No VPS registered.", ephemeral=True)
    infos = await classify_many(bot, guild, [r["owner_id"] for r in rows])
    by = {s: [i for i in infos.values() if i.status == s] for s in (ACTIVE, LEFT, DELETED, UNKNOWN)}
    eligible = [r for r in rows if infos[str(r["owner_id"])].status in ELIGIBLE]
    unknown_vps = sum(1 for r in rows if infos[str(r["owner_id"])].status == UNKNOWN)
    # An unchecked wrong server would make everybody look "LEFT". Zero ACTIVE owners is treated as that mistake.
    wrong_server = len(infos) >= 2 and not by[ACTIVE]
    e = discord.Embed(title="🗑️ Purge inactive VPS — preview (nothing deleted yet)", color=views.GOLD if eligible else views.BLUE,
                      description=f"Server checked: **{discord.utils.escape_markdown(guild.name)}** (`{guild.id}`)")
    e.add_field(name="📦 VPS scanned", value=f"**{len(rows)}**", inline=True)
    e.add_field(name="🟢 Active owners", value=f"**{len(by[ACTIVE])}**", inline=True)
    e.add_field(name="🔴/⚫ Departed or deleted owners", value=f"**{len(by[LEFT]) + len(by[DELETED])}** ({len(by[LEFT])} left · {len(by[DELETED])} deleted)", inline=True)
    e.add_field(name="🗑️ VPS eligible for deletion", value=f"**{len(eligible)}**", inline=True)
    e.add_field(name="🟡 Unverified owners", value=f"**{len(by[UNKNOWN])}** ({unknown_vps} VPS — will NOT be touched)", inline=True)
    e.add_field(name="🛰️ Nodes affected", value=_trunc(_nodes_line(eligible), 1024), inline=True)
    if eligible:
        lines = [f"{ICON[infos[str(r['owner_id'])].status]} `{r['container_name']}` · `{r['owner_id']}` · {r['node']}" for r in eligible]
        shown, size = [], 0
        for ln in lines:
            if size + len(ln) + 1 > 900 or len(shown) >= 15:
                break
            shown.append(ln)
            size += len(ln) + 1
        if len(shown) < len(lines):
            shown.append(f"…and {len(lines) - len(shown)} more")
        e.add_field(name="Selected VPS · owner ID · node", value="\n".join(shown), inline=False)
    if by[UNKNOWN]:
        reasons = sorted({i.reason for i in by[UNKNOWN]})[:3]
        e.add_field(name="⚠️ Why some owners are unverified", value=_trunc("; ".join(reasons), 1024), inline=False)
    if wrong_server:
        e.add_field(name="⛔ Blocked", inline=False,
                    value="No owner is an active member of this server. This usually means the command was run in the wrong "
                          "server or the bot lacks access. Deletion is disabled. Use `/admin purgeall` if you really want everything gone.")
    elif not eligible:
        e.add_field(name="✅ Result", value="No departed or deleted owners were confirmed. Nothing to delete.", inline=False)
    e.add_field(name="Safety", inline=False,
                value="Owners are re-checked with Discord right before deletion. Active, offline and unverified users are never touched. "
                      "Records of failed deletions are kept.")
    e.set_footer(text=f"{BOT_BRAND} v{BOT_VERSION} · buttons expire in {CONFIRM_TIMEOUT}s")
    snapshot = {r["container_name"]: (r["owner_id"], r["node"]) for r in eligible}
    view = PurgeInactiveView(bot, ctx.author.id, ctx.guild, snapshot, can_confirm=bool(eligible) and not wrong_server)
    view.message = await ctx.send(embed=e, view=view, ephemeral=True)


# ═══════════════════════════ improved /admin vpslist ═════════════════════
VPS_PER_PAGE = 8


async def build_vpslist_pages(bot: discord.Client, guild: Optional[discord.Guild], rows: List[Dict[str, Any]]) -> List[discord.Embed]:
    infos = await classify_many(bot, guild, [r["owner_id"] for r in rows])
    node_ok: Dict[str, Tuple[bool, str]] = {}
    for n in {r["node"] for r in rows}:
        node_ok[n] = await node_ready(n)
    sem = asyncio.Semaphore(6)

    async def cstate(r: Dict[str, Any]) -> str:
        ok, _ = node_ok[r["node"]]
        if not ok:
            return "node offline"
        async with sem:
            st, _, _ = await inspect_container(r["node"], r["container_name"])
        return {"error": "unknown"}.get(st, st)

    states = await asyncio.gather(*(cstate(r) for r in rows))
    tally = {s: 0 for s in (ACTIVE, LEFT, DELETED, UNKNOWN)}
    lines: List[str] = []
    for r, st in zip(rows, states):
        info = infos[str(r["owner_id"])]
        tally[info.status] += 1
        who = f"**{discord.utils.escape_markdown(_trunc(info.name, 32))}** · " if info.name else ""
        lines.append(f"{ICON[info.status]} `{r['container_name']}` · {st} · **{r['node']}**\n"
                     f"↳ {who}ID `{r['owner_id']}` · {LABEL[info.status]} · {r['ram_gb']}GB/{r['cores']}c")
    chunks = [lines[i:i + VPS_PER_PAGE] for i in range(0, len(lines), VPS_PER_PAGE)] or [[]]
    legend = " · ".join(f"{ICON[s]} {LABEL[s]} {tally[s]}" for s in (ACTIVE, LEFT, DELETED, UNKNOWN))
    pages = []
    for i, ch in enumerate(chunks, 1):
        e = discord.Embed(title=f"📋 All VPS ({len(rows)})", description=_trunc("\n".join(ch), 4000), color=views.PURPLE)
        e.set_footer(text=_trunc(f"Page {i}/{len(chunks)} · {legend}", 2000))
        pages.append(e)
    return pages


class VpsListView(_AdminOnlyView):
    def __init__(self, admin_id: int, pages: List[discord.Embed]):
        super().__init__(admin_id)
        self.timeout = 180
        self.pages, self.i = pages, 0
        self._sync()

    def _sync(self) -> None:
        self.prev.disabled = self.i <= 0  # type: ignore[attr-defined]
        self.next.disabled = self.i >= len(self.pages) - 1  # type: ignore[attr-defined]

    @discord.ui.button(label="Prev", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.i = max(0, self.i - 1)
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.i], view=self)

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.i = min(len(self.pages) - 1, self.i + 1)
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.i], view=self)

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True  # type: ignore[attr-defined]
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
