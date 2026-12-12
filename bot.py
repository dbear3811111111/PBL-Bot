"""
Practical Team Wars (PTW) Bot
A PCW / PW-style league bot: teams, rosters, team wars, standings, stats,
free agency and trades.  discord.py 2.6+  |  SQLite storage.
"""
import asyncio
import io
import json
import logging
import os
import random
import sqlite3
import time
from datetime import timedelta
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "league.db")
FORMATS = ["2v2", "3v3", "4v4"]
FORMAT_SIZE = {"2v2": 2, "3v3": 3, "4v4": 4}
DEFAULT_ROSTER_LIMIT = 8
# Ranks stored in the database -> what players see
LEADER_RANKS = ("captain", "coach", "co")
RANK_NAME = {"captain": "Team Owner", "coach": "Head Coach", "co": "Captain", "member": "Player"}
RANK_ICON = {"captain": "👑", "coach": "📋", "co": "⭐", "member": "•"}

COLOR_MAIN = discord.Color.from_rgb(255, 120, 30)   # basketball orange
COLOR_GOOD = discord.Color.green()
COLOR_BAD = discord.Color.red()

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS config (
        guild_id INTEGER PRIMARY KEY,
        transactions_ch INTEGER, wars_ch INTEGER, results_ch INTEGER,
        staff_role INTEGER, roster_limit INTEGER DEFAULT 8, season INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS crews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, name TEXT, tag TEXT, role_id INTEGER, created_at INTEGER,
        UNIQUE(guild_id, name COLLATE NOCASE)
    );
    CREATE TABLE IF NOT EXISTS members (
        guild_id INTEGER, user_id INTEGER, crew_id INTEGER, rank TEXT,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS wars (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, season INTEGER, crew_a INTEGER, crew_b INTEGER,
        format TEXT, scheduled TEXT, status TEXT,
        score_a INTEGER, score_b INTEGER, reported_by INTEGER, created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS war_players (
        war_id INTEGER, crew_id INTEGER, user_id INTEGER,
        PRIMARY KEY (war_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS offers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, crew_id INTEGER, user_id INTEGER, status TEXT
    );
    CREATE TABLE IF NOT EXISTS free_agents (
        guild_id INTEGER, user_id INTEGER, note TEXT, created_at INTEGER,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER, crew_a INTEGER, crew_b INTEGER,
        give_user INTEGER, get_user INTEGER, status TEXT
    );
    """
)
db.commit()
for col in ("owner_role", "coach_role", "captain_role", "fa_role", "player_role", "verified_role", "suspended_role",
            "unverified_role", "banned_role"):
    try:
        db.execute(f"ALTER TABLE config ADD COLUMN {col} INTEGER")
    except sqlite3.OperationalError:
        pass  # already there
for _sql in ("ALTER TABLE crews ADD COLUMN division TEXT",
             "ALTER TABLE suspensions ADD COLUMN length TEXT",
             "ALTER TABLE suspensions ADD COLUMN offense TEXT",
             "ALTER TABLE suspensions ADD COLUMN price REAL",
             "ALTER TABLE suspensions ADD COLUMN cleared INTEGER DEFAULT 0",
             "ALTER TABLE wars ADD COLUMN kind TEXT DEFAULT 'regular'",
             "ALTER TABLE wars ADD COLUMN accepted_at INTEGER",
             "ALTER TABLE wars ADD COLUMN playoff_match INTEGER"):
    try:
        db.execute(_sql)
    except sqlite3.OperationalError:
        pass  # column already there
db.commit()
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS settings (guild_id INTEGER, key TEXT, value INTEGER, PRIMARY KEY (guild_id, key));
    CREATE TABLE IF NOT EXISTS role_levels (guild_id INTEGER, role_id INTEGER, level TEXT, PRIMARY KEY (guild_id, role_id));
    CREATE TABLE IF NOT EXISTS positions (guild_id INTEGER, user_id INTEGER, pos TEXT, PRIMARY KEY (guild_id, user_id));
    CREATE TABLE IF NOT EXISTS suspensions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER, reason TEXT,
        mod_id INTEGER, created_at INTEGER, ends_at INTEGER, active INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS strikes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, crew_id INTEGER, reason TEXT,
        mod_id INTEGER, created_at INTEGER, active INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, channel_id INTEGER, user_id INTEGER,
        kind TEXT, data TEXT, status TEXT, claimed_by INTEGER, created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS giveaways (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, channel_id INTEGER, message_id INTEGER,
        prize TEXT, winners INTEGER, ends_at INTEGER, host_id INTEGER, ended INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS giveaway_entries (giveaway_id INTEGER, user_id INTEGER, PRIMARY KEY (giveaway_id, user_id));
    CREATE TABLE IF NOT EXISTS roblox_links (
        guild_id INTEGER, user_id INTEGER, roblox_id INTEGER, username TEXT, display_name TEXT, linked_at INTEGER,
        PRIMARY KEY (guild_id, user_id)
    );
    """
)
db.commit()


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def q1(sql, *args):
    return db.execute(sql, args).fetchone()


def run(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid


def cfg(guild_id: int) -> sqlite3.Row:
    row = q1("SELECT * FROM config WHERE guild_id=?", guild_id)
    if not row:
        run("INSERT INTO config (guild_id, roster_limit, season) VALUES (?,?,1)",
            guild_id, DEFAULT_ROSTER_LIMIT)
        row = q1("SELECT * FROM config WHERE guild_id=?", guild_id)
    return row


def crew_by_id(crew_id):
    return q1("SELECT * FROM crews WHERE id=?", crew_id)


def crew_by_name(guild_id, name):
    return q1("SELECT * FROM crews WHERE guild_id=? AND name=? COLLATE NOCASE", guild_id, name)


def membership(guild_id, user_id):
    return q1("SELECT * FROM members WHERE guild_id=? AND user_id=?", guild_id, user_id)


def roster(crew_id):
    order = "CASE rank WHEN 'captain' THEN 0 WHEN 'coach' THEN 1 WHEN 'co' THEN 2 ELSE 3 END"
    return q(f"SELECT * FROM members WHERE crew_id=? ORDER BY {order}", crew_id)


def crew_record(crew_id, season):
    """Returns (wins, losses, points_for, points_against) from confirmed wars."""
    w = l = pf = pa = 0
    for war in q("SELECT * FROM wars WHERE season=? AND status='confirmed' AND COALESCE(kind,'regular') != 'playoff' "
                 "AND (crew_a=? OR crew_b=?)", season, crew_id, crew_id):
        mine, theirs = (war["score_a"], war["score_b"]) if war["crew_a"] == crew_id else (war["score_b"], war["score_a"])
        pf += mine
        pa += theirs
        if mine > theirs:
            w += 1
        else:
            l += 1
    return w, l, pf, pa


def player_record(guild_id, user_id, season):
    w = l = 0
    rows = q("""SELECT w.*, wp.crew_id AS my_crew FROM war_players wp JOIN wars w ON w.id = wp.war_id
                WHERE wp.user_id=? AND w.guild_id=? AND w.season=? AND w.status='confirmed'""",
             user_id, guild_id, season)
    for war in rows:
        mine, theirs = (war["score_a"], war["score_b"]) if war["crew_a"] == war["my_crew"] else (war["score_b"], war["score_a"])
        if mine > theirs:
            w += 1
        else:
            l += 1
    return w, l


# Staff levels, lowest to highest. Roles are sorted into these with /setup roles.
LEVELS = {"lower_staff": 1, "staff": 2, "higher_staff": 3, "admin": 4}
LEVEL_NAME = {1: "🔰 Lower Staff", 2: "🛡️ Staff", 3: "⚔️ Higher Staff", 4: "👑 Admin"}

# Minimum level for each command. Anything not listed is open to everyone.
COMMAND_LEVEL = {
    # Lower Staff: handle tickets, give warnings, check things
    "warn": 1, "warnings": 0, "poll": 1, "admin overview": 1,
    # Staff: day-to-day league running
    "unwarn": 2, "strike": 2, "unstrike": 2, "shame": 2, "announce": 2, "giveaway": 2, "activitycheck": 2,
    "powerrankings": 2, "team create": 2, "division set": 2, "division remove": 2,
    "admin setresult": 2, "admin void": 2, "admin forcesign": 2, "admin removeplayer": 2,
    "admin fa join": 2, "admin fa remove": 2,
    "preseason schedule": 2, "preseason score": 2, "preseason announce": 2,
    # Higher Staff: everything except admin commands
    "suspend": 3, "unsuspend": 3, "clearoffenses": 3, "admin deleteteam": 3, "admin rosterlock": 3,
    "playoffs start": 3, "playoffs cancel": 3,
    "preseason start": 3, "preseason finalist award": 3, "content setup": 3, "referee": 3, "streamer": 3,
    # Admin
    "purge": 4, "forcereverify": 4, "admin giverole": 4, "admin inviteboard": 3,  # every /setup command is admin too (see GatedGroup)
}


def role_level_ids(guild_id, level):
    return {r["role_id"] for r in q("SELECT role_id FROM role_levels WHERE guild_id=? AND level=?", guild_id, level)}


def staff_level(member: discord.Member) -> int:
    """0 = regular member, 1 lower staff, 2 staff, 3 higher staff, 4 admin."""
    if not isinstance(member, discord.Member):
        return 0
    if member.guild.owner_id == member.id or member.guild_permissions.administrator:
        return 4
    best = 0
    mine = {r.id for r in member.roles}
    for r in q("SELECT role_id, level FROM role_levels WHERE guild_id=?", member.guild.id):
        if r["role_id"] in mine:
            best = max(best, LEVELS.get(r["level"], 0))
    staff_role = cfg(member.guild.id)["staff_role"]
    if staff_role in mine and best < 2 and not q1("SELECT 1 FROM role_levels WHERE guild_id=? AND role_id=?",
                                                    member.guild.id, staff_role):
        best = 2  # PTW Staff counts as Staff unless you sorted it yourself
    return best


def has_level(member, level: int) -> bool:
    return staff_level(member) >= level


def is_admin(member: discord.Member) -> bool:
    return has_level(member, 4)


def is_staff(member: discord.Member) -> bool:
    """Any staff level at all."""
    return has_level(member, 1)


def staff_roles_of(guild: discord.Guild):
    """Every role that has any staff level, for ticket channel access."""
    ids = {r["role_id"] for r in q("SELECT role_id FROM role_levels WHERE guild_id=?", guild.id)}
    if cfg(guild.id)["staff_role"]:
        ids.add(cfg(guild.id)["staff_role"])
    return [r for r in (guild.get_role(i) for i in ids) if r]


class GatedGroup(app_commands.Group):
    """A command group only staff (or only admins) can use. The commands stay visible
    so people with custom staff/admin roles can find them; everyone else gets a polite no."""
    def __init__(self, *args, level="staff", **kwargs):
        super().__init__(*args, **kwargs)
        self.level = level

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        ok = is_admin(interaction.user) if self.level == "admin" else is_staff(interaction.user)
        need = COMMAND_LEVEL.get(interaction.command.qualified_name if interaction.command else "", 0)
        if ok and need and not has_level(interaction.user, need):
            await interaction.response.send_message(f"You need **{LEVEL_NAME[need]}** or higher for this.", ephemeral=True)
            return False
        if not ok:
            await interaction.response.send_message("Admins only." if self.level == "admin" else "Staff only.",
                                                    ephemeral=True)
        return ok


def leader_crew(member: discord.Member):
    """Team row if the member is Team Owner, Head Coach or Captain, else None."""
    m = membership(member.guild.id, member.id)
    if m and m["rank"] in LEADER_RANKS:
        return crew_by_id(m["crew_id"])
    return None


def crew_label(crew) -> str:
    return f"[{crew['tag']}] {crew['name']}" if crew["tag"] else crew["name"]


def embed(title, desc="", color=COLOR_MAIN):
    return discord.Embed(title=title, description=desc, color=color)


def sget(guild_id, key):
    row = q1("SELECT value FROM settings WHERE guild_id=? AND key=?", guild_id, key)
    return row["value"] if row else None


def sset(guild_id, key, value):
    run("INSERT OR REPLACE INTO settings VALUES (?,?,?)", guild_id, key, value)


def chan(guild: discord.Guild, key: str):
    """A channel saved by /setup quick, e.g. chan(g, 'suspensions').
    If it was never saved (or got deleted), look for it by name and remember it."""
    cid = sget(guild.id, key)
    ch = guild.get_channel(cid) if cid else None
    if ch:
        return ch
    names = [n for n, k in KEY_BY_NAME.items() if k == key]
    for n in names:
        plain = n.split("・", 1)[-1]
        for c in guild.text_channels:
            if c.name == n or c.name.split("・", 1)[-1] == plain:
                sset(guild.id, key, c.id)
                return c
    return None


def quiet_command_reply(interaction: discord.Interaction) -> bool:
    if interaction.type != discord.InteractionType.application_command or interaction.guild_id is None:
        return False
    configured = sget(interaction.guild_id, "cmds")
    if configured and configured == interaction.channel_id:
        return False
    name = getattr(interaction.channel, "name", None) or ""
    return name.rsplit("・", 1)[-1].casefold() != "cmds"


async def command_reply(interaction, *args, ephemeral=False, **kwargs):
    return await interaction.response.send_message(
        *args, ephemeral=ephemeral or quiet_command_reply(interaction), **kwargs,
    )


async def command_defer(interaction, *, ephemeral=False, **kwargs):
    return await interaction.response.defer(
        ephemeral=ephemeral or quiet_command_reply(interaction), **kwargs,
    )


async def command_followup(interaction, *args, ephemeral=False, **kwargs):
    return await interaction.followup.send(
        *args, ephemeral=ephemeral or quiet_command_reply(interaction), **kwargs,
    )


async def post(guild: discord.Guild, key: str, e: discord.Embed, **kw):
    ch = chan(guild, key)
    if ch:
        try:
            return await ch.send(embed=e, **kw)
        except discord.HTTPException:
            return None


async def modlog(guild: discord.Guild, e: discord.Embed, **kw):
    await post(guild, "staff_logs", e, **kw)


async def log(guild: discord.Guild, kind: str, e: discord.Embed):
    """kind = transactions_ch | wars_ch | results_ch"""
    ch_id = cfg(guild.id)[kind]
    ch = guild.get_channel(ch_id) if ch_id else None
    if ch:
        try:
            await ch.send(embed=e)
        except discord.HTTPException:
            pass
    if kind in ("transactions_ch", "results_ch"):
        await refresh_team_list(guild)


async def give_role(guild: discord.Guild, user_id: int, role_id: Optional[int], add: bool):
    if not role_id:
        return
    role = guild.get_role(role_id)
    member = guild.get_member(user_id)
    if not role or not member:
        return
    try:
        await (member.add_roles(role) if add else member.remove_roles(role))
    except discord.HTTPException:
        pass


def reconcile_fa(member):
    gid, uid = member.guild.id, member.id
    eligible = (not member.bot and is_verified(member)
                and not membership(gid, uid) and not is_suspended(gid, uid))
    listed = q1("SELECT 1 FROM free_agents WHERE guild_id=? AND user_id=?", gid, uid)
    if eligible and not listed:
        run("INSERT OR IGNORE INTO free_agents VALUES (?,?,?,?)", gid, uid, "", int(time.time()))
    elif listed and not eligible:
        run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", gid, uid)
    return eligible


async def reconcile_guild_fa(guild):
    c = cfg(guild.id)
    if not guild.get_role(c["verified_role"] or 0) or not guild.get_role(c["fa_role"] or 0):
        return
    role = guild.get_role(c["fa_role"])
    for member in guild.members:
        if member.bot:
            continue
        eligible = reconcile_fa(member)
        try:
            if eligible and role not in member.roles:
                await member.add_roles(role, reason="Automatic free agent sync")
            elif not eligible and role in member.roles:
                await member.remove_roles(role, reason="Automatic free agent sync")
        except discord.HTTPException as exc:
            print(f"Free agent role sync failed: {exc}")


async def sync_ranks(guild: discord.Guild, user_id: int):
    """Give the member the league-wide role that matches their spot (Team Owner, Head Coach,
    Captain, Player or Free Agent) and take away the others. Roles come from /setup quick."""
    c = cfg(guild.id)
    member = guild.get_member(user_id)
    if not member:
        return
    m = membership(guild.id, user_id)
    is_fa = reconcile_fa(member)
    want = {
        "owner_role": bool(m and m["rank"] == "captain"),
        "coach_role": bool(m and m["rank"] == "coach"),
        "captain_role": bool(m and m["rank"] == "co"),
        "player_role": bool(m),
        "fa_role": bool(is_fa and not m),
    }
    add, remove = [], []
    for key, should in want.items():
        role = guild.get_role(c[key]) if c[key] else None
        if not role:
            continue
        if should and role not in member.roles:
            add.append(role)
        elif not should and role in member.roles:
            remove.append(role)
    try:
        if add:
            await member.add_roles(*add, reason="PTW rank sync")
        if remove:
            await member.remove_roles(*remove, reason="PTW rank sync")
    except discord.HTTPException:
        pass


def buttons(*items) -> discord.ui.View:
    """items: (label, custom_id, style). Persistent buttons; handled in on_interaction."""
    v = discord.ui.View(timeout=None)
    for label, cid, style in items:
        v.add_item(discord.ui.Button(label=label, custom_id=cid, style=style))
    return v


def player_picker(war_id: int, crew_id: int, size: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.UserSelect(custom_id=f"cw:played:{war_id}:{crew_id}",
                                     placeholder="Pick everyone who played",
                                     min_values=1, max_values=size))
    return v


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
intents = discord.Intents.default()
intents.members = True
intents.moderation = True
class PTWTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        cmd = interaction.command
        if cmd is None or interaction.guild is None:
            return True
        need = COMMAND_LEVEL.get(cmd.qualified_name, 0)
        if need and not has_level(interaction.user, need):
            await interaction.response.send_message(f"You need **{LEVEL_NAME[need]}** or higher for this.", ephemeral=True)
            return False
        return True


bot = commands.Bot(command_prefix="!", intents=intents, tree_cls=PTWTree)


@bot.event
async def on_ready():
    await bot.tree.sync()
    if not background.is_running():
        background.start()
    print(f"Logged in as {bot.user} — commands synced.")


async def crew_autocomplete(interaction: discord.Interaction, current: str):
    rows = q("SELECT name FROM crews WHERE guild_id=? AND name LIKE ? ORDER BY name LIMIT 25",
             interaction.guild_id, f"%{current}%")
    return [app_commands.Choice(name=r["name"], value=r["name"]) for r in rows]


# ------------------------------- /setup ----------------------------------
setup = GatedGroup(name="setup", description="League setup (admins only)", level="admin")


@setup.command(name="channels", description="Set the log channels")
async def setup_channels(interaction: discord.Interaction, transactions: discord.TextChannel,
                         wars: discord.TextChannel, results: discord.TextChannel):
    cfg(interaction.guild_id)
    run("UPDATE config SET transactions_ch=?, wars_ch=?, results_ch=? WHERE guild_id=?",
        transactions.id, wars.id, results.id, interaction.guild_id)
    await command_reply(interaction, embed=embed(
        "✅ Channels set",
        f"Transactions: {transactions.mention}\nWars: {wars.mention}\nResults: {results.mention}", COLOR_GOOD))


@setup.command(name="staffrole", description="Role that can manage the league")
async def setup_staff(interaction: discord.Interaction, role: discord.Role):
    cfg(interaction.guild_id)
    run("UPDATE config SET staff_role=? WHERE guild_id=?", role.id, interaction.guild_id)
    await command_reply(interaction, embed=embed("✅ Staff role set", role.mention, COLOR_GOOD))


@setup.command(name="rosterlimit", description="Max players per team")
async def setup_limit(interaction: discord.Interaction, limit: app_commands.Range[int, 2, 30]):
    cfg(interaction.guild_id)
    run("UPDATE config SET roster_limit=? WHERE guild_id=?", limit, interaction.guild_id)
    await command_reply(interaction, embed=embed("✅ Roster limit", f"Teams can now have **{limit}** players.", COLOR_GOOD))


@setup.command(name="newseason", description="Start a new season (records reset, old seasons kept)")
async def setup_season(interaction: discord.Interaction):
    if not is_admin(interaction.user):
        return await interaction.response.send_message("Only people with **Manage Server** can start a new season.", ephemeral=True)
    c = cfg(interaction.guild_id)
    new = c["season"] + 1
    run("UPDATE config SET season=? WHERE guild_id=?", new, interaction.guild_id)
    run("UPDATE wars SET status='cancelled' WHERE guild_id=? AND status IN ('pending','accepted','reported','disputed')",
        interaction.guild_id)
    e = embed(f"🏀 Season {new} has started!", "All team records are back to 0-0. Good luck!")
    await command_reply(interaction, embed=e)
    await log(interaction.guild, "results_ch", e)


# ---------------------------- /setup quick --------------------------------
# Every channel quick setup builds. "ro" = members can read but not type (bot logs, rules...).
# "cfg" = which bot log this channel is used for.
LAYOUT = [
    ("📌 ┃ WELCOME", [
        ("👋・welcome", "ro", None, "Welcome to Practical Team Wars!"),
        ("📜・rules", "ro", None, "Server and league rules. Read before you play."),
        ("✅・verification", "rw", None, "Verify to get access to the server."),
    ]),
    ("📢 ┃ IMPORTANT", [
        ("📢・announcements", "ro", None, "Official PTW announcements."),
        ("🔄・updates", "ro", None, "Server and bot updates."),
        ("📊・polls", "ro", None, "Vote on league decisions."),
        ("🎉・events", "ro", None, "Tournaments and events."),
        ("🎁・giveaways", "ro", None, "Giveaways."),
        ("🤡・wall-of-shame", "ro", None, "Hall of fame, but the other one."),
    ]),
    ("💬 ┃ COMMUNITY", [
        ("💬・general", "rw", None, "Talk about anything."),
        ("🤖・cmds", "rw", None, "Use bot commands here."),
        ("🆓・free-agents", "rw", None, "Looking for a team? Use /fa join."),
        ("🔁・trade", "rw", None, "Talk trades. Use /trade to propose one."),
        ("🏪・market", "rw", None, "Buy, sell and trade."),
    ]),
    ("🏀 ┃ LEAGUE OPERATIONS", [
        ("📝・transactions", "ro", "transactions_ch", "Signings, releases, trades and promotions."),
        ("⚔️・team-wars", "ro", "wars_ch", "Scheduled and cancelled team wars."),
        ("🏆・team-war-scores", "ro", "results_ch", "Final team war results."),
        ("📈・power-rankings", "ro", None, "Weekly power rankings."),
        ("📋・team-list", "ro", None, "Every team in the league."),
        ("⚠️・team-strikes", "ro", None, "Team strikes and warnings."),
        ("🔎・looking-for-game", "rw", None, "Find a team to play."),
    ]),
    ("🎫 ┃ SUPPORT", [
        ("🎫・tickets", "rw", None, "Need help? Open a ticket."),
        ("🏗️・make-a-team", "rw", None, "Want to start a team? Ask here."),
    ]),
    ("🚫 ┃ SUSPENSIONS", [
        ("🚫・suspensions", "ro", None, "Current suspensions."),
        ("📕・suspension-rules", "ro", None, "What gets you suspended."),
        ("💸・bail", "rw", None, "Appeal a suspension."),
    ]),
    ("🛡️ ┃ STAFF", [
        ("🛡️・staff-chat", "staff", None, "Staff only."),
        ("📁・staff-logs", "staff", None, "Staff only."),
    ]),
]
VOICE = ("🔊 ┃ VOICE", ["🔊 Lobby", "🎮 Gaming", "⚔️ Team War 1", "⚔️ Team War 2"])
ROLES = [  # (config key, name, colour)
    ("staff_role", "🛡️ PTW Staff", discord.Color.from_rgb(242, 201, 76)),
    ("owner_role", "👑 Team Owner", discord.Color.from_rgb(240, 33, 58)),
    ("coach_role", "📋 Head Coach", discord.Color.from_rgb(255, 122, 26)),
    ("captain_role", "⭐ Captain", discord.Color.from_rgb(77, 163, 255)),
    ("player_role", "🏀 Player", discord.Color.from_rgb(47, 162, 90)),
    ("fa_role", "🆓 Free Agent", discord.Color.from_rgb(170, 170, 170)),
    ("verified_role", "✅ Verified", discord.Color.from_rgb(61, 220, 132)),
    ("suspended_role", "🚫 Suspended", discord.Color.from_rgb(60, 60, 60)),
    ("unverified_role", "❓ Unverified", discord.Color.from_rgb(120, 120, 120)),
    ("banned_role", "⛔ Banned", discord.Color.from_rgb(40, 0, 0)),
]
KEY_BY_NAME = {
    "👋・welcome": "welcome", "📜・rules": "rules", "✅・verification": "verification",
    "📢・announcements": "announcements", "🔄・updates": "updates", "📊・polls": "polls", "🎉・events": "events",
    "🎁・giveaways": "giveaways", "🤡・wall-of-shame": "shame", "💬・general": "general", "🤖・cmds": "cmds",
    "🆓・free-agents": "free_agents", "🔁・trade": "trade", "🏪・market": "market",
    "📝・transactions": "transactions", "⚔️・team-wars": "team_wars", "🏆・team-war-scores": "team_war_scores",
    "📈・power-rankings": "power_rankings", "📋・team-list": "team_list", "⚠️・team-strikes": "team_strikes",
    "🔎・looking-for-game": "lfg", "🎫・tickets": "tickets", "🏗️・make-a-team": "make_team",
    "🚫・suspensions": "suspensions", "📕・suspension-rules": "suspension_rules", "💸・bail": "bail",
    "🛡️・staff-chat": "staff_chat", "📁・staff-logs": "staff_logs",
}


STAFF_PERMS = discord.Permissions(manage_messages=True, moderate_members=True, mute_members=True,
                                  move_members=True, manage_nicknames=True)


LEGACY_ROLE_NAMES = {"🛡️ PTW Staff": "🛡️ PBL Staff"}  # pre-rebrand names, renamed in place


async def _get_or_make_role(guild, name, color, perms=None):
    role = discord.utils.get(guild.roles, name=name)
    if not role and name in LEGACY_ROLE_NAMES:
        role = discord.utils.get(guild.roles, name=LEGACY_ROLE_NAMES[name])
        if role:
            try:
                await role.edit(name=name, reason="PTW rebrand")
            except discord.HTTPException:
                pass
    if role:
        if perms and not perms.is_subset(role.permissions):
            try:
                await role.edit(permissions=role.permissions | perms, reason="PTW quick setup: staff permissions")
            except discord.HTTPException:
                pass
        return role, False
    return await guild.create_role(name=name, color=color, hoist=True, mentionable=True,
                                   permissions=perms or discord.Permissions.none(),
                                   reason="PTW quick setup"), True


@setup.command(name="quick", description="Build every PTW channel, category and role in one go")
async def setup_quick(interaction: discord.Interaction):
    g = interaction.guild
    me = g.me
    if not (me.guild_permissions.manage_channels and me.guild_permissions.manage_roles):
        return await interaction.response.send_message(
            "I need **Manage Channels** and **Manage Roles** to do this. Give my role those permissions and try again.",
            ephemeral=True)
    await command_defer(interaction, thinking=True)
    cfg(g.id)
    made_roles = made_channels = 0

    # Roles (league-wide). Existing ones with the same name are reused.
    roles = {}
    for key, name, color in ROLES:
        role, new = await _get_or_make_role(g, name, color, (STAFF_PERMS & me.guild_permissions) if key == "staff_role" else None)
        roles[key] = role
        made_roles += new
        run(f"UPDATE config SET {key}=? WHERE guild_id=?", role.id, g.id)
    staff = roles["staff_role"]

    everyone = g.default_role
    bot_ow = discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                         read_message_history=True, manage_messages=True)
    staff_ow = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    perms = {
        "rw": {me: bot_ow},
        "ro": {everyone: discord.PermissionOverwrite(send_messages=False, add_reactions=True),
               staff: staff_ow, me: bot_ow},
        "staff": {everyone: discord.PermissionOverwrite(view_channel=False), staff: staff_ow, me: bot_ow},
    }

    created = {}
    for cat_name, channels in LAYOUT:
        cat = discord.utils.get(g.categories, name=cat_name)
        if not cat:
            cat = await g.create_category(cat_name, reason="PTW quick setup")
        for ch_name, mode, cfg_key, topic in channels:
            ch = discord.utils.get(cat.text_channels, name=ch_name)
            if not ch:
                ch = await g.create_text_channel(ch_name, category=cat, topic=topic,
                                                 overwrites=perms[mode], reason="PTW quick setup")
                made_channels += 1
                created[ch_name] = ch
            if cfg_key:
                run(f"UPDATE config SET {cfg_key}=? WHERE guild_id=?", ch.id, g.id)
            if ch_name in KEY_BY_NAME:
                sset(g.id, KEY_BY_NAME[ch_name], ch.id)
        # Suspended players can read but not talk anywhere except the suspensions area (where bail is)
        if cat_name != "🚫 ┃ SUSPENSIONS":
            try:
                await cat.set_permissions(roles["suspended_role"], send_messages=False, add_reactions=False,
                                          create_public_threads=False, reason="PTW quick setup")
                for ch in cat.text_channels:
                    if ch.permissions_synced is False:
                        await ch.set_permissions(roles["suspended_role"], send_messages=False, add_reactions=False)
            except discord.HTTPException:
                pass

    vcat = discord.utils.get(g.categories, name=VOICE[0]) or await g.create_category(VOICE[0], reason="PTW quick setup")
    try:
        await vcat.set_permissions(roles["suspended_role"], connect=False, speak=False, reason="PTW quick setup")
    except discord.HTTPException:
        pass
    for vc in VOICE[1]:
        if not discord.utils.get(vcat.voice_channels, name=vc):
            await g.create_voice_channel(vc, category=vcat, reason="PTW quick setup")
            made_channels += 1

    # Starter posts, only in channels made just now
    if "👋・welcome" in created:
        e = embed("🏀 Welcome to Practical Team Wars!",
                  "The home of competitive **Practical Basketball** team wars.\n\n"
                  "**Getting started**\n"
                  "📜 Read the rules\n"
                  "🆓 No team? Run `/fa join` so teams can find you\n"
                  "🏗️ Want your own team? Ask staff in the make-a-team channel\n"
                  "⚔️ Challenge other teams with `/war challenge`\n\n"
                  "Good luck and have fun! 🎄")
        await created["👋・welcome"].send(embed=e)
    if "📜・rules" in created:
        e = embed("📜 PTW Rules",
                  "**1.** Be respectful. No harassment, slurs or hate.\n"
                  "**2.** No cheating, exploiting or alt accounts in team wars.\n"
                  "**3.** Report scores honestly. Fake scores mean strikes.\n"
                  "**4.** Show up to scheduled wars or cancel with `/war cancel`.\n"
                  "**5.** Staff decisions on disputes are final.\n\n"
                  "*Staff can edit these rules any time.*")
        await created["📜・rules"].send(embed=e)
    if "🤖・cmds" in created:
        e = embed("🤖 Bot Commands",
                  "**Teams:** `/team create` `/team info` `/team list` `/team sign` `/team release` "
                  "`/team leave` `/team promote` `/team demote` `/team transfer` `/team disband`\n"
                  "**Wars:** `/war challenge` `/war report` `/war cancel` `/war list`\n"
                  "**Stats:** `/standings` `/leaderboard` `/stats`\n"
                  "**Free agency:** `/fa join` `/fa leave` `/fa list` `/trade`")
        await created["🤖・cmds"].send(embed=e)

    await apply_ban_lock(g, roles["banned_role"])
    panel_report = await post_panels(g)
    await refresh_team_list(g)

    e = embed("✅ Quick Setup Complete",
              f"Made **{made_channels}** channels and **{made_roles}** roles. Anything that already existed was kept.\n\n"
              f"• Bot logs are linked to 📝・transactions, ⚔️・team-wars and 🏆・team-war-scores\n"
              f"• Staff role: {staff.mention}\n"
              f"• Team Owner / Head Coach / Captain / Player / Free Agent roles are given out automatically\n\n"
              f"**Last step:** in Server Settings → Roles, drag my role **above** all of these so I can hand them out. "
              f"Old channels weren't touched, so delete any you don't need.", COLOR_GOOD)
    e.add_field(name="Button panels", value="\n".join(panel_report)[:1024] or "None", inline=False)
    e.add_field(name="Lock the server", value="Run `/setup verification channel:#✅・verification` to make people "
                                               "verify with Roblox before they can see or type in anything.", inline=False)
    await command_followup(interaction, embed=e)



@setup.command(name="panels", description="Post (or re-post) the ticket, team request, bail, verify and rules panels")
@app_commands.choices(which=[app_commands.Choice(name="All of them", value="all"),
                             app_commands.Choice(name="🎫 Tickets", value="tickets"),
                             app_commands.Choice(name="🏗️ Make a team", value="make_team"),
                             app_commands.Choice(name="💸 Bail / appeals", value="bail"),
                             app_commands.Choice(name="✅ Verification", value="verification"),
                             app_commands.Choice(name="📕 Suspension rules", value="suspension_rules"),
                             app_commands.Choice(name="🤖 Command guide", value="cmds"),
                             app_commands.Choice(name="🛡️ Staff command guide", value="staff_chat")])
async def setup_panels(interaction: discord.Interaction, which: app_commands.Choice[str]):
    if not chan(interaction.guild, "tickets") and not chan(interaction.guild, "bail"):
        return await interaction.response.send_message("Run `/setup quick` first so I know which channels to use.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    report = await post_panels(interaction.guild, only=None if which.value == "all" else {which.value}, force=True)
    await refresh_team_list(interaction.guild)
    await interaction.followup.send("\n".join(report) or "Nothing to post.", ephemeral=True)



# Your server's roles, sorted into levels by name (used by /setup roles action:Auto-sort)
AUTO_SORT = {
    "community admin": "admin", "president": "admin",
    "senior authority": "higher_staff", "server manager": "higher_staff", "enforcement lead": "higher_staff",
    "head mod": "higher_staff",
    "senior mod": "staff", "moderator": "staff", "🛡️ pbl staff": "staff", "pbl staff": "staff", "🛡️ ptw staff": "staff", "ptw staff": "staff",
    "trial moderator": "lower_staff",
}


def roles_overview(g: discord.Guild) -> discord.Embed:
    lines = []
    for key, lvl in sorted(LEVELS.items(), key=lambda kv: -kv[1]):
        ids = role_level_ids(g.id, key)
        lines.append(f"**{LEVEL_NAME[lvl]}**\n" + (" ".join(f"<@&{i}>" for i in ids) or "*none*"))
    what = ("\n\n__What each level can do__ (each level can also do everything below it)\n"
            "🔰 **Lower Staff**: claim/close tickets, `/warn`, `/poll`, `/admin overview`\n"
            "🛡️ **Staff**: + `/team create`, `/strike`, `/unwarn`, `/announce`, `/giveaway`, `/activitycheck`, divisions, "
            "`/admin setresult` `void` `forcesign` `removeplayer` `fa`, approve team tickets\n"
            "⚔️ **Higher Staff**: + `/suspend`, `/unsuspend`, lift suspensions in bail tickets, `/admin deleteteam`, "
            "`/admin rosterlock`, `/playoffs start/cancel`\n"
            "👑 **Admin**: + every `/setup` command, `/purge`, new season\n\n"
            "*The server owner and anyone with the Administrator permission are always Admin.*")
    return embed("🛡️ Staff Levels", "\n\n".join(lines) + what, COLOR_GOOD)


@setup.command(name="roles", description="Sort your roles into Lower Staff, Staff, Higher Staff or Admin")
@app_commands.describe(action="What to do", role="The role (for Set / Remove)", level="The level (for Set)")
@app_commands.choices(action=[app_commands.Choice(name="✨ Auto-sort my staff roles", value="auto"),
                              app_commands.Choice(name="➕ Set a role's level", value="add"),
                              app_commands.Choice(name="➖ Remove a role", value="remove"),
                              app_commands.Choice(name="📋 Show levels", value="list")],
                      level=[app_commands.Choice(name="🔰 Lower Staff", value="lower_staff"),
                             app_commands.Choice(name="🛡️ Staff", value="staff"),
                             app_commands.Choice(name="⚔️ Higher Staff", value="higher_staff"),
                             app_commands.Choice(name="👑 Admin", value="admin")])
async def setup_roles(interaction: discord.Interaction, action: app_commands.Choice[str],
                      role: Optional[discord.Role] = None, level: Optional[app_commands.Choice[str]] = None):
    g = interaction.guild
    top = g.owner_id == interaction.user.id or interaction.user.guild_permissions.administrator
    if action.value == "list":
        return await interaction.response.send_message(embed=roles_overview(g), ephemeral=True)

    if action.value == "auto":
        done = []
        for r in g.roles:
            lvl = AUTO_SORT.get(r.name.strip().lower())
            if not lvl or (lvl == "admin" and not top):
                continue
            run("INSERT OR REPLACE INTO role_levels VALUES (?,?,?)", g.id, r.id, lvl)
            done.append(f"{r.mention} → {LEVEL_NAME[LEVELS[lvl]]}")
        msg = "Sorted:\n" + ("\n".join(done) or "No matching roles found.")
        await modlog(g, embed("🛡️ Staff Levels Auto-sorted", f"{msg}\nBy {interaction.user.mention}"))
        e = roles_overview(g)
        e.description = msg + "\n\n" + e.description
        return await interaction.response.send_message(embed=e, ephemeral=True)

    if not role:
        return await interaction.response.send_message("Pick a role.", ephemeral=True)
    if role.is_default():
        return await interaction.response.send_message("You can't make @everyone staff.", ephemeral=True)
    current = q1("SELECT level FROM role_levels WHERE guild_id=? AND role_id=?", g.id, role.id)
    # only the owner / Administrator can hand out or take away Admin, so nobody can promote themselves
    if ((level and level.value == "admin") or (current and current["level"] == "admin")) and not top:
        return await interaction.response.send_message("Only the server owner or someone with the **Administrator** "
                                                       "permission can change Admin roles.", ephemeral=True)
    if action.value == "add":
        if not level:
            return await interaction.response.send_message("Pick a level.", ephemeral=True)
        run("INSERT OR REPLACE INTO role_levels VALUES (?,?,?)", g.id, role.id, level.value)
        msg = f"{role.mention} is now **{level.name}**."
    else:
        run("DELETE FROM role_levels WHERE guild_id=? AND role_id=?", g.id, role.id)
        msg = f"{role.mention} no longer has a staff level."
    await modlog(g, embed("🛡️ Staff Levels Changed", f"{msg}\nBy {interaction.user.mention}"))
    e = roles_overview(g)
    e.description = msg + "\n\n" + e.description
    await interaction.response.send_message(embed=e, ephemeral=True)


@setup.command(name="unverified", description="Give ❓ Unverified to everyone who hasn't verified, and remove it from those who have")
async def setup_unverified(interaction: discord.Interaction):
    g = interaction.guild
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        role = await unverified_role(g, create=True)
    except discord.HTTPException:
        return await interaction.followup.send("I couldn't make the ❓ Unverified role. Give me Manage Roles.", ephemeral=True)
    if not cfg(g.id)["verified_role"]:
        return await interaction.followup.send("Verification isn't set up yet. Run `/setup verification` first.", ephemeral=True)
    added = removed = failed = 0
    for m in g.members:
        if m.bot:
            continue
        try:
            if not is_verified(m) and role not in m.roles:
                await m.add_roles(role, reason="Not verified")
                added += 1
            elif is_verified(m) and role in m.roles:
                await m.remove_roles(role, reason="Already verified")
                removed += 1
        except discord.HTTPException:
            failed += 1
    await interaction.followup.send(
        f"❓ Gave **Unverified** to **{added}** people and removed it from **{removed}** who are verified."
        + (f"\n⚠️ Couldn't change **{failed}**. Move my role above theirs." if failed else "")
        + "\n\nFrom now on, new members get it when they join and lose it when they verify.", ephemeral=True)



@setup.command(name="banlock", description="Make the ⛔ Banned role and hide every channel from it except bail")
async def setup_banlock(interaction: discord.Interaction):
    g = interaction.guild
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        role = await banned_role(g, create=True)
    except discord.HTTPException:
        return await interaction.followup.send("I couldn't make the ⛔ Banned role. Give me Manage Roles.", ephemeral=True)
    n = await apply_ban_lock(g, role)
    # anyone already serving a ban gets the role now
    given = 0
    for s_ in q("SELECT * FROM suspensions WHERE guild_id=? AND active=1 AND ends_at IS NULL", g.id):
        if g.get_member(s_["user_id"]):
            await set_banned(g, s_["user_id"], True)
            given += 1
    bail = chan(g, "bail")
    await interaction.followup.send(
        f"⛔ {role.mention} is locked out of **{n}** categories."
        + (f" They can still read {bail.mention} to pay bail or appeal." if bail else " ⚠️ I couldn't find the bail channel.")
        + (f"\nGave the role to **{given}** people who were already banned." if given else ""), ephemeral=True)


bot.tree.add_command(setup)

# ------------------------------- /crew -----------------------------------
crew = app_commands.Group(name="team", description="Team commands")


TEAM_COLORS = {
    "Red": 0xE63946, "Crimson": 0x9B111E, "Orange": 0xFF7A1A, "Gold": 0xF2C94C, "Yellow": 0xFFE14D,
    "Lime": 0x9BE564, "Green": 0x2FA25A, "Dark Green": 0x14532D, "Teal": 0x14B8A6, "Cyan": 0x22D3EE,
    "Sky Blue": 0x4FB8FF, "Blue": 0x2F6BFF, "Navy": 0x1E2A78, "Purple": 0x8B5CF6, "Violet": 0x6D28D9,
    "Pink": 0xFF5DA2, "Hot Pink": 0xFF1493, "Brown": 0x8B5A2B, "White": 0xF5F5F5, "Silver": 0xB8C2CC,
    "Gray": 0x6B7280, "Black": 0x111111,
}


@crew.command(name="create", description="Create a team (staff only)")
@app_commands.describe(owner="Who will own the team", name="Team name", color="Team color (used for the team's role and embeds)",
                       hex="Or type your own color as a hex code, like #FF7A1A", tag="Short tag, like BAL", color2="Optional second gradient color", hex2="Optional custom second hex color")
@app_commands.choices(color=[app_commands.Choice(name=n, value=n) for n in TEAM_COLORS],
                      color2=[app_commands.Choice(name=n, value=n) for n in TEAM_COLORS])
async def crew_create(interaction: discord.Interaction, owner: discord.Member, name: app_commands.Range[str, 2, 32],
                      color: app_commands.Choice[str],
                      hex: Optional[app_commands.Range[str, 3, 7]] = None,
                      tag: Optional[app_commands.Range[str, 1, 5]] = None,
                      color2: Optional[app_commands.Choice[str]] = None,
                      hex2: Optional[app_commands.Range[str, 3, 7]] = None):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(
            "Only staff can make teams. Ask in the make-a-team channel and staff will set it up for you.", ephemeral=True)
    team_color = discord.Color(TEAM_COLORS[color.value])
    if hex:
        team_color = parse_color(hex)
        if team_color is None:
            return await interaction.response.send_message("That hex code isn't valid. Try something like `#FF7A1A`.", ephemeral=True)
    second = parse_color(hex2 or color2.value) if (hex2 or color2) else None
    if (hex2 or color2) and second is None:
        return await interaction.response.send_message("Invalid second color.", ephemeral=True)
    label = color.name if not hex else hex.upper()
    if second is not None:
        label += " → " + (hex2.upper() if hex2 else color2.name)
    await command_defer(interaction, thinking=True)
    result = await create_team(interaction.guild, owner, name, team_color, tag, interaction.user, label, second)
    if isinstance(result, str):
        return await interaction.followup.send(result, ephemeral=True)
    await command_followup(interaction, embed=result)


def parse_color(text: str):
    """'Orange', 'hot pink' or '#FF7A1A' -> Color, else None."""
    t = (text or "").strip()
    for n, v in TEAM_COLORS.items():
        if n.lower() == t.lower():
            return discord.Color(v)
    try:
        return discord.Color(int(t.lstrip("#"), 16)) if 3 <= len(t.lstrip("#")) <= 6 else None
    except ValueError:
        return None


async def place_team_role(g: discord.Guild, role: discord.Role):
    """Moves a team role so it sits right above 🆓 Free Agent (and so below ⭐ Captain)."""
    c = cfg(g.id)
    fa = g.get_role(c["fa_role"] or 0) or discord.utils.get(g.roles, name="🆓 Free Agent")
    if not fa:
        return
    target = fa.position + 1  # one spot above Free Agent; Captain and the rest shift up
    if target >= g.me.top_role.position:
        return  # the bot can only move roles below its own
    try:
        await role.edit(position=target, reason="Team roles go between Captain and Free Agent")
    except discord.HTTPException:
        pass


async def create_team(g: discord.Guild, owner: discord.Member, name: str, team_color: discord.Color,
                      tag: Optional[str], made_by: discord.abc.User, color_label: str, second_color: Optional[discord.Color] = None):
    """Makes the team. Returns the announcement embed, or an error message string."""
    if owner.bot:
        return "A bot can't own a team."
    if membership(g.id, owner.id):
        return f"{owner.mention} is already on a team. They need to leave it first."
    if is_suspended(g.id, owner.id):
        return f"{owner.mention} is suspended and can't own a team."
    if crew_by_name(g.id, name):
        return "A team with that name already exists."
    if second_color is not None:
        if "ENHANCED_ROLE_COLORS" not in g.features:
            return "Enable Enhanced Role Styles in Server Boosts before creating a gradient team."
        if discord.version_info < (2, 6):
            return "Gradient roles require discord.py 2.6 or newer."
    role_id = None
    try:
        extra = {"secondary_colour": second_color} if second_color is not None else {}
        role = await g.create_role(name=name, color=team_color, hoist=True, mentionable=True, reason="Team created", **extra)
        role_id = role.id
        await place_team_role(g, role)
    except discord.HTTPException:
        return "Could not create the team role. Check Manage Roles and server boost perks."
    crew_id = run("INSERT INTO crews (guild_id, name, tag, role_id, created_at) VALUES (?,?,?,?,?)",
                  g.id, name, tag.upper()[:5] if tag else None, role_id, int(time.time()))
    run("INSERT INTO members VALUES (?,?,?, 'captain')", g.id, owner.id, crew_id)
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", g.id, owner.id)
    await give_role(g, owner.id, role_id, True)
    await sync_ranks(g, owner.id)
    c = crew_by_id(crew_id)
    e = embed("🏀 Team Created", f"**{crew_label(c)}**\nTeam Owner: {owner.mention}\n"
                                 f"Color: **{color_label}**\nMade by {made_by.mention}", team_color)
    await log(g, "transactions_ch", e)
    return e


@crew.command(name="info", description="Show a team's roster and record")
@app_commands.autocomplete(name=crew_autocomplete)
async def crew_info(interaction: discord.Interaction, name: Optional[str] = None):
    g = interaction.guild
    if name:
        c = crew_by_name(g.id, name)
    else:
        m = membership(g.id, interaction.user.id)
        c = crew_by_id(m["crew_id"]) if m else None
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    season = cfg(g.id)["season"]
    w, l, pf, pa = crew_record(c["id"], season)
    players = roster(c["id"])
    lines = [f"{RANK_ICON.get(p['rank'], '•')} <@{p['user_id']}>"
             + (f" `{player_position(g.id, p['user_id'])}`" if player_position(g.id, p['user_id']) else "")
             + (f" — {RANK_NAME[p['rank']]}" if p['rank'] != 'member' else "")
             for p in players]
    e = embed(crew_label(c))
    e.add_field(name="Division", value=c["division"] or NO_DIVISION, inline=False)
    sk, sn = streak(c["id"], season)
    e.add_field(name=f"Season {season} Record", value=f"**{w}-{l}**  (PF {pf} / PA {pa})"
                + (f"\nStreak: **{sk}{sn}**{streak_badge(c['id'], season)}" if sn else ""), inline=False)
    e.add_field(name=f"Roster ({len(players)}/{cfg(g.id)['roster_limit']})",
                value="\n".join(lines) or "Empty", inline=False)
    await command_reply(interaction, embed=e)


@crew.command(name="list", description="List all teams")
async def crew_list(interaction: discord.Interaction):
    rows = q("SELECT * FROM crews WHERE guild_id=? ORDER BY name", interaction.guild_id)
    if not rows:
        return await command_reply(interaction, "No teams yet. Staff can make one with `/team create`.")
    text = "\n".join(f"• **{crew_label(c)}** — {len(roster(c['id']))} players" for c in rows)
    await command_reply(interaction, embed=embed("Teams", text[:4000]))


@crew.command(name="sign", description="Offer a player a spot on your team")
async def crew_sign(interaction: discord.Interaction, player: discord.Member):
    g = interaction.guild
    c = leader_crew(interaction.user)
    if not c:
        return await interaction.response.send_message("Only the Team Owner, Head Coach or Captain can sign players.", ephemeral=True)
    if player.bot:
        return await interaction.response.send_message("You can't sign a bot.", ephemeral=True)
    if membership(g.id, player.id):
        return await interaction.response.send_message("That player is already on a team.", ephemeral=True)
    if is_suspended(g.id, player.id):
        return await interaction.response.send_message("That player is suspended and can't be signed.", ephemeral=True)
    blocked = move_block(g.id, player.id)
    if blocked:
        return await interaction.response.send_message(blocked, ephemeral=True)
    if len(roster(c["id"])) >= cfg(g.id)["roster_limit"]:
        return await interaction.response.send_message("Your roster is full.", ephemeral=True)
    if q1("SELECT 1 FROM offers WHERE crew_id=? AND user_id=? AND status='pending'", c["id"], player.id):
        return await interaction.response.send_message("You already have a pending offer to that player.", ephemeral=True)
    oid = run("INSERT INTO offers (guild_id, crew_id, user_id, status) VALUES (?,?,?, 'pending')", g.id, c["id"], player.id)
    view = buttons(("Accept", f"cw:offer:yes:{oid}", discord.ButtonStyle.success),
                   ("Decline", f"cw:offer:no:{oid}", discord.ButtonStyle.danger))
    dm = embed("📨 Team Offer", f"**{crew_label(c)}** wants to sign you in **{g.name}**!\n"
                               f"Offered by {interaction.user.mention}\n\nAccept or decline below.")
    try:
        await player.send(embed=dm, view=view)
        await interaction.response.send_message(
            embed=embed("📨 Offer Sent", f"Sent {player.mention} a team offer in their DMs."), ephemeral=True)
    except discord.HTTPException:
        # Their DMs are closed, so post the offer here instead
        e = embed("📨 Team Offer", f"{player.mention}, **{crew_label(c)}** wants to sign you!\n"
                                  f"Offered by {interaction.user.mention}\n(Your DMs are closed, so the offer is here.)")
        await interaction.response.send_message(content=player.mention, embed=e, view=view)


@crew.command(name="release", description="Release a player from your team")
async def crew_release(interaction: discord.Interaction, player: discord.Member):
    g = interaction.guild
    c = leader_crew(interaction.user)
    m = membership(g.id, player.id)
    if not c or not m or m["crew_id"] != c["id"]:
        return await interaction.response.send_message("That player isn't on a team you lead.", ephemeral=True)
    if m["rank"] == "captain":
        return await interaction.response.send_message("You can't release the Team Owner. Use `/team transfer` first.", ephemeral=True)
    if m["rank"] in ("coach", "co") and membership(g.id, interaction.user.id)["rank"] != "captain":
        return await interaction.response.send_message("Only the Team Owner can release a Head Coach or Captain.", ephemeral=True)
    blocked = move_block(g.id)
    if blocked:
        return await interaction.response.send_message(blocked, ephemeral=True)
    run("DELETE FROM members WHERE guild_id=? AND user_id=?", g.id, player.id)
    start_cooldown(g.id, player.id)
    await give_role(g, player.id, c["role_id"], False)
    await sync_ranks(g, player.id)
    e = embed("❌ Released", f"{player.mention} was released from **{crew_label(c)}**.", COLOR_BAD)
    await command_reply(interaction, embed=e)
    await log(g, "transactions_ch", e)


@crew.command(name="leave", description="Leave your team")
async def crew_leave(interaction: discord.Interaction):
    g = interaction.guild
    m = membership(g.id, interaction.user.id)
    if not m:
        return await interaction.response.send_message("You're not on a team.", ephemeral=True)
    if m["rank"] == "captain":
        return await interaction.response.send_message("Team Owners must `/team transfer` or `/team disband` first.", ephemeral=True)
    c = crew_by_id(m["crew_id"])
    blocked = move_block(g.id)
    if blocked:
        return await interaction.response.send_message(blocked, ephemeral=True)
    run("DELETE FROM members WHERE guild_id=? AND user_id=?", g.id, interaction.user.id)
    start_cooldown(g.id, interaction.user.id)
    await give_role(g, interaction.user.id, c["role_id"], False)
    await sync_ranks(g, interaction.user.id)
    e = embed("🚪 Left Team", f"{interaction.user.mention} left **{crew_label(c)}**.", COLOR_BAD)
    await command_reply(interaction, embed=e)
    await log(g, "transactions_ch", e)


@crew.command(name="promote", description="Make a player Head Coach or Captain (Team Owner only)")
@app_commands.describe(player="Player on your team", role="Their new role")
@app_commands.choices(role=[app_commands.Choice(name="Head Coach", value="coach"),
                            app_commands.Choice(name="Captain", value="co")])
async def crew_promote(interaction: discord.Interaction, player: discord.Member, role: app_commands.Choice[str]):
    await _set_rank(interaction, player, role.value, f"{RANK_ICON[role.value]} Promoted",
                    f"is now **{role.name}** of")


@crew.command(name="demote", description="Remove a player's Head Coach or Captain role (Team Owner only)")
async def crew_demote(interaction: discord.Interaction, player: discord.Member):
    await _set_rank(interaction, player, "member", "⬇️ Demoted", "is back to a regular player on")


async def _set_rank(interaction, player, rank, title, verb):
    g = interaction.guild
    me = membership(g.id, interaction.user.id)
    them = membership(g.id, player.id)
    if not me or me["rank"] != "captain":
        return await interaction.response.send_message("Only the Team Owner can do that.", ephemeral=True)
    if not them or them["crew_id"] != me["crew_id"] or them["rank"] == "captain":
        return await interaction.response.send_message("That player isn't a regular member of your team.", ephemeral=True)
    run("UPDATE members SET rank=? WHERE guild_id=? AND user_id=?", rank, g.id, player.id)
    await sync_ranks(g, player.id)
    c = crew_by_id(me["crew_id"])
    e = embed(title, f"{player.mention} {verb} **{crew_label(c)}**.")
    await command_reply(interaction, embed=e)
    await log(g, "transactions_ch", e)


@crew.command(name="transfer", description="Make another team member the Team Owner")
async def crew_transfer(interaction: discord.Interaction, player: discord.Member):
    g = interaction.guild
    me = membership(g.id, interaction.user.id)
    them = membership(g.id, player.id)
    if not me or me["rank"] != "captain":
        return await interaction.response.send_message("Only the Team Owner can do that.", ephemeral=True)
    if not them or them["crew_id"] != me["crew_id"] or player.id == interaction.user.id:
        return await interaction.response.send_message("That player isn't on your team.", ephemeral=True)
    run("UPDATE members SET rank='co' WHERE guild_id=? AND user_id=?", g.id, interaction.user.id)
    run("UPDATE members SET rank='captain' WHERE guild_id=? AND user_id=?", g.id, player.id)
    await sync_ranks(g, interaction.user.id)
    await sync_ranks(g, player.id)
    c = crew_by_id(me["crew_id"])
    e = embed("👑 New Team Owner", f"{player.mention} is the new Team Owner of **{crew_label(c)}**.")
    await command_reply(interaction, embed=e)
    await log(g, "transactions_ch", e)


@crew.command(name="disband", description="Delete your team (Team Owner only)")
async def crew_disband(interaction: discord.Interaction):
    me = membership(interaction.guild_id, interaction.user.id)
    if not me or me["rank"] != "captain":
        return await interaction.response.send_message("Only the Team Owner can disband the team.", ephemeral=True)
    c = crew_by_id(me["crew_id"])
    await interaction.response.send_message(
        embed=embed("⚠️ Disband team?", f"This deletes **{crew_label(c)}** and frees every player. Are you sure?", COLOR_BAD),
        view=buttons(("Yes, disband", f"cw:disband:{c['id']}", discord.ButtonStyle.danger)),
        ephemeral=True)


async def delete_crew(guild: discord.Guild, c):
    players = roster(c["id"])
    for p in players:
        await give_role(guild, p["user_id"], c["role_id"], False)
    run("DELETE FROM members WHERE crew_id=?", c["id"])
    for p in players:
        await sync_ranks(guild, p["user_id"])
    run("UPDATE wars SET status='cancelled' WHERE (crew_a=? OR crew_b=?) AND status IN ('pending','accepted','reported','disputed')",
        c["id"], c["id"])
    run("UPDATE offers SET status='void' WHERE crew_id=? AND status='pending'", c["id"])
    run("UPDATE trades SET status='void' WHERE (crew_a=? OR crew_b=?) AND status='pending'", c["id"], c["id"])
    run("DELETE FROM crews WHERE id=?", c["id"])
    role = guild.get_role(c["role_id"]) if c["role_id"] else None
    if role:
        try:
            await role.delete(reason="Team disbanded")
        except discord.HTTPException:
            pass
    await log(guild, "transactions_ch", embed("💥 Team Disbanded", f"**{crew_label(c)}** has been disbanded.", COLOR_BAD))


bot.tree.add_command(crew)

# ------------------------------- /war ------------------------------------
war = app_commands.Group(name="war", description="Team war commands")


def war_title(w):
    a, b = crew_by_id(w["crew_a"]), crew_by_id(w["crew_b"])
    an = crew_label(a) if a else "Deleted team"
    bn = crew_label(b) if b else "Deleted team"
    return f"War #{w['id']} • {an} vs {bn} ({w['format']})"


@war.command(name="challenge", description="Challenge another team to a war")
@app_commands.autocomplete(opponent=crew_autocomplete)
@app_commands.choices(format=[app_commands.Choice(name=f, value=f) for f in FORMATS])
@app_commands.describe(when="When the war happens, e.g. 'Tonight 8pm EST'")
async def war_challenge(interaction: discord.Interaction, opponent: str,
                        format: app_commands.Choice[str], when: str):
    g = interaction.guild
    mine = leader_crew(interaction.user)
    if not mine:
        return await interaction.response.send_message("Only the Team Owner, Head Coach or Captain can challenge.", ephemeral=True)
    opp = crew_by_name(g.id, opponent)
    if not opp or opp["id"] == mine["id"]:
        return await interaction.response.send_message("Pick a different, existing team.", ephemeral=True)
    size = FORMAT_SIZE[format.value]
    if len(roster(mine["id"])) < size:
        return await interaction.response.send_message(f"Your team needs at least {size} players for {format.value}.", ephemeral=True)
    wid = run("""INSERT INTO wars (guild_id, season, crew_a, crew_b, format, scheduled, status, created_at)
                 VALUES (?,?,?,?,?,?, 'pending', ?)""",
              g.id, cfg(g.id)["season"], mine["id"], opp["id"], format.value, when, int(time.time()))
    w = q1("SELECT * FROM wars WHERE id=?", wid)
    team_role = g.get_role(opp["role_id"]) if opp["role_id"] else None
    if team_role and not team_role.is_default() and (team_role.mentionable or interaction.channel.permissions_for(g.me).mention_everyone):
        target = team_role.mention
        mentions = discord.AllowedMentions(everyone=False, roles=[team_role], users=False, replied_user=False)
    else:
        # If the role is missing or cannot be pinged, notify the opposing roster directly.
        players = [discord.Object(id=p["user_id"]) for p in roster(opp["id"])]
        target = " ".join(p.mention if hasattr(p, "mention") else f"<@{p.id}>" for p in players)
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=players, replied_user=False)
    e = embed("⚔️ Team War Challenge", f"**{war_title(w)}**\n🕒 {when}\n\n{crew_label(opp)} leaders, accept or decline below.")
    await interaction.response.send_message(
        content=target, embed=e, allowed_mentions=mentions,
        view=buttons(("Accept", f"cw:war:accept:{wid}", discord.ButtonStyle.success),
                     ("Decline", f"cw:war:decline:{wid}", discord.ButtonStyle.danger)))


@war.command(name="report", description="Report the score of a war")
@app_commands.describe(war_id="War number", your_score="Your team's score", their_score="Opponent's score")
async def war_report(interaction: discord.Interaction, war_id: int,
                     your_score: app_commands.Range[int, 0, 999], their_score: app_commands.Range[int, 0, 999]):
    g = interaction.guild
    w = q1("SELECT * FROM wars WHERE id=? AND guild_id=?", war_id, g.id)
    mine = leader_crew(interaction.user)
    if not w or not mine or mine["id"] not in (w["crew_a"], w["crew_b"]):
        return await interaction.response.send_message("You're not a team leader in that war.", ephemeral=True)
    if w["status"] != "accepted":
        return await interaction.response.send_message(f"That war is `{w['status']}` and can't be reported.", ephemeral=True)
    if your_score == their_score:
        return await interaction.response.send_message("Basketball games can't end in a tie.", ephemeral=True)
    sa, sb = (your_score, their_score) if mine["id"] == w["crew_a"] else (their_score, your_score)
    run("UPDATE wars SET status='confirmed', score_a=?, score_b=?, reported_by=? WHERE id=?", sa, sb, mine["id"], war_id)
    a, b = crew_by_id(w["crew_a"]), crew_by_id(w["crew_b"])
    winner = a if sa > sb else b
    e = embed("🏆 Final Result", f"**{war_title(w)}**\n**{sa} - {sb}**\n\nWinner: **{crew_label(winner)}**\n"
                                f"Reported by {interaction.user.mention}\n\n"
                                f"*Score wrong? The other team's leaders can press Dispute and staff will check it.*", COLOR_GOOD)
    await interaction.response.send_message(
        embed=e, view=buttons(("⚠️ Dispute", f"cw:war:dispute:{war_id}", discord.ButtonStyle.danger)))
    await log(g, "results_ch", embed("🏆 Final Result", f"**{war_title(w)}**\n**{sa} - {sb}**\n\n"
                                                       f"Winner: **{crew_label(winner)}**", COLOR_GOOD))
    await after_war_final(g, war_id)
    size = FORMAT_SIZE[w["format"]]
    await interaction.followup.send(f"Pick **everyone who played**, from both teams (up to {size * 2}). "
                                    "This is what counts toward player stats:",
                                    view=player_picker(war_id, 0, size * 2), ephemeral=True)


@war.command(name="cancel", description="Cancel a war that hasn't been played")
async def war_cancel(interaction: discord.Interaction, war_id: int):
    w = q1("SELECT * FROM wars WHERE id=? AND guild_id=?", war_id, interaction.guild_id)
    mine = leader_crew(interaction.user)
    allowed = is_staff(interaction.user) or (mine and w and mine["id"] in (w["crew_a"], w["crew_b"]))
    if not w or not allowed:
        return await interaction.response.send_message("You can't cancel that war.", ephemeral=True)
    if w["status"] not in ("pending", "accepted"):
        return await interaction.response.send_message(f"That war is `{w['status']}` — ask staff.", ephemeral=True)
    run("UPDATE wars SET status='cancelled' WHERE id=?", war_id)
    e = embed("🚫 War Cancelled", f"{war_title(w)}\nCancelled by {interaction.user.mention}", COLOR_BAD)
    await command_reply(interaction, embed=e)
    await log(interaction.guild, "wars_ch", e)


@war.command(name="list", description="Upcoming and recent wars")
async def war_list(interaction: discord.Interaction):
    g = interaction.guild_id
    up = q("SELECT * FROM wars WHERE guild_id=? AND status IN ('pending','accepted','reported','disputed') ORDER BY id DESC LIMIT 10", g)
    done = q("SELECT * FROM wars WHERE guild_id=? AND status='confirmed' ORDER BY id DESC LIMIT 10", g)
    e = embed("🏀 Team Wars")
    e.add_field(name="Open", value="\n".join(f"`{w['status']}` {war_title(w)} — {w['scheduled']}" for w in up) or "None", inline=False)
    e.add_field(name="Recent Results", value="\n".join(f"{war_title(w)} — **{w['score_a']}-{w['score_b']}**" for w in done) or "None", inline=False)
    await command_reply(interaction, embed=e)


bot.tree.add_command(war)

# ------------------------- standings / stats -----------------------------


NO_DIVISION = "No Division"


def ranked_by_division(guild_id):
    """{division name: [(team row, wins, losses, point diff), ...]} sorted best record first.
    Ties: fewer losses, then point difference, then name."""
    season = cfg(guild_id)["season"]
    groups = {}
    for c in q("SELECT * FROM crews WHERE guild_id=?", guild_id):
        w, l, pf, pa = crew_record(c["id"], season)
        groups.setdefault(c["division"] or NO_DIVISION, []).append((c, w, l, pf - pa))
    for rows in groups.values():
        rows.sort(key=lambda r: (-r[1], r[2], -r[3], r[0]["name"].lower()))
    # named divisions alphabetically, teams without one at the end
    return dict(sorted(groups.items(), key=lambda kv: (kv[0] == NO_DIVISION, kv[0].lower())))


def division_embed(guild_id, title, note=None, strikes=False):
    e = embed(title, note or "")
    for div, rows in ranked_by_division(guild_id).items():
        lines = []
        for i, (c, w, l, diff) in enumerate(rows, 1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"`{i}.`")
            st = len(active_strikes(c["id"])) if strikes else 0
            lines.append(f"{medal} **{crew_label(c)}** — **{w}-{l}** ({diff:+})" + streak_badge(c["id"], cfg(guild_id)["season"])
                         + (f" ⚠️{st}" if st else ""))
        text = "\n".join(lines)
        # an embed field holds 1024 characters, so long divisions spill into extra fields
        part = 1
        while text:
            chunk = text[:1024]
            if len(text) > 1024:
                chunk = chunk[:chunk.rfind("\n")]
            e.add_field(name=f"🏀 {div}" + (f" (cont.)" if part > 1 else "") + f" — {len(rows)} teams" * (part == 1),
                        value=chunk, inline=False)
            text = text[len(chunk):].lstrip("\n")
            part += 1
        if len(e.fields) >= 24:
            break
    if not e.fields:
        e.description = (e.description or "") + "No teams yet."
    e.timestamp = discord.utils.utcnow()
    return e


@bot.tree.command(name="standings", description="Team standings for this season, by division")
async def standings(interaction: discord.Interaction):
    season = cfg(interaction.guild_id)["season"]
    await command_reply(interaction, embed=division_embed(interaction.guild_id, f"🏆 Season {season} Standings"))


division = app_commands.Group(name="division", description="Divisions")


async def division_autocomplete(interaction: discord.Interaction, current: str):
    rows = q("SELECT DISTINCT division FROM crews WHERE guild_id=? AND division IS NOT NULL AND division LIKE ? "
             "ORDER BY division LIMIT 25", interaction.guild_id, f"%{current}%")
    opts = [app_commands.Choice(name=r["division"], value=r["division"]) for r in rows]
    if current and all(o.value.lower() != current.lower() for o in opts):
        opts.insert(0, app_commands.Choice(name=f"New division: {current}", value=current))
    return opts[:25]


@division.command(name="set", description="Put a team in a division (staff only)")
@app_commands.describe(team="The team", division="Division name, like East, West or Division 1")
@app_commands.autocomplete(team=crew_autocomplete, division=division_autocomplete)
async def division_set(interaction: discord.Interaction, team: str, division: app_commands.Range[str, 1, 40]):
    if not is_staff(interaction.user):
        return await interaction.response.send_message("Staff only.", ephemeral=True)
    c = crew_by_name(interaction.guild_id, team)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    run("UPDATE crews SET division=? WHERE id=?", division.strip(), c["id"])
    e = embed("🏀 Division Set", f"**{crew_label(c)}** is now in **{division.strip()}**.", COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await log(interaction.guild, "transactions_ch", e)


@division.command(name="remove", description="Take a team out of its division (staff only)")
@app_commands.autocomplete(team=crew_autocomplete)
async def division_remove(interaction: discord.Interaction, team: str):
    if not is_staff(interaction.user):
        return await interaction.response.send_message("Staff only.", ephemeral=True)
    c = crew_by_name(interaction.guild_id, team)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    run("UPDATE crews SET division=NULL WHERE id=?", c["id"])
    await refresh_power_rankings(interaction.guild)
    await command_reply(interaction, embed=embed("🏀 Division Removed", f"**{crew_label(c)}** has no division now."))


@division.command(name="list", description="See every division and its teams")
async def division_list(interaction: discord.Interaction):
    await command_reply(interaction, embed=division_embed(interaction.guild_id, "🏀 Divisions"))


bot.tree.add_command(division)


@bot.tree.command(name="leaderboard", description="Top players by war wins this season")
async def leaderboard(interaction: discord.Interaction):
    g = interaction.guild_id
    season = cfg(g)["season"]
    users = {r["user_id"] for r in q("""SELECT DISTINCT wp.user_id FROM war_players wp JOIN wars w ON w.id=wp.war_id
                                         WHERE w.guild_id=? AND w.season=? AND w.status='confirmed'""", g, season)}
    rows = sorted(((uid, *player_record(g, uid, season)) for uid in users), key=lambda r: (r[1], -r[2]), reverse=True)
    lines = [f"`{i}.` <@{uid}> — **{w}W** {l}L" for i, (uid, w, l) in enumerate(rows[:20], 1)]
    await command_reply(interaction, embed=embed(f"⭐ Season {season} Player Leaderboard", "\n".join(lines) or "No games yet."))


@bot.tree.command(name="stats", description="Show a player card")
async def stats(interaction: discord.Interaction, player: Optional[discord.Member] = None):
    await player_card(interaction, player or interaction.user)


# ------------------------------- /fa -------------------------------------
fa = app_commands.Group(name="fa", description="Free agency")


@fa.command(name="join", description="List yourself as a free agent")
@app_commands.describe(note="Position, playstyle, availability, etc.")
async def fa_join(interaction: discord.Interaction, note: Optional[app_commands.Range[str, 0, 200]] = None):
    g = interaction.guild
    if not is_verified(interaction.user):
        return await interaction.response.send_message("Verify first.", ephemeral=True)
    if membership(g.id, interaction.user.id):
        return await interaction.response.send_message("You're on a team already.", ephemeral=True)
    if is_suspended(g.id, interaction.user.id):
        return await interaction.response.send_message("You're suspended, so you can't sign up as a free agent.", ephemeral=True)
    run("INSERT OR REPLACE INTO free_agents VALUES (?,?,?,?)", g.id, interaction.user.id, note or "", int(time.time()))
    await sync_ranks(g, interaction.user.id)
    e = embed("🆓 New Free Agent", f"{interaction.user.mention}\n{note or ''}")
    e.set_thumbnail(url=interaction.user.display_avatar.url)
    await command_reply(interaction, embed=e, ephemeral=bool(chan(g, "free_agents")))
    if not await post(g, "free_agents", e):
        await log(g, "transactions_ch", e)


@fa.command(name="leave", description="Remove yourself from the free agent list")
async def fa_leave(interaction: discord.Interaction):
    await sync_ranks(interaction.guild, interaction.user.id)
    await interaction.response.send_message("Verified players without a team are automatically free agents until signed.", ephemeral=True)


@fa.command(name="list", description="See all free agents")
async def fa_list(interaction: discord.Interaction):
    rows = q("SELECT * FROM free_agents WHERE guild_id=? ORDER BY created_at DESC LIMIT 30", interaction.guild_id)
    text = "\n".join(f"• <@{r['user_id']}> {('— ' + r['note']) if r['note'] else ''}" for r in rows)
    await command_reply(interaction, embed=embed("🆓 Free Agents", text or "Nobody is listed right now."))


bot.tree.add_command(fa)

# ------------------------------- /trade ----------------------------------


@bot.tree.command(name="trade", description="Propose a 1-for-1 player trade with another team")
@app_commands.describe(give="Player from your team", receive="Player you want from their team")
async def trade(interaction: discord.Interaction, give: discord.Member, receive: discord.Member):
    g = interaction.guild
    mine = leader_crew(interaction.user)
    mg, mr = membership(g.id, give.id), membership(g.id, receive.id)
    if not mine or not mg or mg["crew_id"] != mine["id"]:
        return await interaction.response.send_message("`give` must be on the team you lead.", ephemeral=True)
    if not mr or mr["crew_id"] == mine["id"]:
        return await interaction.response.send_message("`receive` must be on a different team.", ephemeral=True)
    if mg["rank"] == "captain" or mr["rank"] == "captain":
        return await interaction.response.send_message("Team Owners can't be traded.", ephemeral=True)
    blocked = move_block(g.id)
    if blocked:
        return await interaction.response.send_message(blocked, ephemeral=True)
    other = crew_by_id(mr["crew_id"])
    tid = run("INSERT INTO trades (guild_id, crew_a, crew_b, give_user, get_user, status) VALUES (?,?,?,?,?, 'pending')",
              g.id, mine["id"], other["id"], give.id, receive.id)
    leaders = " ".join(f"<@{p['user_id']}>" for p in roster(other["id"]) if p["rank"] in LEADER_RANKS)
    e = embed("🔄 Trade Proposal",
              f"**{crew_label(mine)}** sends {give.mention}\n**{crew_label(other)}** sends {receive.mention}")
    await interaction.response.send_message(
        content=leaders, embed=e,
        view=buttons(("Accept", f"cw:trade:yes:{tid}", discord.ButtonStyle.success),
                     ("Decline", f"cw:trade:no:{tid}", discord.ButtonStyle.danger)))


# ------------------------------- /admin ----------------------------------
admin = GatedGroup(name="admin", description="Staff tools", level="staff")


async def staff_only(interaction) -> bool:
    if not is_staff(interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return False
    return True


@admin.command(name="setresult", description="Set or fix a war's final score")
async def admin_setresult(interaction: discord.Interaction, war_id: int,
                          score_a: app_commands.Range[int, 0, 999], score_b: app_commands.Range[int, 0, 999]):
    if not await staff_only(interaction):
        return
    w = q1("SELECT * FROM wars WHERE id=? AND guild_id=?", war_id, interaction.guild_id)
    if not w or score_a == score_b:
        return await interaction.response.send_message("War not found, or scores are tied.", ephemeral=True)
    run("UPDATE wars SET status='confirmed', score_a=?, score_b=? WHERE id=?", score_a, score_b, war_id)
    e = embed("🛠️ Result Set by Staff", f"{war_title(w)}\nFinal: **{score_a} - {score_b}**", COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await log(interaction.guild, "results_ch", e)
    await after_war_final(interaction.guild, war_id)


@admin.command(name="deleteteam", description="Force-delete a team")
@app_commands.autocomplete(name=crew_autocomplete)
async def admin_deletecrew(interaction: discord.Interaction, name: str):
    if not await staff_only(interaction):
        return
    c = crew_by_name(interaction.guild_id, name)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    await command_defer(interaction)
    await delete_crew(interaction.guild, c)
    await command_followup(interaction, f"Deleted **{crew_label(c)}**.")


admin_fa = app_commands.Group(name="fa", description="Staff free agent tools", parent=admin)


@admin_fa.command(name="join", description="Force someone onto the free agent list")
@app_commands.describe(player="Who to make a free agent", note="Optional note, like position or availability")
async def admin_fa_join(interaction: discord.Interaction, player: discord.Member,
                        note: Optional[app_commands.Range[str, 0, 200]] = None):
    if not await staff_only(interaction):
        return
    g = interaction.guild
    if player.bot or not is_verified(player):
        return await interaction.response.send_message("Only verified human players can be free agents.", ephemeral=True)
    if membership(g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} is on a team. Release them first.", ephemeral=True)
    if is_suspended(g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} is suspended and can't be a free agent.", ephemeral=True)
    if q1("SELECT 1 FROM free_agents WHERE guild_id=? AND user_id=?", g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} is already a free agent.", ephemeral=True)
    run("INSERT OR REPLACE INTO free_agents VALUES (?,?,?,?)", g.id, player.id, note or "", int(time.time()))
    await sync_ranks(g, player.id)
    e = embed("🆓 New Free Agent", f"{player.mention}\n{note or ''}\n\n*Added by staff ({interaction.user.mention})*")
    e.set_thumbnail(url=player.display_avatar.url)
    await command_reply(interaction, embed=e, ephemeral=bool(chan(g, "free_agents")))
    if not await post(g, "free_agents", e):
        await log(g, "transactions_ch", e)
    await modlog(g, e)


@admin_fa.command(name="remove", description="Take someone off the free agent list")
async def admin_fa_remove(interaction: discord.Interaction, player: discord.Member):
    if not await staff_only(interaction):
        return
    g = interaction.guild
    if is_verified(player) and not membership(g.id, player.id) and not is_suspended(g.id, player.id):
        return await interaction.response.send_message("Verified unsigned players are automatically free agents until signed.", ephemeral=True)
    if not q1("SELECT 1 FROM free_agents WHERE guild_id=? AND user_id=?", g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} isn't a free agent.", ephemeral=True)
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", g.id, player.id)
    await sync_ranks(g, player.id)
    e = embed("🆓 Free Agent Removed", f"{player.mention} was taken off the free agent list by {interaction.user.mention}.")
    await interaction.response.send_message(embed=e, ephemeral=True)
    await modlog(g, e)


@admin.command(name="forcesign", description="Sign a free agent straight onto a team, no offer needed")
@app_commands.describe(player="A free agent (must be on the /fa list)", team="The team to put them on")
@app_commands.autocomplete(team=crew_autocomplete)
async def admin_forcesign(interaction: discord.Interaction, player: discord.Member, team: str):
    if not await staff_only(interaction):
        return
    g = interaction.guild
    c = crew_by_name(g.id, team)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    if membership(g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} is already on a team. Force sign only works on free agents.",
                                                       ephemeral=True)
    if not q1("SELECT 1 FROM free_agents WHERE guild_id=? AND user_id=?", g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} isn't a free agent. They need to run `/fa join` first.",
                                                       ephemeral=True)
    if is_suspended(g.id, player.id):
        return await interaction.response.send_message(f"{player.mention} is suspended and can't be signed.", ephemeral=True)
    if len(roster(c["id"])) >= cfg(g.id)["roster_limit"]:
        return await interaction.response.send_message(f"**{crew_label(c)}** has a full roster.", ephemeral=True)
    run("UPDATE offers SET status='void' WHERE guild_id=? AND user_id=? AND status='pending'", g.id, player.id)
    run("INSERT INTO members VALUES (?,?,?, 'member')", g.id, player.id, c["id"])
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", g.id, player.id)
    await give_role(g, player.id, c["role_id"], True)
    await sync_ranks(g, player.id)
    e = embed("✍️ Force Signed", f"{player.mention} was signed to **{crew_label(c)}** by staff ({interaction.user.mention}).", COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await log(g, "transactions_ch", e)
    await modlog(g, e)
    await notify_owner(g, c, e)
    try:
        await player.send(embed=embed(f"✍️ You were signed in {g.name}", f"Staff signed you to **{crew_label(c)}**.", COLOR_GOOD))
    except discord.HTTPException:
        pass


@admin.command(name="removeplayer", description="Remove a player from their team")
async def admin_removeplayer(interaction: discord.Interaction, player: discord.Member):
    if not await staff_only(interaction):
        return
    m = membership(interaction.guild_id, player.id)
    if not m:
        return await interaction.response.send_message("They're not on a team.", ephemeral=True)
    if m["rank"] == "captain":
        return await interaction.response.send_message("That's the Team Owner — use `/admin deleteteam` or have them transfer.", ephemeral=True)
    c = crew_by_id(m["crew_id"])
    run("DELETE FROM members WHERE guild_id=? AND user_id=?", interaction.guild_id, player.id)
    start_cooldown(interaction.guild_id, player.id)
    await give_role(interaction.guild, player.id, c["role_id"], False)
    await sync_ranks(interaction.guild, player.id)
    e = embed("🛠️ Removed by Staff", f"{player.mention} removed from **{crew_label(c)}**.", COLOR_BAD)
    await command_reply(interaction, embed=e)
    await log(interaction.guild, "transactions_ch", e)


@admin.command(name="giverole", description="Give (or remove) a role for everyone, or for everyone on one team")
@app_commands.describe(role="The role to give or remove",
                       team="Only people on this team (leave empty to do everyone in the server)",
                       action="Give the role or take it away (default: give)")
@app_commands.choices(action=[app_commands.Choice(name="Give", value="give"),
                              app_commands.Choice(name="Remove", value="remove")])
@app_commands.autocomplete(team=crew_autocomplete)
async def admin_giverole(interaction: discord.Interaction, role: discord.Role, team: Optional[str] = None,
                         action: Optional[app_commands.Choice[str]] = None):
    g = interaction.guild
    giving = (action.value if action else "give") == "give"

    # ---- safety checks ----
    if role.is_default():
        return await interaction.response.send_message("You can't use @everyone for this.", ephemeral=True)
    if role.managed:
        return await interaction.response.send_message("That role is managed by a bot or integration, so it can't be handed out.", ephemeral=True)
    if role >= g.me.top_role:
        return await interaction.response.send_message(
            f"I can't manage {role.mention} because it's above my highest role. Drag my bot role above it in Server Settings → Roles.",
            ephemeral=True)
    if interaction.user.id != g.owner_id and role >= interaction.user.top_role:
        return await interaction.response.send_message("You can only hand out roles that are below your own highest role.", ephemeral=True)

    c = None
    if team:
        c = crew_by_name(g.id, team)
        if not c:
            return await interaction.response.send_message("Team not found.", ephemeral=True)

    await command_defer(interaction)

    # ---- who gets it ----
    if c:
        members = [m for m in (g.get_member(r["user_id"]) for r in roster(c["id"])) if m]
        scope = f"everyone on **{crew_label(c)}**"
    else:
        if not g.chunked:
            await g.chunk()
        members = [m for m in g.members if not m.bot]
        scope = "everyone in the server"

    if giving:
        todo = [m for m in members if role not in m.roles]
    else:
        todo = [m for m in members if role in m.roles]
    skipped = len(members) - len(todo)

    if not todo:
        return await command_followup(interaction,
            f"Nothing to do. {len(members)} member(s) already " + ("have" if giving else "don't have") + f" {role.mention}.")

    if len(todo) > 50:
        await command_followup(interaction, f"Working on it… {len(todo)} members to update. This can take a few minutes.")

    # ---- do it ----
    done = failed = 0
    reason = f"/admin giverole by {interaction.user} ({interaction.user.id})"
    for m in todo:
        try:
            await (m.add_roles(role, reason=reason) if giving else m.remove_roles(role, reason=reason))
            done += 1
        except discord.HTTPException:
            failed += 1

    verb = "given to" if giving else "removed from"
    lines = [f"{role.mention} {verb} **{done}** member(s) ({scope})."]
    if skipped:
        lines.append(f"Skipped {skipped} who " + ("already had it." if giving else "didn't have it."))
    if failed:
        lines.append(f"⚠️ Failed for {failed} member(s) (usually their top role is above mine).")
    e = embed("🎭 Role " + ("Given" if giving else "Removed"), "\n".join(lines), COLOR_GOOD if not failed else COLOR_MAIN)
    try:
        await command_followup(interaction, embed=e)
    except discord.HTTPException:  # the 15 minute interaction window ran out on a big server
        if interaction.channel:
            await interaction.channel.send(embed=e)
    await modlog(g, e)


bot.tree.add_command(admin)

# ==========================================================================
#  LEAGUE OPERATIONS: suspensions, strikes, tickets, verification,
#  announcements, polls, giveaways, power rankings, team list, LFG, welcome
# ==========================================================================

def now() -> int:
    return int(time.time())


def staff_role_mention(guild: discord.Guild) -> str:
    rid = cfg(guild.id)["staff_role"]
    return f"<@&{rid}>" if rid else ""


DURATIONS = {"1 Day": 86400, "3 Days": 3 * 86400, "1 Week": 7 * 86400, "1 Month": 30 * 86400, "Ban": 0}

# Each offense: label, then its tiers in order (1st time, 2nd time, ...) with the bail price for each.
OFFENSES = {
    "backdooring": ("🚪 Backdooring a team", [("1 Day", 5), ("3 Days", 10), ("1 Week", 15), ("1 Month", 25), ("Ban", 35)]),
    "noshow":      ("👻 No-showing a scheduled war", [("3 Days", 5), ("1 Week", 7), ("1 Month", 15)]),
    "fakescore":   ("📝 Fake score report", [("1 Week", 10), ("1 Month", 20), ("Ban", 25)]),
    "cheating":    ("💻 Cheating / exploiting", [("1 Week", 15), ("1 Month", 25), ("Ban", 35)]),
    "banevasion":  ("🥷 Ban evasion", [("Ban", 50)]),
}
WARN_OFFENSE = ("⚠️ 3 warnings", "3 Days", 5)   # automatic suspension from /warn
OFFENSE_LIMIT = 5                              # 5th offense of any kind = automatic ban
AUTO_BAN_PRICE = 50


def offense_label(key):
    if key == "warnings":
        return WARN_OFFENSE[0]
    return OFFENSES[key][0] if key in OFFENSES else (key or "Other")


def tier_price(guild_id, offense, tier):
    """Bail for this offense at this tier (staff can change it with /setup bail)."""
    custom = sget_text(guild_id, f"bail_{offense}_{tier}")
    if custom:
        return float(custom)
    for t, p in OFFENSES.get(offense, ("", []))[1]:
        if t == tier:
            return float(p)
    if offense == "warnings":
        return float(WARN_OFFENSE[2])
    return float(AUTO_BAN_PRICE if tier == "Ban" else 5)


def offense_count(guild_id, user_id, offense=None):
    """Offenses that still count (cleared ones don't)."""
    if offense:
        return q1("SELECT COUNT(*) AS n FROM suspensions WHERE guild_id=? AND user_id=? AND offense=? AND COALESCE(cleared,0)=0",
                  guild_id, user_id, offense)["n"]
    return q1("SELECT COUNT(*) AS n FROM suspensions WHERE guild_id=? AND user_id=? AND COALESCE(cleared,0)=0",
              guild_id, user_id)["n"]


CLEAR_DEFAULTS = {1: 5, 2: 10, 3: 15, 4: 20, "all": 20}


def clear_price(guild_id, n, have=None) -> float:
    """Price to clear n offenses. Clearing "all" costs the same as clearing however many they have."""
    if n == "all":
        n = min(max(have or 4, 1), 4)
    custom = sget_text(guild_id, f"clear_{n}")
    return float(custom) if custom else float(CLEAR_DEFAULTS[n])


def clear_offenses(guild_id, user_id, n) -> int:
    """Clears the oldest n offenses (or all of them). Returns how many were cleared."""
    rows = q("SELECT id FROM suspensions WHERE guild_id=? AND user_id=? AND COALESCE(cleared,0)=0 ORDER BY created_at",
             guild_id, user_id)
    pick = rows if n == "all" else rows[:int(n)]
    for r in pick:
        run("UPDATE suspensions SET cleared=1 WHERE id=?", r["id"])
    return len(pick)


@bot.tree.command(name="clearoffenses", description="Clear someone's offenses (Higher Staff+)")
@app_commands.describe(player="Whose offenses", amount="How many to clear (oldest first)")
@app_commands.choices(amount=[app_commands.Choice(name=f"{n} offense{'s' if n > 1 else ''}", value=str(n)) for n in (1, 2, 3, 4)]
                      + [app_commands.Choice(name="All offenses", value="all")])
async def clearoffenses_cmd(interaction: discord.Interaction, player: discord.Member, amount: app_commands.Choice[str]):
    n = "all" if amount.value == "all" else int(amount.value)
    done = clear_offenses(interaction.guild_id, player.id, n)
    e = embed("🧹 Offenses Cleared", f"Cleared **{done}** offense{'s' if done != 1 else ''} for {player.mention}.\n"
                                    f"They now have **{offense_count(interaction.guild_id, player.id)}/{OFFENSE_LIMIT}**.\n"
                                    f"By {interaction.user.mention}", COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await modlog(interaction.guild, e)


async def banned_role(guild: discord.Guild, create=False):
    rid = cfg(guild.id)["banned_role"]
    role = guild.get_role(rid) if rid else discord.utils.get(guild.roles, name="⛔ Banned")
    if not role and create:
        role = await guild.create_role(name="⛔ Banned", color=discord.Color.from_rgb(40, 0, 0), hoist=False,
                                       reason="Ban role")
    if role:
        run("UPDATE config SET banned_role=? WHERE guild_id=?", role.id, guild.id)
    return role


async def apply_ban_lock(guild: discord.Guild, role: discord.Role) -> int:
    """⛔ Banned can't see or type anywhere, except reading the bail channel (to pay or appeal).
    Their own ticket channels still work because tickets give the person access directly."""
    bail = chan(guild, "bail")
    changed = 0
    for cat in guild.categories:
        if cat.name == "🎫 ┃ OPEN TICKETS":
            continue
        try:
            await cat.set_permissions(role, view_channel=False, send_messages=False, connect=False, add_reactions=False,
                                      reason="Ban lock")
            changed += 1
        except discord.HTTPException:
            pass
    for ch in guild.channels:
        if isinstance(ch, discord.CategoryChannel) or (ch.category and ch.category.name == "🎫 ┃ OPEN TICKETS"):
            continue
        if ch.category is None or not ch.permissions_synced:
            try:
                await ch.set_permissions(role, view_channel=False, send_messages=False, connect=False, reason="Ban lock")
            except discord.HTTPException:
                pass
    if bail:
        try:
            await bail.set_permissions(role, view_channel=True, read_message_history=True, send_messages=False,
                                       add_reactions=False, reason="Banned people can still pay bail or appeal")
        except discord.HTTPException:
            pass
    return changed


async def set_banned(guild: discord.Guild, user_id: int, on: bool):
    """Gives or takes ⛔ Banned. Banning also takes ✅ Verified away, because Discord lets any role that
    allows a channel win over a role that hides it. Unbanning gives Verified back if they linked Roblox."""
    member = guild.get_member(user_id)
    role = await banned_role(guild)
    if not member or not role:
        return
    verified = guild.get_role(cfg(guild.id)["verified_role"] or 0)
    try:
        if on:
            await member.add_roles(role, reason="Banned")
            if verified and verified in member.roles:
                await member.remove_roles(verified, reason="Banned")
        else:
            await member.remove_roles(role, reason="Unbanned")
            if verified and q1("SELECT 1 FROM roblox_links WHERE guild_id=? AND user_id=?", guild.id, user_id):
                await member.add_roles(verified, reason="Unbanned, was verified before")
    except discord.HTTPException:
        pass


async def apply_suspension(guild: discord.Guild, member: discord.Member, offense: str, tier: Optional[str],
                           reason: str, mod: discord.abc.User):
    """Suspends someone for an offense. Picks the tier from how many times they've done it before,
    and turns it into a ban on their 5th offense. Returns the announcement embed."""
    total = offense_count(guild.id, member.id) + 1
    auto_ban = total >= OFFENSE_LIMIT
    if auto_ban:
        tier = "Ban"
    elif not tier:
        if offense == "warnings":
            tier = WARN_OFFENSE[1]
        else:
            tiers = OFFENSES[offense][1]
            tier = tiers[min(offense_count(guild.id, member.id, offense), len(tiers) - 1)][0]
    price = tier_price(guild.id, offense, tier)  # offenses without a Ban tier fall back to AUTO_BAN_PRICE
    secs = DURATIONS.get(tier, 0)
    ends = now() + secs if secs else None
    run("UPDATE suspensions SET active=0 WHERE guild_id=? AND user_id=? AND active=1", guild.id, member.id)
    sid = run("INSERT INTO suspensions (guild_id, user_id, reason, mod_id, created_at, ends_at, length, offense, price) "
              "VALUES (?,?,?,?,?,?,?,?,?)", guild.id, member.id, reason, mod.id, now(), ends, tier, offense, price)
    run("UPDATE offers SET status='void' WHERE guild_id=? AND user_id=? AND status='pending'", guild.id, member.id)
    await set_suspended_role(guild, member.id, True)
    if tier == "Ban":
        await set_banned(guild, member.id, True)
    until = f"<t:{ends}:F> (<t:{ends}:R>)" if ends else "**Never (ban)**"
    title = f"⛔ BANNED — Offense {total}/{OFFENSE_LIMIT}" if tier == "Ban" else f"🚫 Suspension #{sid} — Offense {total}/{OFFENSE_LIMIT}"
    e = embed(title, f"**Player:** {member.mention}\n**Offense:** {offense_label(offense)}\n**Punishment:** {tier}\n"
                     f"**Ends:** {until}\n**Bail:** ${price:.2f}\n**Details:** {reason}\n**By:** {mod.mention}"
                     + (f"\n\n🚨 **{OFFENSE_LIMIT} offenses = automatic ban.**" if auto_ban else
                        (f"\n\n⚠️ {OFFENSE_LIMIT - total} more offense{'s' if OFFENSE_LIMIT - total != 1 else ''} "
                         f"until an automatic ban." if total >= OFFENSE_LIMIT - 2 else "")), COLOR_BAD)
    await post(guild, "suspensions", e)
    await modlog(guild, e)
    try:
        bail = chan(guild, "bail")
        await member.send(embed=embed(
            f"{'⛔ You were banned' if tier == 'Ban' else '🚫 You were suspended'} in {guild.name}",
            f"**Offense:** {offense_label(offense)} (offense {total}/{OFFENSE_LIMIT})\n**Punishment:** {tier}\n"
            f"**Ends:** {until}\n**Details:** {reason}\n\nYou can't play in team wars or join teams while suspended."
            + (f"\n\n💵 **Bail:** ${price:.2f} on Cash App to **{cashtag(guild.id)}**. Go to {bail.mention} and click "
               f"**Pay Bail**, or appeal there." if bail else ""), COLOR_BAD))
    except discord.HTTPException:
        pass
    return e
GIVEAWAY_LENGTHS = {"1 Hour": 3600, "6 Hours": 6 * 3600, "12 Hours": 12 * 3600, "1 Day": 86400,
                    "3 Days": 3 * 86400, "1 Week": 7 * 86400}
NUMBER_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]


def staff_check():
    async def predicate(interaction: discord.Interaction) -> bool:
        if not is_staff(interaction.user):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return False
        return True
    return app_commands.check(predicate)


# ------------------------------ Suspensions -------------------------------

def is_suspended(guild_id, user_id):
    return q1("SELECT * FROM suspensions WHERE guild_id=? AND user_id=? AND active=1 "
              "AND (ends_at IS NULL OR ends_at > ?)", guild_id, user_id, now())


async def set_suspended_role(guild: discord.Guild, user_id: int, on: bool):
    await give_role(guild, user_id, cfg(guild.id)["suspended_role"], on)


@bot.tree.command(name="suspend", description="Suspend a player for an offense (staff only)")
@app_commands.describe(player="Who to suspend", offense="What they did",
                       details="What happened (optional)",
                       punishment="Only if you need to override the automatic punishment")
@app_commands.choices(offense=[app_commands.Choice(name=v[0], value=k) for k, v in OFFENSES.items()],
                      punishment=[app_commands.Choice(name=k, value=k) for k in DURATIONS])
@staff_check()
async def suspend_cmd(interaction: discord.Interaction, player: discord.Member, offense: app_commands.Choice[str],
                      details: Optional[app_commands.Range[str, 0, 300]] = None,
                      punishment: Optional[app_commands.Choice[str]] = None):
    g = interaction.guild
    if player.bot or is_staff(player) and not is_admin(interaction.user):
        return await interaction.response.send_message("You can't suspend that person.", ephemeral=True)
    await command_defer(interaction, thinking=True)
    e = await apply_suspension(g, player, offense.value, punishment.value if punishment else None,
                               details or offense.name, interaction.user)
    await command_followup(interaction, embed=e)


@bot.tree.command(name="offenses", description="See someone's offense history")
async def offenses_cmd(interaction: discord.Interaction, player: Optional[discord.Member] = None):
    player = player or interaction.user
    if player.id != interaction.user.id and not is_staff(interaction.user):
        return await interaction.response.send_message("You can only see your own offenses.", ephemeral=True)
    rows = q("SELECT * FROM suspensions WHERE guild_id=? AND user_id=? ORDER BY created_at", interaction.guild_id, player.id)
    lines = [f"**{i}.** <t:{r['created_at']}:d> {offense_label(r['offense'])} → **{susp_length(r)}**"
             + (" 🔴 active" if r["active"] and (r["ends_at"] is None or r["ends_at"] > now()) else "")
             + (" 🧹 *cleared*" if r["cleared"] else "")
             for i, r in enumerate(rows, 1)]
    await interaction.response.send_message(embed=embed(
        f"📕 {player.display_name}: {offense_count(interaction.guild_id, player.id)}/{OFFENSE_LIMIT} offenses",
        ("\n".join(lines) or "No offenses. Clean record! 😇") + f"\n\n*{OFFENSE_LIMIT} offenses = automatic ban.*",
        COLOR_BAD if rows else COLOR_GOOD), ephemeral=True)


async def lift_suspension(guild: discord.Guild, user_id: int, by: str, reason: str):
    run("UPDATE suspensions SET active=0 WHERE guild_id=? AND user_id=? AND active=1", guild.id, user_id)
    await set_suspended_role(guild, user_id, False)
    await set_banned(guild, user_id, False)
    e = embed("✅ Suspension Lifted", f"**Player:** <@{user_id}>\n**By:** {by}\n**Reason:** {reason}", COLOR_GOOD)
    await post(guild, "suspensions", e)
    await modlog(guild, e)
    member = guild.get_member(user_id)
    if member:
        try:
            await member.send(embed=embed(f"✅ Your suspension in {guild.name} is over", reason, COLOR_GOOD))
        except discord.HTTPException:
            pass
    return e


@bot.tree.command(name="unsuspend", description="Lift a player's suspension (staff only)")
@staff_check()
async def unsuspend_cmd(interaction: discord.Interaction, player: discord.Member,
                        reason: Optional[app_commands.Range[str, 0, 300]] = None):
    if not is_suspended(interaction.guild_id, player.id):
        return await interaction.response.send_message("They aren't suspended.", ephemeral=True)
    e = await lift_suspension(interaction.guild, player.id, interaction.user.mention, reason or "Lifted by staff")
    await command_reply(interaction, embed=e)


@bot.tree.command(name="suspensions", description="See everyone who is suspended right now")
async def suspensions_cmd(interaction: discord.Interaction):
    rows = q("SELECT * FROM suspensions WHERE guild_id=? AND active=1 AND (ends_at IS NULL OR ends_at > ?) "
             "ORDER BY created_at DESC LIMIT 25", interaction.guild_id, now())
    lines = [f"`#{r['id']}` <@{r['user_id']}> — " + (f"ends <t:{r['ends_at']}:R>" if r["ends_at"] else "permanent")
             + f"\n  └ {r['reason'][:80]}" for r in rows]
    await command_reply(interaction, embed=embed("🚫 Active Suspensions", "\n".join(lines) or "Nobody is suspended."))


# -------------------------------- Strikes ---------------------------------

def active_strikes(crew_id):
    return q("SELECT * FROM strikes WHERE crew_id=? AND active=1 ORDER BY created_at", crew_id)


@bot.tree.command(name="strike", description="Give a team a strike (staff only)")
@app_commands.autocomplete(team=crew_autocomplete)
@staff_check()
async def strike_cmd(interaction: discord.Interaction, team: str, reason: app_commands.Range[str, 3, 300]):
    g = interaction.guild
    c = crew_by_name(g.id, team)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    sid = run("INSERT INTO strikes (guild_id, crew_id, reason, mod_id, created_at) VALUES (?,?,?,?,?)",
              g.id, c["id"], reason, interaction.user.id, now())
    count = len(active_strikes(c["id"]))
    extra = "\n\n🚨 **This team has 3 or more strikes. Staff will review it.**" if count >= 3 else ""
    e = embed(f"⚠️ Strike {count}/3 — {crew_label(c)}", f"**Reason:** {reason}\n**Strike ID:** `{sid}`\n"
                                                         f"**By:** {interaction.user.mention}{extra}", COLOR_BAD)
    await command_reply(interaction, embed=e)
    await post(g, "team_strikes", e, content=f"<@&{c['role_id']}>" if c["role_id"] else None)
    await modlog(g, e)
    await refresh_power_rankings(g)
    await refresh_strike_board(g, repost=True)


@bot.tree.command(name="unstrike", description="Remove a strike by its ID (staff only)")
@staff_check()
async def unstrike_cmd(interaction: discord.Interaction, strike_id: int):
    r = q1("SELECT * FROM strikes WHERE id=? AND guild_id=? AND active=1", strike_id, interaction.guild_id)
    if not r:
        return await interaction.response.send_message("No active strike with that ID.", ephemeral=True)
    run("UPDATE strikes SET active=0 WHERE id=?", strike_id)
    c = crew_by_id(r["crew_id"])
    e = embed("✅ Strike Removed", f"Strike `{strike_id}` removed from **{crew_label(c) if c else 'a deleted team'}**.\n"
                                  f"By {interaction.user.mention}", COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await post(interaction.guild, "team_strikes", e)
    await modlog(interaction.guild, e)
    await refresh_power_rankings(interaction.guild)
    await refresh_strike_board(interaction.guild, repost=True)


@bot.tree.command(name="strikes", description="See a team's strikes")
@app_commands.autocomplete(team=crew_autocomplete)
async def strikes_cmd(interaction: discord.Interaction, team: str):
    c = crew_by_name(interaction.guild_id, team)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    rows = active_strikes(c["id"])
    lines = [f"`{r['id']}` <t:{r['created_at']}:d> — {r['reason'][:100]}" for r in rows]
    await command_reply(interaction, embed=embed(f"⚠️ {crew_label(c)} — {len(rows)}/3 strikes",
                                                        "\n".join(lines) or "No strikes. Clean record!"))


# ----------------------------- Wall of shame ------------------------------

@bot.tree.command(name="shame", description="Put someone on the wall of shame (staff only)")
@staff_check()
async def shame_cmd(interaction: discord.Interaction, player: discord.Member, reason: app_commands.Range[str, 3, 300]):
    e = embed("🤡 Wall of Shame", f"{player.mention}\n\n{reason}", discord.Color.from_rgb(255, 93, 162))
    e.set_thumbnail(url=player.display_avatar.url)
    msg = await post(interaction.guild, "shame", e)
    await interaction.response.send_message("Posted to the wall of shame." if msg else "I can't find the wall-of-shame channel. Run `/setup quick`.",
                                            ephemeral=True)


# ----------------------------- Announcements ------------------------------

class AnnounceModal(discord.ui.Modal, title="New Announcement"):
    headline = discord.ui.TextInput(label="Title", max_length=200)
    body = discord.ui.TextInput(label="Message", style=discord.TextStyle.paragraph, max_length=3800)

    def __init__(self, key: str, ping: str):
        super().__init__()
        self.key, self.ping = key, ping

    async def on_submit(self, interaction: discord.Interaction):
        e = embed(f"📢 {self.headline.value}", self.body.value)
        e.set_footer(text=f"Posted by {interaction.user.display_name}")
        e.timestamp = discord.utils.utcnow()
        content = {"everyone": "@everyone", "here": "@here"}.get(self.ping)
        msg = await post(interaction.guild, self.key, e, content=content,
                         allowed_mentions=discord.AllowedMentions(everyone=True))
        await interaction.response.send_message("Announcement posted!" if msg else "I can't find that channel. Run `/setup quick`.",
                                                ephemeral=True)


@bot.tree.command(name="announce", description="Post an announcement (staff only)")
@app_commands.choices(
    channel=[app_commands.Choice(name="📢 announcements", value="announcements"),
             app_commands.Choice(name="🔄 updates", value="updates"),
             app_commands.Choice(name="🎉 events", value="events"),
             app_commands.Choice(name="📈 power-rankings", value="power_rankings")],
    ping=[app_commands.Choice(name="No ping", value="none"), app_commands.Choice(name="@here", value="here"),
          app_commands.Choice(name="@everyone", value="everyone")])
@staff_check()
async def announce_cmd(interaction: discord.Interaction, channel: app_commands.Choice[str],
                       ping: Optional[app_commands.Choice[str]] = None):
    await interaction.response.send_modal(AnnounceModal(channel.value, ping.value if ping else "none"))


# --------------------------------- Polls ----------------------------------

@bot.tree.command(name="poll", description="Start a poll in the polls channel (staff only)")
@app_commands.describe(question="What are you asking?", options="2 to 5 choices separated by | like: Yes | No | Maybe")
@staff_check()
async def poll_cmd(interaction: discord.Interaction, question: app_commands.Range[str, 3, 250], options: str):
    opts = [o.strip() for o in options.split("|") if o.strip()][:5]
    if len(opts) < 2:
        return await interaction.response.send_message("Give at least 2 options, separated by `|`.", ephemeral=True)
    e = embed(f"📊 {question}", "\n\n".join(f"{NUMBER_EMOJI[i]}  {o}" for i, o in enumerate(opts)))
    e.set_footer(text=f"Poll by {interaction.user.display_name} • React to vote")
    msg = await post(interaction.guild, "polls", e)
    if not msg:
        return await interaction.response.send_message("I can't find the polls channel. Run `/setup quick`.", ephemeral=True)
    for i in range(len(opts)):
        await msg.add_reaction(NUMBER_EMOJI[i])
    await interaction.response.send_message(f"Poll posted in {msg.channel.mention}!", ephemeral=True)


# ------------------------------- Giveaways --------------------------------

def giveaway_embed(gw, entries: int, ended=False, winners_text=""):
    if ended:
        return embed(f"🎁 GIVEAWAY ENDED: {gw['prize']}",
                     f"**Winner{'s' if gw['winners'] > 1 else ''}:** {winners_text or 'Nobody entered 😢'}\n"
                     f"**Entries:** {entries}\nHosted by <@{gw['host_id']}>", discord.Color.dark_gray())
    return embed(f"🎁 GIVEAWAY: {gw['prize']}",
                 f"Click **🎉 Enter** to join!\n\n**Ends:** <t:{gw['ends_at']}:R>\n**Winners:** {gw['winners']}\n"
                 f"**Entries:** {entries}\nHosted by <@{gw['host_id']}>", discord.Color.from_rgb(255, 212, 59))


@bot.tree.command(name="giveaway", description="Start a giveaway (staff only)")
@app_commands.choices(length=[app_commands.Choice(name=k, value=k) for k in GIVEAWAY_LENGTHS])
@staff_check()
async def giveaway_cmd(interaction: discord.Interaction, prize: app_commands.Range[str, 2, 200],
                       length: app_commands.Choice[str], winners: app_commands.Range[int, 1, 10] = 1):
    g = interaction.guild
    ch = chan(g, "giveaways")
    if not ch:
        return await interaction.response.send_message("I can't find the giveaways channel. Run `/setup quick`.", ephemeral=True)
    ends = now() + GIVEAWAY_LENGTHS[length.value]
    gid = run("INSERT INTO giveaways (guild_id, channel_id, prize, winners, ends_at, host_id) VALUES (?,?,?,?,?,?)",
              g.id, ch.id, prize, winners, ends, interaction.user.id)
    gw = q1("SELECT * FROM giveaways WHERE id=?", gid)
    msg = await ch.send(embed=giveaway_embed(gw, 0),
                        view=buttons(("🎉 Enter", f"cw:gw:enter:{gid}", discord.ButtonStyle.success)))
    run("UPDATE giveaways SET message_id=? WHERE id=?", msg.id, gid)
    await interaction.response.send_message(f"Giveaway started in {ch.mention}!", ephemeral=True)


async def on_giveaway(interaction: discord.Interaction, parts):
    gw = q1("SELECT * FROM giveaways WHERE id=?", int(parts[3]))
    if not gw or gw["ended"]:
        return await deny(interaction, "This giveaway is over.")
    if is_suspended(gw["guild_id"], interaction.user.id):
        return await deny(interaction, "Suspended players can't enter giveaways.")
    if q1("SELECT 1 FROM giveaway_entries WHERE giveaway_id=? AND user_id=?", gw["id"], interaction.user.id):
        run("DELETE FROM giveaway_entries WHERE giveaway_id=? AND user_id=?", gw["id"], interaction.user.id)
        note = "You left the giveaway."
    else:
        run("INSERT INTO giveaway_entries VALUES (?,?)", gw["id"], interaction.user.id)
        note = "You're entered! 🎉 Good luck. (Click again to leave.)"
    count = q1("SELECT COUNT(*) AS n FROM giveaway_entries WHERE giveaway_id=?", gw["id"])["n"]
    await interaction.response.edit_message(embed=giveaway_embed(gw, count))
    await interaction.followup.send(note, ephemeral=True)


async def end_giveaway(gw):
    run("UPDATE giveaways SET ended=1 WHERE id=?", gw["id"])
    guild = bot.get_guild(gw["guild_id"])
    ch = guild.get_channel(gw["channel_id"]) if guild else None
    if not ch:
        return
    entries = [r["user_id"] for r in q("SELECT user_id FROM giveaway_entries WHERE giveaway_id=?", gw["id"])]
    picks = random.sample(entries, min(gw["winners"], len(entries)))
    text = " ".join(f"<@{u}>" for u in picks)
    try:
        msg = await ch.fetch_message(gw["message_id"])
        await msg.edit(embed=giveaway_embed(gw, len(entries), True, text), view=None)
    except discord.HTTPException:
        pass
    await ch.send(f"🎉 Congrats {text}! You won **{gw['prize']}**! Open a ticket to claim it." if picks
                  else f"Nobody entered the **{gw['prize']}** giveaway.")


# ---------------------------- Power rankings ------------------------------

@bot.tree.command(name="powerrankings", description="Re-post the live power rankings, with an optional note (staff only)")
@staff_check()
async def powerrankings_cmd(interaction: discord.Interaction, note: Optional[app_commands.Range[str, 0, 500]] = None):
    """Re-posts the live power rankings message (with an optional staff note on top)."""
    g = interaction.guild
    if note is not None:
        sset_text(g.id, "pr_note", note)
    ok = await refresh_power_rankings(g, repost=True)
    await interaction.response.send_message("Power rankings updated! They now refresh by themselves." if ok
                                            else "I can't find the power-rankings channel. Run `/setup quick`.", ephemeral=True)


def sset_text(guild_id, key, text):
    run("CREATE TABLE IF NOT EXISTS text_settings (guild_id INTEGER, key TEXT, value TEXT, PRIMARY KEY (guild_id, key))")
    run("INSERT OR REPLACE INTO text_settings VALUES (?,?,?)", guild_id, key, text)


def sget_text(guild_id, key):
    run("CREATE TABLE IF NOT EXISTS text_settings (guild_id INTEGER, key TEXT, value TEXT, PRIMARY KEY (guild_id, key))")
    row = q1("SELECT value FROM text_settings WHERE guild_id=? AND key=?", guild_id, key)
    return row["value"] if row else None


async def refresh_strike_board(guild: discord.Guild, repost=False):
    """One live message in team-strikes listing every team and its strikes (worst first).
    repost=True moves it back to the bottom of the channel (used right after a new strike post)."""
    ch = chan(guild, "team_strikes")
    if not ch:
        return False
    rows = []
    for c in q("SELECT * FROM crews WHERE guild_id=?", guild.id):
        rows.append((len(active_strikes(c["id"])), c))
    rows.sort(key=lambda r: (-r[0], r[1]["name"].lower()))
    lines = []
    for n, c in rows:
        bar = "🟥" * min(n, 3) + "⬛" * max(0, 3 - n)
        flag = " 🚨 **review**" if n >= 3 else (" ✅" if n == 0 else "")
        lines.append(f"{bar} **{crew_label(c)}** — {n}/3{flag}")
    text = "\n".join(lines) or "No teams yet."
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    e = embed("⚠️ Team Strikes", text, COLOR_BAD)
    e.set_footer(text="3 strikes = staff review • /strikes team to see reasons • Updates automatically")
    e.timestamp = discord.utils.utcnow()
    mid = sget(guild.id, "strike_msg")
    if mid:
        try:
            msg = await ch.fetch_message(mid)
            if repost:
                await msg.delete()
            else:
                await msg.edit(embed=e)
                return True
        except discord.HTTPException:
            pass
    try:
        msg = await ch.send(embed=e)
        sset(guild.id, "strike_msg", msg.id)
        return True
    except discord.HTTPException:
        return False


async def refresh_power_rankings(guild: discord.Guild, repost=False):
    """Keeps ONE live message in the power-rankings channel: every team, grouped by division,
    ranked by record. Edits it in place whenever results, rosters, divisions or strikes change."""
    ch = chan(guild, "power_rankings")
    if not ch:
        return False
    season = cfg(guild.id)["season"]
    e = division_embed(guild.id, f"📈 Season {season} Power Rankings", sget_text(guild.id, "pr_note") or None, strikes=True)
    e.set_footer(text="Ranked by record in each division • ⚠️ = strikes • Updates automatically")
    mid = sget(guild.id, "pr_msg")
    if mid:
        try:
            msg = await ch.fetch_message(mid)
            if repost:
                await msg.delete()
            else:
                await msg.edit(embed=e)
                return True
        except discord.HTTPException:
            pass
    try:
        msg = await ch.send(embed=e)
        sset(guild.id, "pr_msg", msg.id)
        return True
    except discord.HTTPException:
        return False


# --------------------------- Auto team list -------------------------------

async def refresh_team_list(guild: discord.Guild):
    await refresh_power_rankings(guild)
    await refresh_strike_board(guild)
    ch = chan(guild, "team_list")
    if not ch:
        return
    season = cfg(guild.id)["season"]
    lines = []
    for c in q("SELECT * FROM crews WHERE guild_id=? ORDER BY name COLLATE NOCASE", guild.id):
        players = roster(c["id"])
        owner = next((p["user_id"] for p in players if p["rank"] == "captain"), None)
        w, l, _, _ = crew_record(c["id"], season)
        role = f"<@&{c['role_id']}>" if c["role_id"] else f"**{crew_label(c)}**"
        lines.append(f"{role} — 👑 {f'<@{owner}>' if owner else 'none'} • {len(players)}/{cfg(guild.id)['roster_limit']} • {w}-{l}")
    text = "\n".join(lines) or "No teams yet."
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    e = embed(f"📋 PTW Teams ({len(lines)})", text)
    e.set_footer(text="Updates automatically")
    e.timestamp = discord.utils.utcnow()
    mid = sget(guild.id, "team_list_msg")
    try:
        if mid:
            msg = await ch.fetch_message(mid)
            await msg.edit(embed=e)
            return
    except discord.HTTPException:
        pass
    try:
        msg = await ch.send(embed=e)
        sset(guild.id, "team_list_msg", msg.id)
    except discord.HTTPException:
        pass


# --------------------------- Looking for game -----------------------------

@bot.tree.command(name="lfg", description="Tell everyone your team is looking for a game")
@app_commands.choices(format=[app_commands.Choice(name=f, value=f) for f in FORMATS])
@app_commands.describe(when="When you want to play, e.g. 'Now' or '9pm EST'")
async def lfg_cmd(interaction: discord.Interaction, format: app_commands.Choice[str], when: app_commands.Range[str, 1, 80],
                  note: Optional[app_commands.Range[str, 0, 200]] = None):
    c = leader_crew(interaction.user)
    if not c:
        return await interaction.response.send_message("Only team leaders can post LFG.", ephemeral=True)
    e = embed("🔎 Looking For Game", f"**{crew_label(c)}** wants a **{format.value}**\n🕒 {when}\n"
                                    + (f"📝 {note}\n" if note else "")
                                    + f"\nLeaders: challenge them with `/war challenge opponent:{c['name']}`")
    msg = await post(interaction.guild, "lfg", e)
    await interaction.response.send_message(f"Posted in {msg.channel.mention}!" if msg else "I can't find the looking-for-game channel.",
                                            ephemeral=True)


# ------------------------------ Verification ------------------------------

async def roblox_lookup(username: str):
    """Returns {'id', 'name', 'displayName'} for a Roblox username, or None if it doesn't exist."""
    url = "https://users.roblox.com/v1/usernames/users"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.post(url, json={"usernames": [username], "excludeBannedUsers": True}) as r:
                if r.status != 200:
                    return "error"
                data = (await r.json()).get("data", [])
                return data[0] if data else None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return "error"


def verified_nick(member: discord.Member, roblox_name: str) -> str:
    """'DiscordName (@RobloxName)', trimmed to Discord's 32 character nickname limit."""
    base = member.global_name or member.name  # their Discord display name, not an old server nickname
    tail = f" (@{roblox_name})"
    return (base[:max(1, 32 - len(tail))] + tail)[:32]


class VerifyModal(discord.ui.Modal, title="✅ Verify with Roblox"):
    username = discord.ui.TextInput(label="Your Roblox username", min_length=3, max_length=20,
                                    placeholder="e.g. Builderman")

    async def on_submit(self, interaction: discord.Interaction):
        g, member = interaction.guild, interaction.user
        rid = cfg(g.id)["verified_role"]
        role = g.get_role(rid) if rid else None
        if not role:
            return await deny(interaction, "Verification isn't set up yet. Ask staff to run `/setup verification`.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        acct = await roblox_lookup(self.username.value.strip())
        if acct == "error":
            return await interaction.followup.send("Roblox didn't answer. Try again in a minute.", ephemeral=True)
        if not acct:
            return await interaction.followup.send(f"I couldn't find a Roblox account named **{self.username.value}**. "
                                                   "Check the spelling (it's your username, not your display name).",
                                                   ephemeral=True)
        taken = q1("SELECT user_id FROM roblox_links WHERE guild_id=? AND roblox_id=? AND user_id != ?",
                   g.id, acct["id"], member.id)
        if taken:
            return await interaction.followup.send("That Roblox account is already linked to someone else here. "
                                                   "If it's yours, open a ticket.", ephemeral=True)
        run("INSERT OR REPLACE INTO roblox_links VALUES (?,?,?,?,?,?)",
            g.id, member.id, acct["id"], acct["name"], acct.get("displayName") or acct["name"], now())
        await interaction.followup.send(
            embed=embed("🏀 Last step: pick your position",
                        f"Roblox account found: **{acct['name']}** ✅\n\nNow pick **every position you play** "
                        f"(you can pick more than one). "
                        f"You'll get into the server right after.", COLOR_GOOD),
            view=position_picker("verify"), ephemeral=True)


POSITIONS = {
    "PG": ("Point Guard", discord.Color.from_rgb(77, 163, 255)),
    "SG": ("Shooting Guard", discord.Color.from_rgb(61, 220, 132)),
    "SF": ("Small Forward", discord.Color.from_rgb(255, 212, 59)),
    "PF": ("Power Forward", discord.Color.from_rgb(255, 122, 26)),
    "C":  ("Center", discord.Color.from_rgb(230, 57, 70)),
}


def position_role_name(code):
    return f"{code} • {POSITIONS[code][0]}"


def player_positions(guild_id, user_id):
    """List like ['PG', 'SG'] in court order."""
    r = q1("SELECT pos FROM positions WHERE guild_id=? AND user_id=?", guild_id, user_id)
    picked = set((r["pos"] or "").split(",")) if r else set()
    return [c for c in POSITIONS if c in picked]


def player_position(guild_id, user_id):
    """Short text like 'PG/SG', or None."""
    return "/".join(player_positions(guild_id, user_id)) or None


def positions_long(codes):
    return ", ".join(f"{c} — {POSITIONS[c][0]}" for c in codes)


def position_picker(mode: str) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Select(
        custom_id=f"cw:pos:{mode}", placeholder="Pick every position you play", min_values=1, max_values=len(POSITIONS),
        options=[discord.SelectOption(label=f"{code} — {name}", value=code) for code, (name, _) in POSITIONS.items()]))
    return v


async def set_position(guild: discord.Guild, member: discord.Member, codes):
    """Saves the positions and gives the matching roles, removing any they didn't pick."""
    codes = [c for c in POSITIONS if c in set(codes)]
    run("INSERT OR REPLACE INTO positions VALUES (?,?,?)", guild.id, member.id, ",".join(codes))
    for c, (name, color) in POSITIONS.items():
        role = discord.utils.get(guild.roles, name=position_role_name(c))
        if c in codes and not role:
            try:
                role = await guild.create_role(name=position_role_name(c), color=color, reason="Position role")
            except discord.HTTPException:
                continue
        if not role:
            continue
        try:
            if c in codes and role not in member.roles:
                await member.add_roles(role, reason="Picked position")
            elif c not in codes and role in member.roles:
                await member.remove_roles(role, reason="Changed position")
        except discord.HTTPException:
            pass


async def on_position(interaction: discord.Interaction, parts):
    mode = parts[2]
    codes = [c for c in POSITIONS if c in set(interaction.data.get("values") or [])]
    if not codes:
        return await deny(interaction, "Pick at least one position from the list.")
    code = "/".join(codes)
    g, member = interaction.guild, interaction.user
    await set_position(g, member, codes)
    if mode != "verify":
        return await interaction.response.edit_message(
            content=f"✅ Your position{'s are' if len(codes) > 1 else ' is'} now **{positions_long(codes)}**.",
            embed=None, view=None)
    link = q1("SELECT * FROM roblox_links WHERE guild_id=? AND user_id=?", g.id, member.id)
    role = g.get_role(cfg(g.id)["verified_role"] or 0)
    if not link or not role:
        return await deny(interaction, "Something went wrong. Click Verify again.")
    if is_suspended(g.id, member.id) and susp_length(is_suspended(g.id, member.id)) == "Ban":
        return await deny(interaction, "You're banned, so you can't verify. You can pay bail or appeal in the bail channel.")
    try:
        await member.add_roles(role, reason=f"Verified as Roblox {link['username']} ({code})")
        unv = await unverified_role(g)
        if unv and unv in member.roles:
            await member.remove_roles(unv, reason="Verified")
    except discord.HTTPException:
        return await deny(interaction, "I couldn't give you the role. Ask staff to move my role higher.")
    try:
        await member.edit(nick=verified_nick(member, link["username"]), reason="Roblox verification")
    except discord.HTTPException:
        pass  # can't rename the server owner or people above the bot
    await modlog(g, embed("✅ Verified", f"{member.mention} verified as **{link['username']}** • **{code}**\n"
                                        f"https://www.roblox.com/users/{link['roblox_id']}/profile", COLOR_GOOD))
    await interaction.response.edit_message(
        content=None, view=None,
        embed=embed("✅ You're in!", f"Verified as **{link['username']}** playing **{positions_long(codes)}**.\n"
                                    f"Welcome to PTW 🏀", COLOR_GOOD))


@bot.tree.command(name="position", description="Change the positions you play")
async def position_cmd(interaction: discord.Interaction):
    cur = player_positions(interaction.guild_id, interaction.user.id)
    await interaction.response.send_message(
        f"Your positions: **{positions_long(cur) if cur else 'not set'}**. Pick every position you play:",
        view=position_picker("change"), ephemeral=True)


async def on_verify(interaction: discord.Interaction, parts):
    await interaction.response.send_modal(VerifyModal())


@bot.tree.command(name="whois", description="See which Roblox account someone verified with")
async def whois_cmd(interaction: discord.Interaction, member: discord.Member):
    r = q1("SELECT * FROM roblox_links WHERE guild_id=? AND user_id=?", interaction.guild_id, member.id)
    if not r:
        return await interaction.response.send_message(f"{member.mention} hasn't verified yet.", ephemeral=True)
    e = embed(f"🔎 {member.display_name}", f"**Roblox:** [{r['username']}](https://www.roblox.com/users/{r['roblox_id']}/profile)\n"
                                           f"**Display name:** {r['display_name']}\n**Verified:** <t:{r['linked_at']}:R>")
    e.set_thumbnail(url=member.display_avatar.url)
    await command_reply(interaction, embed=e)


async def apply_verification_lock(guild: discord.Guild, verified: discord.Role, verify_ch: discord.TextChannel):
    """Unverified members only see the welcome area (read-only) and can't type anywhere.
    Verified members see everything they could before."""
    everyone = guild.default_role
    staff = guild.get_role(cfg(guild.id)["staff_role"] or 0)
    changed = 0
    welcome_cat = verify_ch.category
    for cat in guild.categories:
        if cat.name in ("🛡️ ┃ STAFF", "🎫 ┃ OPEN TICKETS"):
            continue  # already private
        ow = cat.overwrites_for(everyone)
        if ow.view_channel is False:
            continue  # private category, leave it alone
        try:
            if cat == welcome_cat:
                await cat.set_permissions(everyone, view_channel=True, send_messages=False, add_reactions=False,
                                          create_public_threads=False)
                await cat.set_permissions(verified, view_channel=True)
            else:
                await cat.set_permissions(everyone, view_channel=False, connect=False)
                await cat.set_permissions(verified, view_channel=True, connect=True)
                for keep in (staff, guild.me):  # staff and the bot never get locked out
                    if keep:
                        await cat.set_permissions(keep, view_channel=True, send_messages=True, connect=True)
            changed += 1
        except discord.HTTPException:
            pass
    # channels with their own permissions don't follow the category, so fix those too
    for ch in guild.channels:
        if isinstance(ch, discord.CategoryChannel) or ch.category is None:
            continue
        if ch.category.name in ("🛡️ ┃ STAFF", "🎫 ┃ OPEN TICKETS") or ch.permissions_synced:
            continue
        try:
            if ch.category == welcome_cat:
                await ch.set_permissions(everyone, view_channel=True, send_messages=False, add_reactions=False)
            elif ch.overwrites_for(everyone).view_channel is not False:
                cur = ch.overwrites_for(everyone)
                cur.view_channel = False
                await ch.set_permissions(everyone, overwrite=cur)
                await ch.set_permissions(verified, view_channel=True)
                if staff:
                    sow = ch.overwrites_for(staff)
                    sow.view_channel = True
                    await ch.set_permissions(staff, overwrite=sow)
        except discord.HTTPException:
            pass
    return changed


@setup.command(name="verification", description="Post the Roblox verify panel and lock the server until people verify")
@app_commands.describe(channel="Where the Verify button goes (default: this channel)",
                       lock="Hide every channel from people who haven't verified (recommended)",
                       keep_current_members="Give everyone already in the server the Verified role so they don't get locked out")
async def setup_verification(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None,
                             lock: bool = True, keep_current_members: bool = True):
    g = interaction.guild
    ch = channel or interaction.channel
    await interaction.response.defer(ephemeral=True, thinking=True)
    rid = cfg(g.id)["verified_role"]
    role = g.get_role(rid) if rid else None
    if not role:
        role = discord.utils.get(g.roles, name="✅ Verified") or await g.create_role(
            name="✅ Verified", color=discord.Color.from_rgb(61, 220, 132), reason="Verification")
        run("UPDATE config SET verified_role=? WHERE guild_id=?", role.id, g.id)
    sset(g.id, "verification", ch.id)
    report = await post_panels(g, only={"verification"}, force=True)
    if report and report[0].startswith("❌"):
        return await interaction.followup.send(report[0], ephemeral=True)
    note = ""
    if keep_current_members:
        given = 0
        for m in g.members:
            if not m.bot and role not in m.roles:
                try:
                    await m.add_roles(role, reason="Already in the server when verification was turned on")
                    given += 1
                except discord.HTTPException:
                    pass
        note += f"\n\n👥 Gave the Verified role to **{given}** people already in the server."
    if lock:
        n = await apply_verification_lock(g, role, ch)
        note += (f"\n\n🔒 Locked **{n}** categories. People who aren't verified now only see "
                f"{ch.category.name if ch.category else 'the verify channel'} and can't type anywhere.")
    await interaction.followup.send(f"✅ Verify panel posted in {ch.mention} using {role.mention}.{note}", ephemeral=True)


@setup.command(name="unlock", description="Undo the verification lock so everyone can see channels again")
async def setup_unlock(interaction: discord.Interaction):
    g = interaction.guild
    await interaction.response.defer(ephemeral=True, thinking=True)
    for cat in g.categories:
        if cat.name in ("🛡️ ┃ STAFF", "🎫 ┃ OPEN TICKETS"):
            continue
        try:
            ow = cat.overwrites_for(g.default_role)
            ow.view_channel = None
            ow.connect = None
            await cat.set_permissions(g.default_role, overwrite=ow if not ow.is_empty() else None)
        except discord.HTTPException:
            pass
    await interaction.followup.send("🔓 Unlocked. Everyone can see the normal channels again.", ephemeral=True)


async def unverified_role(guild: discord.Guild, create=False):
    rid = cfg(guild.id)["unverified_role"]
    role = guild.get_role(rid) if rid else discord.utils.get(guild.roles, name="❓ Unverified")
    if not role and create:
        role = await guild.create_role(name="❓ Unverified", color=discord.Color.from_rgb(120, 120, 120),
                                       reason="Unverified members")
    if role:
        run("UPDATE config SET unverified_role=? WHERE guild_id=?", role.id, guild.id)
    return role


def is_verified(member: discord.Member) -> bool:
    rid = cfg(member.guild.id)["verified_role"]
    return bool(rid and any(r.id == rid for r in member.roles))


@bot.event
async def on_member_update(before, after):
    if before.roles != after.roles and is_verified(before) != is_verified(after):
        await sync_ranks(after.guild, after.id)


@bot.event
async def on_member_remove(member):
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", member.guild.id, member.id)


@bot.event
async def on_member_join(member: discord.Member):
    s_ = is_suspended(member.guild.id, member.id)
    if s_:  # left and came back while suspended/banned: put the roles back
        await set_suspended_role(member.guild, member.id, True)
        if susp_length(s_) == "Ban":
            await set_banned(member.guild, member.id, True)
            return
    if not member.bot and not is_verified(member):
        role = await unverified_role(member.guild)
        if role:
            try:
                await member.add_roles(role, reason="Joined and hasn't verified yet")
            except discord.HTTPException:
                pass
    ch = chan(member.guild, "welcome")
    if not ch:
        return
    verify = chan(member.guild, "verification")
    rules = chan(member.guild, "rules")
    e = embed(f"👋 Welcome to PTW, {member.display_name}!",
              f"Hey {member.mention}, welcome to **Practical Team Wars**!\n\n"
              + (f"📜 Read the rules in {rules.mention}\n" if rules else "")
              + (f"✅ Verify in {verify.mention}\n" if verify else "")
              + f"🆓 Run `/fa join` to get on a team\n\nYou're member **#{member.guild.member_count}** 🏀")
    e.set_thumbnail(url=member.display_avatar.url)
    try:
        await ch.send(embed=e)
    except discord.HTTPException:
        pass


# ---------------------------- Server security ----------------------------

SECURITY_OPERATOR_ID = 1114373569066045564
RAID_WINDOW = 20
RAID_THRESHOLD = 8
RAID_PAUSE_MINUTES = 10
NUKE_WINDOW = 30
NUKE_THRESHOLD = 3
SECURITY_ALERT_COOLDOWN = 60
NUKE_ACTIONS = {
    discord.AuditLogAction.channel_delete: "channel deletions",
    discord.AuditLogAction.role_delete: "role deletions",
    discord.AuditLogAction.kick: "member kicks",
    discord.AuditLogAction.ban: "member bans",
}
NUKE_ROLE_PERMISSIONS = discord.Permissions(
    administrator=True, manage_guild=True, manage_channels=True, manage_roles=True,
    manage_webhooks=True, kick_members=True, ban_members=True,
)
security_logger = logging.getLogger("ptw.security")
# (guild ID, setting, actor ID) -> (events by ID, cooldown deadline)
security_windows = {}


def can_manage_security(interaction: discord.Interaction) -> bool:
    guild = interaction.guild
    return guild is not None and interaction.user.id in (guild.owner_id, SECURITY_OPERATOR_ID)


def security_burst(guild_id, setting, actor_id, event_id, occurred_at, label, window, threshold):
    current = time.time()
    cutoff = current - window
    key = (guild_id, setting, actor_id)
    events, cooldown = security_windows.get(key, ({}, 0))
    if occurred_at < cutoff or current < cooldown:
        return ()
    events = {eid: event for eid, event in events.items() if event[0] >= cutoff}
    events.setdefault(event_id, (occurred_at, label))
    if len(events) < threshold:
        security_windows[key] = (events, 0)
        return ()
    security_windows[key] = ({}, current + SECURITY_ALERT_COOLDOWN)
    return tuple(event[1] for event in events.values())


def set_security_mode(guild_id, setting, mode):
    if (sget(guild_id, setting) or 0) == mode:
        return
    sset(guild_id, setting, mode)
    for key in tuple(security_windows):
        if key[:2] == (guild_id, setting):
            del security_windows[key]


def security_log_channels(guild):
    for key in ("staff_logs", "staff_chat"):
        channel = chan(guild, key)
        if not isinstance(channel, discord.TextChannel) or not guild.me:
            continue
        perms = channel.permissions_for(guild.me)
        if perms.view_channel and perms.send_messages and perms.embed_links:
            if not channel.permissions_for(guild.default_role).view_channel:
                yield channel


async def security_alert(guild, title, detail):
    for channel in security_log_channels(guild):
        try:
            await channel.send(embed=embed(title, detail, COLOR_BAD), allowed_mentions=discord.AllowedMentions.none())
            return
        except discord.HTTPException:
            continue
    security_logger.warning("Guild %s | %s | %s", guild.id, title, detail)


@bot.tree.command(name="antiraid", description="Manage automatic invite pauses during sudden join spikes")
@app_commands.guild_only()
@app_commands.choices(mode=[
    app_commands.Choice(name="Enable", value="enable"),
    app_commands.Choice(name="Disable", value="disable"),
    app_commands.Choice(name="Status", value="status"),
])
async def antiraid_cmd(interaction: discord.Interaction, mode: str = "status"):
    guild = interaction.guild
    if not can_manage_security(interaction):
        await command_reply(interaction, "Only the Discord server owner and the authorized account can manage Anti-Raid.",
                            ephemeral=True)
        return
    if mode == "enable":
        if not guild.me or not guild.me.guild_permissions.manage_guild:
            await command_reply(interaction, "I need **Manage Server** to pause invites.", ephemeral=True)
            return
        set_security_mode(guild.id, "antiraid", 1)
    elif mode == "disable":
        set_security_mode(guild.id, "antiraid", 0)

    enabled = bool(sget(guild.id, "antiraid"))
    text = f"**Anti-Raid is {'enabled' if enabled else 'disabled'}.**"
    if enabled:
        text += f" {RAID_THRESHOLD} joins in {RAID_WINDOW} seconds pause invites for {RAID_PAUSE_MINUTES} minutes."
        if not guild.me or not guild.me.guild_permissions.manage_guild:
            text += "\nI need **Manage Server** to pause invites."
    until = guild.invites_paused_until
    if until and until > discord.utils.utcnow():
        text += f"\nDiscord's current invite pause expires {discord.utils.format_dt(until, 'R')}."
    if enabled and not next(security_log_channels(guild), None):
        text += "\nAlerts will go to the bot logs until a private staff channel is available."
    await command_reply(interaction, text, ephemeral=True)


@bot.listen("on_member_join")
async def security_member_join(member: discord.Member):
    guild = member.guild
    if member.bot or not sget(guild.id, "antiraid"):
        return
    joined_at = member.joined_at or discord.utils.utcnow()
    burst = security_burst(guild.id, "antiraid", 0, member.id, joined_at.timestamp(),
                           "joined", RAID_WINDOW, RAID_THRESHOLD)
    if not burst:
        return

    if not guild.me or not guild.me.guild_permissions.manage_guild:
        response = "I need Manage Server to pause invites."
    else:
        try:
            current_guild = await bot.fetch_guild(guild.id, with_counts=False)
            until = current_guild.invites_paused_until
            if "INVITES_DISABLED" in current_guild.features or (until and until > discord.utils.utcnow()):
                response = "Discord invites are already paused."
            elif not sget(guild.id, "antiraid"):
                response = "Anti-Raid was disabled while I was checking invite status."
            else:
                until = discord.utils.utcnow() + timedelta(minutes=RAID_PAUSE_MINUTES)
                await guild.edit(invites_disabled_until=until, reason="PTW Anti-Raid: join spike")
                response = f"Discord invites paused until {discord.utils.format_dt(until, 'F')}."
        except discord.HTTPException as exc:
            response = f"Could not confirm the invite pause. Discord returned HTTP {exc.status}."
    await security_alert(guild, "🛡️ Anti-Raid detected a join spike",
                         f"**{len(burst)} accounts** joined within **{RAID_WINDOW} seconds**.\n{response}")


@bot.tree.command(name="antinuke", description="Manage alerts and containment for mass server changes")
@app_commands.guild_only()
@app_commands.choices(mode=[
    app_commands.Choice(name="Monitor", value="monitor"),
    app_commands.Choice(name="Contain", value="contain"),
    app_commands.Choice(name="Disable", value="disable"),
    app_commands.Choice(name="Status", value="status"),
])
async def antinuke_cmd(interaction: discord.Interaction, mode: str = "status"):
    guild = interaction.guild
    if not can_manage_security(interaction):
        await command_reply(interaction, "Only the Discord server owner and the authorized account can manage Anti-Nuke.",
                            ephemeral=True)
        return
    permissions = guild.me.guild_permissions if guild.me else discord.Permissions.none()
    mode_value = {"disable": 0, "monitor": 1, "contain": 2}.get(mode)
    if mode_value and not permissions.view_audit_log:
        await command_reply(interaction, "I need **View Audit Log** to use Anti-Nuke.", ephemeral=True)
        return
    if mode_value == 2 and not permissions.manage_roles:
        await command_reply(interaction, "I need **Manage Roles** for containment.", ephemeral=True)
        return
    if mode_value is not None:
        set_security_mode(guild.id, "antinuke", mode_value)

    current = sget(guild.id, "antinuke") or 0
    text = f"**Anti-Nuke mode:** {('Disabled', 'Monitor', 'Contain')[current]}."
    if current:
        text += f" Alerts after {NUKE_THRESHOLD} tracked actions by one account within {NUKE_WINDOW} seconds."
        if not permissions.view_audit_log:
            text += "\nI need **View Audit Log** to see those actions."
        if current == 2:
            text += "\nContainment can remove elevated roles from members below my highest role."
            if not permissions.manage_roles:
                text += " I need **Manage Roles** to do that."
        if not next(security_log_channels(guild), None):
            text += "\nAlerts will go to the bot logs until a private staff channel is available."
    await command_reply(interaction, text, ephemeral=True)


async def contain_audit_actor(guild, actor_id):
    if actor_id == guild.owner_id:
        return "The Discord server owner took these actions. Review the audit log."
    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        return "I need Manage Roles for containment."
    try:
        actor = await guild.fetch_member(actor_id)
    except discord.NotFound:
        return "The account is no longer in the server."
    except discord.HTTPException as exc:
        return f"Could not look up the account. Discord returned HTTP {exc.status}."
    if actor.top_role >= me.top_role:
        return "This account is at or above my highest role. The server owner needs to review it."

    removed = []
    blocked = []
    for role in actor.roles:
        if not role.permissions & NUKE_ROLE_PERMISSIONS:
            continue
        if role.is_default() or role.managed or sget(guild.id, "antinuke") != 2:
            blocked.append(role.id)
            continue
        try:
            await actor.remove_roles(role, reason="PTW Anti-Nuke: repeated destructive audit actions")
            removed.append(role.id)
        except discord.HTTPException:
            blocked.append(role.id)
    report = []
    for roles, label in ((removed, "Removed"), (blocked, "Still assigned")):
        if roles:
            ids = ", ".join(map(str, roles[:25]))
            suffix = f" and {len(roles) - 25} more" if len(roles) > 25 else ""
            report.append(f"{label} ({len(roles)} elevated role IDs): {ids}{suffix}.")
    return "\n".join(report) if report else "No elevated server roles were found. Review channel permissions."


@bot.event
async def on_audit_log_entry_create(entry: discord.AuditLogEntry):
    guild = entry.guild
    action = NUKE_ACTIONS.get(entry.action)
    actor_id = entry.user_id
    if not action or actor_id is None or (bot.user and actor_id == bot.user.id):
        return
    mode = sget(guild.id, "antinuke")
    if not mode:
        return
    burst = security_burst(guild.id, "antinuke", actor_id, entry.id, entry.created_at.timestamp(),
                           action, NUKE_WINDOW, NUKE_THRESHOLD)
    if not burst:
        return
    actions = ", ".join(f"{burst.count(label)} {label}" for label in sorted(set(burst)))
    result = await contain_audit_actor(guild, actor_id) if mode == 2 else "Monitor mode. Review the Discord audit log."
    await security_alert(guild, "🛡️ Anti-Nuke detected mass changes",
                         f"Account ID `{actor_id}` triggered {actions} within **{NUKE_WINDOW} seconds**.\n{result}")


# ---------------------------------- Bail ----------------------------------

DEFAULT_CASHTAG = "$triccsonuf"


def susp_length(s) -> str:
    """The punishment of a suspension, like '1 Week' or 'Ban'."""
    if not s:
        return "1 Day"
    if s["length"]:
        return "Ban" if s["length"] == "Permanent" else s["length"]
    if not s["ends_at"]:
        return "Ban"
    secs = s["ends_at"] - s["created_at"]
    return min(DURATIONS, key=lambda k: abs((DURATIONS[k] or 10 ** 9) - secs))


def bail_price(guild_id, s) -> float:
    """Bail for a suspension row (the price saved when they were suspended)."""
    if s and s["price"] is not None:
        return float(s["price"])
    return tier_price(guild_id, s["offense"] if s else "", susp_length(s))


def cashtag(guild_id) -> str:
    return sget_text(guild_id, "cashtag") or DEFAULT_CASHTAG


def bail_price_list(guild_id) -> str:
    lines = []
    for key, (label, tiers) in OFFENSES.items():
        lines.append(f"**{label}**\n" + " → ".join(f"{t} ${tier_price(guild_id, key, t):g}" for t, _ in tiers))
    return ("\n".join(lines) + f"\n\n🚨 **{OFFENSE_LIMIT} offenses of any kind = automatic ban**"
            f"\nPay bail to **{cashtag(guild_id)}** on Cash App")


@setup.command(name="bail", description="Change a bail price, or the Cash App people pay")
@app_commands.describe(offense="Which offense", punishment="Which punishment of that offense", price="Price in dollars",
                       cash_app="The $cashtag people pay, like $triccsonuf")
@app_commands.choices(offense=[app_commands.Choice(name=v[0], value=k) for k, v in OFFENSES.items()],
                      punishment=[app_commands.Choice(name=k, value=k) for k in DURATIONS])
async def setup_bail(interaction: discord.Interaction, offense: Optional[app_commands.Choice[str]] = None,
                     punishment: Optional[app_commands.Choice[str]] = None,
                     price: Optional[app_commands.Range[float, 0, 1000]] = None,
                     cash_app: Optional[app_commands.Range[str, 2, 30]] = None):
    g = interaction.guild_id
    changed = []
    if offense and punishment and price is not None:
        if punishment.value not in [t for t, _ in OFFENSES[offense.value][1]]:
            return await interaction.response.send_message(f"{offense.name} doesn't have a {punishment.name} punishment.",
                                                           ephemeral=True)
        sset_text(g, f"bail_{offense.value}_{punishment.value}", f"{price:.2f}")
        changed.append(f"**{offense.name} → {punishment.name}** bail is now **${price:.2f}**")
    if cash_app:
        tag = cash_app if cash_app.startswith("$") else "$" + cash_app
        sset_text(g, "cashtag", tag)
        changed.append(f"Payments now go to **{tag}**")
    await interaction.response.send_message(embed=embed("💵 Bail Prices", ("\n".join(changed) + "\n\n" if changed else "")
                                                        + bail_price_list(g) + "\n\nRun `/setup panels which:All of them` "
                                                        "to update the bail and rules panels.", COLOR_GOOD), ephemeral=True)


# -------------------------------- Tickets ---------------------------------

PLAYOFF_CREWS = {
    "referee": ("🏁", "Referee", "referee-applications", "referee-chat"),
    "streamer": ("🎥", "Streamer", "streamer-applications", "streamer-chat"),
}
playoff_application_active: set[tuple[int, int, str]] = set()
playoff_approval_active: set[int] = set()

TICKET_KINDS = {
    "help":    ("🆘", "General Help"),
    "report":  ("🚨", "Report a Player"),
    "dispute": ("⚖️", "Score Dispute"),
    "prize":   ("🎁", "Claim a Prize"),
    "team":    ("🏗️", "Team Request"),
    "bail":    ("💸", "Suspension Appeal"),
    "bailpay": ("💵", "Bail Payment"),
    "clearoff": ("🧹", "Clear Offenses Payment"),
    **{kind: (emoji, f"{label} Application") for kind, (emoji, label, _, _) in PLAYOFF_CREWS.items()},
}


class TicketModal(discord.ui.Modal):
    def __init__(self, kind: str, extra: Optional[dict] = None):
        emoji, label = TICKET_KINDS[kind]
        super().__init__(title=f"{emoji} {label}"[:45])
        self.kind = kind
        self.extra = extra or {}
        self.fields = {}
        spec = {
            "help": [("details", "What do you need help with?", True)],
            "report": [("who", "Who are you reporting? (username)", False),
                       ("details", "What happened? Include proof links", True)],
            "dispute": [("war", "War number (from /war list)", False),
                        ("details", "What's wrong with the score?", True)],
            "prize": [("details", "Which giveaway did you win?", True)],
            "team": [("name", "Team name", False), ("tag", "Short tag (up to 5 letters, optional)", False),
                     ("color", "Team color (like Orange, Navy, or #FF7A1A)", False),
                     ("color2", "Second gradient color (optional)", False),
                     ("details", "Anything else staff should know?", True)],
            "bail": [("details", "Why should your suspension be lifted?", True)],
            "referee": [("roblox", "Roblox username", False), ("availability", "Availability and time zone", True),
                        ("details", "Ref experience and PTW rules knowledge", True)],
            "streamer": [("roblox", "Roblox username", False), ("availability", "Availability and time zone", True),
                         ("details", "Streaming experience and channel link", True)],
            "clearoff": [("cashapp", "Your Cash App $cashtag or name", False),
                         ("amount", "How much did you send?", False),
                         ("details", "Anything else? (paste a payment screenshot link)", True)],
            "bailpay": [("cashapp", "Your Cash App $cashtag or name", False),
                        ("amount", "How much did you send?", False),
                        ("details", "Anything else? (paste a payment screenshot link)", True)],
        }[kind]
        for key, label, long in spec:
            item = discord.ui.TextInput(label=label[:45], style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
                                        max_length=1000 if long else 50,
                                        required=not ((kind == "team" and key in ("tag", "details", "color2"))
                                                      or (kind in ("bailpay", "clearoff") and key == "details")))
            self.fields[key] = item
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        data = {k: v.value for k, v in self.fields.items()}
        data.update(self.extra)
        if self.kind in PLAYOFF_CREWS:
            await submit_playoff_application(interaction, self.kind, data)
        else:
            await open_ticket(interaction, self.kind, data)


def playoff_crew_role(guild, kind):
    return guild.get_role(sget(guild.id, f"playoff_{kind}_role") or 0)


def playoff_application_error(interaction, kind):
    guild = interaction.guild
    if not guild or interaction.channel_id != sget(guild.id, f"playoff_{kind}_applications"):
        return "Use the Apply button in the current playoff application channel."
    role = playoff_crew_role(guild, kind)
    if role is None:
        return "Staff need to finish setting up this application first."
    if interaction.user.get_role(role.id):
        return f"You already have the {role.name} role."
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        return "I need Manage Channels to open your private application ticket."
    return None


async def submit_playoff_application(interaction, kind, data):
    error = playoff_application_error(interaction, kind)
    if error:
        return await deny(interaction, error)
    guild, user = interaction.guild, interaction.user
    key = (guild.id, user.id, kind)
    if key in playoff_application_active:
        return await deny(interaction, "Your application is already being opened.")
    playoff_application_active.add(key)
    try:
        existing = q1("SELECT id, channel_id, data FROM tickets WHERE guild_id=? AND user_id=? AND kind=? "
                      "AND status='open' ORDER BY id DESC LIMIT 1", *key)
        if existing and existing["channel_id"]:
            await interaction.response.defer(ephemeral=True, thinking=True)
            channel = guild.get_channel(existing["channel_id"])
            if channel is None:
                try:
                    channel = await guild.fetch_channel(existing["channel_id"])
                except discord.NotFound:
                    pass
            if channel:
                if not sget(guild.id, f"playoff_application_message_{existing['id']}"):
                    await post_ticket_opening(channel, existing["id"], user, kind, json.loads(existing["data"]))
                return await interaction.followup.send(f"You already have an application open: {channel.mention}", ephemeral=True)
        if existing:
            run("UPDATE tickets SET status='closed' WHERE id=?", existing["id"])
        await open_ticket(interaction, kind, data)
    except discord.HTTPException as exc:
        logging.getLogger("ptw.playoffs").warning("Could not open %s application in guild %s: HTTP %s",
                                                 kind, guild.id, exc.status)
        message = "I couldn't finish opening your application. Try the Apply button again in a moment."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await deny(interaction, message)
    finally:
        playoff_application_active.discard(key)


async def ticket_category(guild: discord.Guild):
    cat = discord.utils.get(guild.categories, name="🎫 ┃ OPEN TICKETS")
    if cat:
        return cat
    ow = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
          guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True)}
    for r in staff_roles_of(guild):
        ow[r] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    return await guild.create_category("🎫 ┃ OPEN TICKETS", overwrites=ow, reason="Ticket system")


async def open_ticket(interaction: discord.Interaction, kind: str, data: dict):
    g, user = interaction.guild, interaction.user
    existing = q1("SELECT * FROM tickets WHERE guild_id=? AND user_id=? AND kind=? AND status='open'", g.id, user.id, kind)
    if existing and g.get_channel(existing["channel_id"]):
        return await interaction.response.send_message(f"You already have one open: <#{existing['channel_id']}>", ephemeral=True)
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    emoji, label = TICKET_KINDS[kind]
    cat = await ticket_category(g)
    staff = g.get_role(cfg(g.id)["staff_role"] or 0)
    ow = {g.default_role: discord.PermissionOverwrite(view_channel=False),
          user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True,
                                            read_message_history=True),
          g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                            read_message_history=True)}
    for r in staff_roles_of(g):
        ow[r] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    tid = run("INSERT INTO tickets (guild_id, user_id, kind, data, status, created_at) VALUES (?,?,?,?, 'open', ?)",
              g.id, user.id, kind, json.dumps(data), now())
    name = f"{emoji}・{kind}-{tid:04d}-{user.name}"[:95]
    try:
        ch = await g.create_text_channel(name, category=cat, overwrites=ow, topic=f"{label} ticket for {user} (#{tid})",
                                         reason="Ticket opened")
    except discord.HTTPException:
        if kind in PLAYOFF_CREWS:
            run("UPDATE tickets SET status='closed' WHERE id=?", tid)
        raise
    run("UPDATE tickets SET channel_id=? WHERE id=?", ch.id, tid)
    await post_ticket_opening(ch, tid, user, kind, data)
    await modlog(g, embed(f"🎫 Ticket #{tid} opened", f"{label} by {user.mention} → {ch.mention}"))
    await interaction.followup.send(f"Your ticket is open: {ch.mention}", ephemeral=True)


async def post_ticket_opening(ch, tid, user, kind, data):
    g = ch.guild
    emoji, label = TICKET_KINDS[kind]
    pretty = {"details": "Details", "who": "Reported player", "war": "War #", "name": "Team name", "tag": "Tag", "color": "Color", "color2": "Second color",
              "cashapp": "Cash App", "amount": "Amount sent", "clear": "Offenses to clear",
              "roblox": "Roblox username", "availability": "Availability and time zone"}
    e = embed(f"{emoji} {label} — Ticket #{tid}", f"Opened by {user.mention}\nStaff will be with you soon.")
    for k, v in data.items():
        if v:
            e.add_field(name=pretty.get(k, k), value=v[:1000], inline=k != "details")
    if kind in ("bail", "bailpay"):
        s = is_suspended(g.id, user.id)
        e.add_field(name="Suspension", value=(f"#{s['id']} — {s['reason'][:200]}\n" +
                                              (f"Ends <t:{s['ends_at']}:R>" if s["ends_at"] else "Permanent")
                                              + f"\nOffense: **{offense_label(s['offense'])}** • Punishment: **{susp_length(s)}** • Bail: **${bail_price(g.id, s):.2f}**")
                    if s else "Not currently suspended", inline=False)
    if kind == "bailpay":
        e.add_field(name="Staff", value=f"Check the Cash App account **{cashtag(g.id)}** for this payment, then lift the "
                                        f"suspension. If it's not there, close the ticket.", inline=False)
    items = [("🙋 Claim", f"cw:ticket:claim:{tid}", discord.ButtonStyle.secondary)]
    if kind == "team":
        items.append(("✅ Approve Team", f"cw:ticket:approve:{tid}", discord.ButtonStyle.success))
    if kind in PLAYOFF_CREWS:
        items.append(("✅ Approve Application", f"cw:ticket:crewapprove:{tid}", discord.ButtonStyle.success))
    if kind in ("bail", "bailpay"):
        items.append(("🔓 Lift Suspension", f"cw:ticket:unsuspend:{tid}", discord.ButtonStyle.success))
    if kind == "clearoff":
        n = data.get("clear", "all")
        e.add_field(name="Offenses", value=f"Has **{offense_count(g.id, user.id)}/{OFFENSE_LIMIT}** • Wants to clear **{n}** "
                                           f"for **${clear_price(g.id, 'all' if n == 'all' else int(n), offense_count(g.id, user.id)):.2f}**", inline=False)
        e.add_field(name="Staff", value=f"Check **{cashtag(g.id)}** for the payment, then click Clear Offenses.", inline=False)
        items.append(("🧹 Clear Offenses", f"cw:ticket:clearoff:{tid}", discord.ButtonStyle.success))
    items.append(("🔒 Close", f"cw:ticket:close:{tid}", discord.ButtonStyle.danger))
    message = await ch.send(content=f"{user.mention} {staff_role_mention(g)}", embed=e, view=buttons(*items),
                            allowed_mentions=discord.AllowedMentions(users=True, roles=True))
    if kind in PLAYOFF_CREWS:
        sset(g.id, f"playoff_application_message_{tid}", message.id)


async def on_panel(interaction: discord.Interaction, parts):
    kind = parts[2]
    if kind in PLAYOFF_CREWS:
        error = playoff_application_error(interaction, kind)
        if error:
            return await deny(interaction, error)
        return await interaction.response.send_modal(TicketModal(kind))
    if kind in ("bail", "bailinfo", "bailpay") and not is_suspended(interaction.guild_id, interaction.user.id):
        return await deny(interaction, "You're not suspended, so there's nothing to appeal or pay 🙂")
    if kind == "clearinfo":
        have = offense_count(interaction.guild_id, interaction.user.id)
        if not have:
            return await deny(interaction, "You don't have any offenses to clear 😇")
        tag = cashtag(interaction.guild_id)
        opts = [n for n in (1, 2, 3) if n < have] + ["all"]
        lines = "\n".join(f"• Clear **{'all ' + str(have) if n == 'all' else n}** offense{'s' if (have if n == 'all' else n) > 1 else ''}: "
                           f"**${clear_price(interaction.guild_id, n, have):.2f}**" for n in opts)
        e = embed("🧹 Clear Your Offenses", f"You have **{have}/{OFFENSE_LIMIT}** offenses. Clearing them means future "
                                           f"punishments start lower and you're further from a ban.\n\n{lines}\n\n"
                                           f"**1.** Send the amount to **{tag}** on Cash App with your Discord name "
                                           f"**{interaction.user.name}** in the note\n**2.** Click the option you paid for below",
                  discord.Color.from_rgb(0, 214, 50))
        return await interaction.response.send_message(embed=e, ephemeral=True, view=buttons(*[
            (f"Paid for {'all' if n == 'all' else n}", f"cw:panel:clearpay:{n}", discord.ButtonStyle.success) for n in opts]))
    if kind == "clearpay":
        return await interaction.response.send_modal(TicketModal("clearoff", {"clear": parts[3]}))
    if kind == "bailinfo":
        s = is_suspended(interaction.guild_id, interaction.user.id)
        length = f"{offense_label(s['offense'])} → {susp_length(s)}"
        price = bail_price(interaction.guild_id, s)
        tag = cashtag(interaction.guild_id)
        e = embed("💵 Pay Your Bail",
                  f"Your suspension: **{length}**\nBail: **${price:.2f}**\n\n"
                  f"**1.** Open Cash App and send **${price:.2f}** to **{tag}**\n"
                  f"**2.** In the note, put your Discord name: **{interaction.user.name}**\n"
                  f"**3.** Click **✅ I've Paid** below and fill in the form\n\n"
                  f"Staff check the payment and lift your suspension. Payments without your Discord name in the note "
                  f"may not be found.", discord.Color.from_rgb(0, 214, 50))
        return await interaction.response.send_message(
            embed=e, view=buttons(("✅ I've Paid", "cw:panel:bailpay", discord.ButtonStyle.success)), ephemeral=True)
    if kind == "team" and membership(interaction.guild_id, interaction.user.id):
        return await deny(interaction, "You're already on a team. Leave it before requesting a new one.")
    await interaction.response.send_modal(TicketModal(kind))


async def on_ticket(interaction: discord.Interaction, parts):
    action, tid = parts[2], int(parts[3])
    t = q1("SELECT * FROM tickets WHERE id=? AND guild_id=? AND channel_id=?",
           tid, interaction.guild_id, interaction.channel_id)
    g = interaction.guild
    if not t or t["status"] != "open":
        return await deny(interaction, "This ticket is already closed.")
    staff = is_staff(interaction.user)

    if action == "crewapprove":
        return await approve_playoff_application(interaction, t)

    if action == "claim":
        if not staff:
            return await deny(interaction, "Only staff can claim tickets.")
        run("UPDATE tickets SET claimed_by=? WHERE id=?", interaction.user.id, tid)
        return await interaction.response.send_message(embed=embed("🙋 Claimed", f"{interaction.user.mention} is handling this ticket."))

    if action == "approve":
        if not has_level(interaction.user, 2):
            return await deny(interaction, "You need 🛡️ Staff or higher to approve teams.")
        data = json.loads(t["data"] or "{}")
        owner = g.get_member(t["user_id"])
        if not owner:
            return await deny(interaction, "The person who opened this ticket left the server.")
        color = parse_color(data.get("color", ""))
        second_text = data.get("color2", "").strip()
        second = parse_color(second_text) if second_text else None
        if color is None or (second_text and second is None):
            return await deny(interaction, "Invalid team color. Use a named color or hex code.")
        label = data["color"] + (" → " + second_text if second_text else "")
        await interaction.response.defer(thinking=True)
        result = await create_team(g, owner, data.get("name", "New Team")[:32], color, data.get("tag") or None,
                                   interaction.user, label, second)
        if isinstance(result, str):
            return await interaction.followup.send(result, ephemeral=True)
        return await interaction.followup.send(embed=result)

    if action == "clearoff":
        if not has_level(interaction.user, 3):
            return await deny(interaction, "You need ⚔️ Higher Staff or higher to clear offenses.")
        n = json.loads(t["data"] or "{}").get("clear", "all")
        done = clear_offenses(g.id, t["user_id"], "all" if n == "all" else int(n))
        e = embed("🧹 Offenses Cleared", f"Cleared **{done}** offense{'s' if done != 1 else ''} for <@{t['user_id']}> "
                                        f"(ticket #{tid}). They now have **{offense_count(g.id, t['user_id'])}/{OFFENSE_LIMIT}**.\n"
                                        f"By {interaction.user.mention}", COLOR_GOOD)
        await modlog(g, e)
        return await interaction.response.send_message(embed=e)

    if action == "unsuspend":
        if not has_level(interaction.user, 3):
            return await deny(interaction, "You need ⚔️ Higher Staff or higher to lift suspensions.")
        if not is_suspended(g.id, t["user_id"]):
            return await deny(interaction, "They aren't suspended anymore.")
        e = await lift_suspension(g, t["user_id"], interaction.user.mention, f"Appeal accepted (ticket #{tid})")
        return await interaction.response.send_message(embed=e)

    if action == "close":
        if not staff and interaction.user.id != t["user_id"]:
            return await deny(interaction, "You can't close this ticket.")
        if tid in playoff_approval_active:
            return await deny(interaction, "Let the approval finish before closing this application.")
        run("UPDATE tickets SET status='closed' WHERE id=?", tid)
        await interaction.response.send_message(embed=embed("🔒 Closing", "This ticket will be deleted in 5 seconds.", COLOR_BAD))
        ch = interaction.channel
        lines = []
        try:
            async for m in ch.history(limit=500, oldest_first=True):
                text = m.content or ""
                for em in m.embeds:
                    text += f" [embed: {em.title or ''} {em.description or ''}]"
                lines.append(f"[{m.created_at:%Y-%m-%d %H:%M}] {m.author}: {text}")
        except discord.HTTPException:
            pass
        emoji, label = TICKET_KINDS.get(t["kind"], ("🎫", "Ticket"))
        file = discord.File(io.BytesIO("\n".join(lines).encode()), filename=f"ticket-{tid}.txt")
        await modlog(g, embed(f"🔒 Ticket #{tid} closed", f"{label} by <@{t['user_id']}>\nClosed by {interaction.user.mention}"),
                     file=file)
        await asyncio.sleep(5)
        try:
            await ch.delete(reason=f"Ticket #{tid} closed")
        except discord.HTTPException:
            pass


async def approve_playoff_application(interaction, ticket):
    kind = ticket["kind"]
    if kind not in PLAYOFF_CREWS or not has_level(interaction.user, 2):
        return await deny(interaction, "You need 🛡️ Staff or higher to approve playoff applications.")
    data = json.loads(ticket["data"])
    if data.get("approved_by"):
        return await deny(interaction, "This application has already been approved.")
    guild = interaction.guild
    role = playoff_crew_role(guild, kind)
    if (role is None or role.permissions.value or not guild.me or not guild.me.guild_permissions.manage_roles
            or not role.is_assignable()):
        return await deny(interaction, f"Run /{kind} to check the bot permissions and crew role.")
    tid = ticket["id"]
    if tid in playoff_approval_active:
        return await deny(interaction, "This application is already being reviewed.")
    playoff_approval_active.add(tid)
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            member = guild.get_member(ticket["user_id"]) or await guild.fetch_member(ticket["user_id"])
            if not member.get_role(role.id):
                await member.add_roles(role, reason=f"PTW playoff application #{tid} approved by {interaction.user.id}")
        except discord.NotFound:
            return await interaction.followup.send("The applicant or role is no longer in this server.", ephemeral=True)
        except discord.HTTPException as exc:
            logging.getLogger("ptw.playoffs").warning("Application %s approval failed: HTTP %s", tid, exc.status)
            return await interaction.followup.send("I couldn't assign the role. Check my permissions and try again.", ephemeral=True)
        data["approved_by"] = interaction.user.id
        run("UPDATE tickets SET data=? WHERE id=?", json.dumps(data), tid)
        chat_id = sget(guild.id, f"playoff_{kind}_chat")
        message = f"✅ {member.mention} was approved for **{role.name}**."
        if chat_id:
            message += f" Your crew chat is <#{chat_id}>."
        try:
            await interaction.channel.send(message, allowed_mentions=discord.AllowedMentions(users=[member], roles=False))
        except discord.HTTPException:
            pass
        await interaction.followup.send(f"Application approved. {member.mention} has the role.", ephemeral=True)
    finally:
        playoff_approval_active.discard(tid)


# ------------------------------ Panels ------------------------------------

def panel_specs(guild):
    """key -> (embed, view) for every button panel."""
    return {
        "verification": (
            embed("✅ Verify to Join PTW",
                  "To see the rest of the server, verify with your **Roblox username**.\n\n"
                  "1️⃣ Click **Verify** below\n2️⃣ Type your Roblox **username** (not display name)\n"
                  "3️⃣ Pick your positions: PG, SG, SF, PF and/or C\n"
                  "4️⃣ You get the ✅ Verified role and your nickname becomes **Name (@RobloxName)**\n\n"
                  "*One Roblox account per person. Alts aren't allowed.*", COLOR_GOOD),
            buttons(("✅ Verify", "cw:verify:go", discord.ButtonStyle.success))),
        "tickets": (
            embed("🎫 PTW Support",
                  "Need staff? Pick a button below and a private channel will open for you.\n\n"
                  "🆘 **General Help**: questions about anything\n"
                  "🚨 **Report a Player**: cheating, toxicity, rule breaking\n"
                  "⚖️ **Score Dispute**: a team war score is wrong\n"
                  "🎁 **Claim a Prize**: you won a giveaway"),
            buttons(("🆘 General Help", "cw:panel:help", discord.ButtonStyle.primary),
                    ("🚨 Report a Player", "cw:panel:report", discord.ButtonStyle.danger),
                    ("⚖️ Score Dispute", "cw:panel:dispute", discord.ButtonStyle.secondary),
                    ("🎁 Claim a Prize", "cw:panel:prize", discord.ButtonStyle.success))),
        "make_team": (
            embed("🏗️ Start Your Own Team",
                  "Want to own a team in PTW? Click below, fill in your team name, tag and one or two colors, "
                  "and staff will review it. Once approved you become the 👑 **Team Owner**."),
            buttons(("🏗️ Request a Team", "cw:panel:team", discord.ButtonStyle.success))),
        "bail": (
            embed("💸 Bail & Appeals",
                  "Suspended? You have two ways out early:\n\n"
                  "💵 **Pay Bail**: pay the bail for your suspension length on Cash App and staff lift it.\n"
                  "💸 **Appeal**: think it was unfair? Tell staff why.\n"
                  "🧹 **Clear Offenses**: wipe offenses off your record so you're further from a ban.\n\n"
                  "__Clear offenses__\n" + " • ".join(f"{n} for ${clear_price(guild.id, n):g}" for n in (1, 2, 3, 4))
                  + "\n\n"
                  "__Bail prices__\n" + bail_price_list(guild.id)),
            buttons(("💵 Pay Bail", "cw:panel:bailinfo", discord.ButtonStyle.success),
                    ("🧹 Clear Offenses", "cw:panel:clearinfo", discord.ButtonStyle.secondary),
                    ("💸 Appeal My Suspension", "cw:panel:bail", discord.ButtonStyle.primary))),
        "cmds": (
            command_guide(),
            None),
        "staff_chat": (
            staff_command_guide(),
            None),
        "suspension_rules": (
            embed("📕 Suspension Rules",
                  "Each time you break the same rule, the punishment goes up a step. "
                  "Prices are the bail to get out early.\n\n" + bail_price_list(guild.id) +
                  "\n\nWhile suspended you **can't** play team wars, join teams or enter giveaways.\n"
                  "Pay bail or appeal in the bail channel.\n\n*Staff can change these any time.*", COLOR_BAD),
            None),
    }


PANEL_LABEL = {"verification": "✅ verification", "tickets": "🎫 tickets", "make_team": "🏗️ make-a-team",
               "bail": "💸 bail", "suspension_rules": "📕 suspension-rules", "cmds": "🤖 cmds (command guide)",
               "staff_chat": "🛡️ staff-chat (staff command guide)"}


def command_guide() -> discord.Embed:
    e = embed("🤖 PTW Bot Commands", "Everything you can use. Type `/` and the command name.")
    e.add_field(name="🏀 Teams", inline=False, value=
                "`/team info` roster & record • `/team list` all teams • `/h2h` head-to-head\n"
                "**Team leaders:** `/team sign` `/team release` `/lfg`\n"
                "**Team Owner:** `/team promote` (Head Coach / Captain) `/team demote` `/team transfer` `/team disband`\n"
                "`/team leave` leave your team • want a team? use the make-a-team channel")
    e.add_field(name="⚔️ Team Wars", inline=False, value=
                "`/war challenge` challenge a team • `/war report` report the score\n"
                "`/war cancel` • `/war list` • unreported wars are voided automatically")
    e.add_field(name="🏆 Standings & Playoffs", inline=False, value=
                "`/standings` by division • `/division list` • `/playoffs bracket` • `/strikes` a team's strikes")
    e.add_field(name="📊 Players", inline=False, value=
                "`/card` or `/stats` your player card • `/leaderboard` top players • `/whois` Roblox account\n"
                "`/position` change your positions • `/rank` your level • `/levels` top 10")
    e.add_field(name="🆓 Free Agency & Trades", inline=False, value=
                "`/fa join` `/fa leave` `/fa list` • `/trade` propose a 1-for-1 trade")
    e.add_field(name="🚫 Discipline", inline=False, value=
                "`/offenses` your record • `/warnings` your warnings • `/suspensions` who's suspended\n"
                "Pay bail, clear offenses or appeal in the bail channel • get help in the tickets channel")
    e.set_footer(text="PTW Bot • Staff commands are in the staff guide")
    return e


def staff_command_guide() -> discord.Embed:
    e = embed("🛡️ Staff Commands", "Each level can also use everything in the levels below it.", COLOR_BAD)
    e.add_field(name="🔰 Lower Staff", inline=False, value=
                "Claim & close tickets • `/warn` • `/warnings @player` • `/poll` • `/admin overview`")
    e.add_field(name="🛡️ Staff", inline=False, value=
                "`/team create` • `/unwarn` • `/strike` `/unstrike` • `/shame` • `/announce` • `/giveaway` • "
                "`/activitycheck` • `/powerrankings` • `/division set` `/division remove`\n"
                "`/admin setresult` `/admin void` `/admin forcesign` `/admin removeplayer` `/admin fa join` `/admin fa remove`\n"
                "Approve team request tickets")
    e.add_field(name="⚔️ Higher Staff", inline=False, value=
                "`/suspend` `/unsuspend` `/clearoffenses` • lift suspensions & clear offenses in bail tickets\n"
                "`/admin deleteteam` • `/admin rosterlock` • `/playoffs start` `/playoffs cancel`\n"
                "`/referee` • `/streamer` to set up playoff applications and crew chats\n"
                "`/preseason finalist award` to award the Season 1 playoff role")
    e.add_field(name="👑 Admin", inline=False, value=
                "`/setup quick` `panels` `roles` `verification` `unverified` `banlock` `unlock` `channels` `staffrole` "
                "`rosterlimit` `cooldown` `voidhours` `bail` `newseason`\n`/purge` • `/forcereverify`")
    e.add_field(name="🛡️ Server security", inline=False, value=
                "`/antiraid` and `/antinuke` are available to the Discord server owner and the authorized account.")
    e.set_footer(text="Before lifting a suspension or clearing offenses for money, check the Cash App payment arrived.")
    return e


async def post_panels(guild: discord.Guild, only=None, force=False):
    """Posts the button panels and returns a report line per panel.
    only = set of keys (None = all). force = post a fresh copy even if one is already there."""
    report = []
    for key, (e, view) in panel_specs(guild).items():
        if only is not None and key not in only:
            continue
        ch = chan(guild, key)
        if not ch:
            report.append(f"❌ {PANEL_LABEL[key]}: I can't find that channel. Run `/setup quick` first.")
            continue
        old_id = sget(guild.id, f"panel_{key}")
        if old_id:
            try:
                old = await ch.fetch_message(old_id)
                if not force:
                    report.append(f"✔️ {PANEL_LABEL[key]}: already posted")
                    continue
                await old.delete()
            except discord.HTTPException:
                pass  # it was deleted, post a new one
        try:
            msg = await ch.send(embed=e, view=view) if view else await ch.send(embed=e)
            sset(guild.id, f"panel_{key}", msg.id)
            report.append(f"✅ {PANEL_LABEL[key]}: posted in {ch.mention}")
        except discord.HTTPException as ex:
            report.append(f"❌ {PANEL_LABEL[key]}: couldn't post in {ch.mention} ({ex.text or ex.status}). "
                          f"Make sure my role can see and send messages there.")
    return report


# ==========================================================================
#  ROSTER LOCK + TRANSFER COOLDOWN
# ==========================================================================

def roster_locked(guild_id) -> bool:
    return bool(sget(guild_id, "roster_lock"))


def cooldown_hours(guild_id) -> int:
    v = sget(guild_id, "cooldown_hours")
    return 24 if v is None else v


def start_cooldown(guild_id, user_id):
    hours = cooldown_hours(guild_id)
    if hours > 0:
        sset(guild_id, f"cd_{user_id}", now() + hours * 3600)


def move_block(guild_id, user_id=None):
    """Why a roster move can't happen right now, or None if it can."""
    if roster_locked(guild_id):
        return "🔒 Rosters are **locked** right now, so no signings, releases or trades."
    if user_id:
        until = sget(guild_id, f"cd_{user_id}")
        if until and until > now():
            return f"⏳ <@{user_id}> left a team recently and can't join a new one until <t:{until}:R>."
    return None


@admin.command(name="rosterlock", description="Lock or unlock all rosters (no signings, releases or trades)")
@app_commands.choices(state=[app_commands.Choice(name="🔒 Lock", value=1), app_commands.Choice(name="🔓 Unlock", value=0)])
async def admin_rosterlock(interaction: discord.Interaction, state: app_commands.Choice[int]):
    if not await staff_only(interaction):
        return
    sset(interaction.guild_id, "roster_lock", state.value)
    e = embed("🔒 Rosters Locked" if state.value else "🔓 Rosters Unlocked",
              "No signings, releases, leaving or trades until staff unlock them." if state.value
              else "Teams can sign, release and trade again.", COLOR_BAD if state.value else COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await log(interaction.guild, "transactions_ch", e)
    await post(interaction.guild, "announcements", e)


@setup.command(name="cooldown", description="Hours a player must wait to join a new team after leaving one (0 = off)")
async def setup_cooldown(interaction: discord.Interaction, hours: app_commands.Range[int, 0, 336]):
    sset(interaction.guild_id, "cooldown_hours", hours)
    await command_reply(interaction, embed=embed("⏳ Transfer Cooldown",
                                                        f"Players now wait **{hours} hours** after leaving a team." if hours
                                                        else "Transfer cooldown is **off**.", COLOR_GOOD))


# ==========================================================================
#  WIN STREAKS + HEAD TO HEAD
# ==========================================================================

def streak(crew_id, season):
    """('W', 3) means 3 wins in a row. ('', 0) if no games."""
    kind, n = "", 0
    for war in q("SELECT * FROM wars WHERE season=? AND status='confirmed' AND (crew_a=? OR crew_b=?) ORDER BY id DESC",
                 season, crew_id, crew_id):
        mine, theirs = (war["score_a"], war["score_b"]) if war["crew_a"] == crew_id else (war["score_b"], war["score_a"])
        r = "W" if mine > theirs else "L"
        if not kind:
            kind = r
        if r != kind:
            break
        n += 1
    return kind, n


def streak_badge(crew_id, season) -> str:
    kind, n = streak(crew_id, season)
    if kind == "W" and n >= 2:
        return f" 🔥{n}"
    if kind == "L" and n >= 3:
        return f" 🧊{n}"
    return ""


@bot.tree.command(name="h2h", description="Head-to-head record between two teams")
@app_commands.autocomplete(team1=crew_autocomplete, team2=crew_autocomplete)
async def h2h_cmd(interaction: discord.Interaction, team1: str, team2: str):
    g = interaction.guild_id
    a, b = crew_by_name(g, team1), crew_by_name(g, team2)
    if not a or not b or a["id"] == b["id"]:
        return await interaction.response.send_message("Pick two different teams.", ephemeral=True)
    wars = q("SELECT * FROM wars WHERE guild_id=? AND status='confirmed' AND "
             "((crew_a=? AND crew_b=?) OR (crew_a=? AND crew_b=?)) ORDER BY id DESC",
             g, a["id"], b["id"], b["id"], a["id"])
    aw = bw = ap = bp = 0
    recent = []
    for w in wars:
        sa_, sb_ = (w["score_a"], w["score_b"]) if w["crew_a"] == a["id"] else (w["score_b"], w["score_a"])
        ap += sa_
        bp += sb_
        if sa_ > sb_:
            aw += 1
        else:
            bw += 1
        if len(recent) < 5:
            win = crew_label(a) if sa_ > sb_ else crew_label(b)
            recent.append(f"`#{w['id']}` S{w['season']} • **{sa_}-{sb_}** • {win} won"
                          + (" 🏆 *playoffs*" if (w["kind"] or "") == "playoff" else ""))
    e = embed(f"⚔️ {crew_label(a)} vs {crew_label(b)}",
              f"**{crew_label(a)}**: {aw} wins\n**{crew_label(b)}**: {bw} wins\n"
              f"Points: {ap} - {bp}\nGames: {len(wars)}")
    e.add_field(name="Last 5", value="\n".join(recent) or "They haven't played yet.", inline=False)
    await command_reply(interaction, embed=e)


# ==========================================================================
#  AUTO VOID
# ==========================================================================

def void_hours(guild_id) -> int:
    v = sget(guild_id, "void_hours")
    return 24 if v is None else v


@setup.command(name="voidhours", description="Hours after a war is accepted before it's voided if nobody reports (0 = off)")
async def setup_voidhours(interaction: discord.Interaction, hours: app_commands.Range[int, 0, 336]):
    sset(interaction.guild_id, "void_hours", hours)
    await command_reply(interaction, embed=embed("⚪ Auto Void",
                                                        f"Unreported wars are voided **{hours} hours** after they're accepted." if hours
                                                        else "Auto void is **off**.", COLOR_GOOD))


async def void_war(guild: discord.Guild, w, reason: str):
    run("UPDATE wars SET status='void' WHERE id=?", w["id"])
    e = embed("⚪ War Voided", f"**{war_title(w)}**\n{reason}\n\nNo one wins. It doesn't count for either team.",
              discord.Color.light_grey())
    await log(guild, "results_ch", e)
    await modlog(guild, e)


@admin.command(name="void", description="Void a war so it counts for nobody")
async def admin_void(interaction: discord.Interaction, war_id: int, reason: Optional[app_commands.Range[str, 0, 200]] = None):
    if not await staff_only(interaction):
        return
    w = q1("SELECT * FROM wars WHERE id=? AND guild_id=?", war_id, interaction.guild_id)
    if not w:
        return await interaction.response.send_message("War not found.", ephemeral=True)
    if (w["kind"] or "") == "playoff":
        return await interaction.response.send_message("That's a playoff game. Use `/admin setresult` to decide it instead.",
                                                       ephemeral=True)
    await void_war(interaction.guild, w, f"Voided by {interaction.user.mention}" + (f": {reason}" if reason else ""))
    await interaction.response.send_message(f"War #{war_id} voided.", ephemeral=True)


async def auto_void_tick():
    for w in q("SELECT * FROM wars WHERE status='accepted' AND accepted_at IS NOT NULL AND COALESCE(kind,'regular') != 'playoff'"):
        guild = bot.get_guild(w["guild_id"])
        hours = void_hours(w["guild_id"])
        if guild and hours and w["accepted_at"] + hours * 3600 <= now():
            await void_war(guild, w, f"Nobody reported a score within {hours} hours.")


# ==========================================================================
#  PLAYOFFS
# ==========================================================================

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS playoffs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, season INTEGER, size INTEGER, format TEXT,
        name TEXT, status TEXT, champion INTEGER, created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS playoff_matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, playoff_id INTEGER, round INTEGER, slot INTEGER,
        crew_a INTEGER, crew_b INTEGER, seed_a INTEGER, seed_b INTEGER, winner INTEGER, war_id INTEGER
    );
    """
)
db.commit()


def seed_order(n):
    """Bracket order so 1 meets n, and 1 and 2 can only meet in the final."""
    order = [1]
    while len(order) < n:
        size = len(order) * 2
        order = [x for s in order for x in (s, size + 1 - s)]
    return order


def round_name(teams_left):
    return {2: "Finals", 4: "Semifinals", 8: "Quarterfinals", 16: "Round of 16"}.get(teams_left, f"Round of {teams_left}")


def overall_ranking(guild_id, division=None):
    season = cfg(guild_id)["season"]
    rows = []
    for c in q("SELECT * FROM crews WHERE guild_id=?", guild_id):
        if division and (c["division"] or "").lower() != division.lower():
            continue
        w, l, pf, pa = crew_record(c["id"], season)
        rows.append((c, w, l, pf - pa))
    rows.sort(key=lambda r: (-r[1], r[2], -r[3], r[0]["name"].lower()))
    return rows


async def create_playoff_war(guild, p, match, rnd_label):
    wid = run("""INSERT INTO wars (guild_id, season, crew_a, crew_b, format, scheduled, status, created_at, kind,
                 accepted_at, playoff_match) VALUES (?,?,?,?,?,?, 'accepted', ?, 'playoff', ?, ?)""",
              guild.id, p["season"], match["crew_a"], match["crew_b"], p["format"], f"🏆 {p['name']} • {rnd_label}",
              now(), now(), match["id"])
    run("UPDATE playoff_matches SET war_id=? WHERE id=?", wid, match["id"])
    w = q1("SELECT * FROM wars WHERE id=?", wid)
    a, b = crew_by_id(match["crew_a"]), crew_by_id(match["crew_b"])
    pings = " ".join(f"<@&{c['role_id']}>" for c in (a, b) if c and c["role_id"])
    e = embed(f"🏆 Playoff Game — {rnd_label}",
              f"**War #{wid}** • ({match['seed_a']}) {crew_label(a)} vs ({match['seed_b']}) {crew_label(b)}\n"
              f"Format: **{p['format']}**\n\nPlay it, then a team leader runs `/war report war_id:{wid}`.\n"
              f"Playoff games don't auto-void and don't count in regular-season standings.", COLOR_GOOD)
    ch_id = cfg(guild.id)["wars_ch"]
    ch = guild.get_channel(ch_id) if ch_id else None
    if ch:
        try:
            await ch.send(content=pings or None, embed=e)
        except discord.HTTPException:
            pass
    return w


def bracket_embed(p):
    matches = q("SELECT * FROM playoff_matches WHERE playoff_id=? ORDER BY round, slot", p["id"])
    e = embed(f"🏆 {p['name']} Bracket", f"Season {p['season']} • {p['size']} teams • {p['format']}"
              + (f"\n\n👑 **CHAMPIONS: {crew_label(crew_by_id(p['champion']))}** 👑" if p["champion"] and crew_by_id(p["champion"]) else ""),
              discord.Color.from_rgb(242, 201, 76))
    rounds = {}
    for m in matches:
        rounds.setdefault(m["round"], []).append(m)
    for rnd, ms in sorted(rounds.items()):
        teams_left = p["size"] // (2 ** (rnd - 1))
        lines = []
        for m in ms:
            a, b = crew_by_id(m["crew_a"]), crew_by_id(m["crew_b"])
            an = f"({m['seed_a']}) {crew_label(a) if a else '?'}"
            bn = f"({m['seed_b']}) {crew_label(b) if b else '?'}"
            w = q1("SELECT * FROM wars WHERE id=?", m["war_id"]) if m["war_id"] else None
            if m["winner"]:
                score = f"{w['score_a']}-{w['score_b']}" if w and w["score_a"] is not None else ""
                an = f"**{an}** ✅" if m["winner"] == m["crew_a"] else f"~~{an}~~"
                bn = f"**{bn}** ✅" if m["winner"] == m["crew_b"] else f"~~{bn}~~"
                lines.append(f"{an} vs {bn} `{score}`")
            else:
                lines.append(f"{an} vs {bn}" + (f" • War #{m['war_id']}" if m["war_id"] else ""))
        e.add_field(name=f"🏀 {round_name(teams_left)}", value="\n".join(lines)[:1024], inline=False)
    e.timestamp = discord.utils.utcnow()
    return e


async def refresh_bracket(guild, p):
    p = q1("SELECT * FROM playoffs WHERE id=?", p["id"])
    ch = chan(guild, "events") or guild.get_channel(cfg(guild.id)["wars_ch"] or 0)
    if not ch:
        return
    mid = sget(guild.id, f"bracket_{p['id']}")
    e = bracket_embed(p)
    try:
        if mid:
            msg = await ch.fetch_message(mid)
            await msg.edit(embed=e)
            return
    except discord.HTTPException:
        pass
    try:
        msg = await ch.send(embed=e)
        sset(guild.id, f"bracket_{p['id']}", msg.id)
    except discord.HTTPException:
        pass


playoffs = app_commands.Group(name="playoffs", description="Playoffs")


@playoffs.command(name="start", description="Start playoffs from the current standings (staff only)")
@app_commands.describe(teams="How many teams make it", format="Game format", division="Only use teams from this division",
                       name="Name, like 'Season 1 Playoffs'")
@app_commands.choices(teams=[app_commands.Choice(name=f"{n} teams", value=n) for n in (4, 8, 16)],
                      format=[app_commands.Choice(name=f, value=f) for f in FORMATS])
@app_commands.autocomplete(division=division_autocomplete)
async def playoffs_start(interaction: discord.Interaction, teams: app_commands.Choice[int], format: app_commands.Choice[str],
                         division: Optional[str] = None, name: Optional[app_commands.Range[str, 1, 60]] = None):
    if not is_staff(interaction.user):
        return await interaction.response.send_message("Staff only.", ephemeral=True)
    g = interaction.guild
    if q1("SELECT 1 FROM playoffs WHERE guild_id=? AND status='active'", g.id):
        return await interaction.response.send_message("Playoffs are already running. Finish or `/playoffs cancel` them first.",
                                                       ephemeral=True)
    ranked = overall_ranking(g.id, division)
    if len(ranked) < teams.value:
        return await interaction.response.send_message(f"Only {len(ranked)} teams qualify, so you can't run {teams.value}. "
                                                       f"Pick a smaller size.", ephemeral=True)
    await command_defer(interaction, thinking=True)
    season = cfg(g.id)["season"]
    title = name or (f"Season {season} {division} Playoffs" if division else f"Season {season} Playoffs")
    pid = run("INSERT INTO playoffs (guild_id, season, size, format, name, status, created_at) VALUES (?,?,?,?,?, 'active', ?)",
              g.id, season, teams.value, format.value, title, now())
    p = q1("SELECT * FROM playoffs WHERE id=?", pid)
    seeds = {i + 1: r[0] for i, r in enumerate(ranked[:teams.value])}
    order = seed_order(teams.value)
    for slot in range(teams.value // 2):
        sa_, sb_ = order[slot * 2], order[slot * 2 + 1]
        mid = run("INSERT INTO playoff_matches (playoff_id, round, slot, crew_a, crew_b, seed_a, seed_b) VALUES (?,?,?,?,?,?,?)",
                  pid, 1, slot, seeds[sa_]["id"], seeds[sb_]["id"], sa_, sb_)
        await create_playoff_war(g, p, q1("SELECT * FROM playoff_matches WHERE id=?", mid), round_name(teams.value))
    await refresh_bracket(g, p)
    e = embed(f"🏆 {title} have started!",
              "\n".join(f"**{s}.** {crew_label(c)}" for s, c in seeds.items())
              + "\n\nEvery game is posted in the team-wars channel. Good luck! 🏀", discord.Color.from_rgb(242, 201, 76))
    await post(g, "announcements", e)
    await command_followup(interaction, embed=e)


@playoffs.command(name="bracket", description="See the playoff bracket")
async def playoffs_bracket(interaction: discord.Interaction):
    p = q1("SELECT * FROM playoffs WHERE guild_id=? ORDER BY id DESC LIMIT 1", interaction.guild_id)
    if not p:
        return await interaction.response.send_message("There haven't been any playoffs yet.", ephemeral=True)
    await command_reply(interaction, embed=bracket_embed(p))


@playoffs.command(name="cancel", description="Cancel the running playoffs (staff only)")
async def playoffs_cancel(interaction: discord.Interaction):
    if not is_staff(interaction.user):
        return await interaction.response.send_message("Staff only.", ephemeral=True)
    p = q1("SELECT * FROM playoffs WHERE guild_id=? AND status='active'", interaction.guild_id)
    if not p:
        return await interaction.response.send_message("No playoffs are running.", ephemeral=True)
    run("UPDATE playoffs SET status='cancelled' WHERE id=?", p["id"])
    run("UPDATE wars SET status='cancelled' WHERE status IN ('accepted','disputed') AND playoff_match IN "
        "(SELECT id FROM playoff_matches WHERE playoff_id=?)", p["id"])
    await interaction.response.send_message(embed=embed("🚫 Playoffs Cancelled", f"**{p['name']}** were cancelled.", COLOR_BAD))


bot.tree.add_command(playoffs)


# -------------------------------- Preseason --------------------------------

PRESEASON_CATEGORY = "🏀 ┃ PRESEASON"
PRESEASON_STAGE = "🎙️・Preseason Stage"
PRESEASON_DISCUSSION = "preseason-schedule-talk"
PRESEASON_BRACKET = "preseason-bracket"
PRESEASON_TEXT = {
    "preseason-announcements": "Official PTW preseason updates and league notices.",
    PRESEASON_BRACKET: "The live six-team PTW preseason bracket.",
    "scheduled-games": "Official preseason matchups and tip-off times. Staff post here using /preseason schedule.",
    "preseason-scores": "Official preseason results posted by league staff.",
    PRESEASON_DISCUSSION: "Discuss matchups, confirm availability and coordinate schedule changes.",
}
PRESEASON_ICONS = {"preseason-announcements": "📢", PRESEASON_BRACKET: "🏆", "scheduled-games": "📅", "preseason-scores": "📊", PRESEASON_DISCUSSION: "💬"}
preseason = app_commands.guild_only(GatedGroup(name="preseason", description="PTW preseason"))
preseason_setup_active: set[int] = set()
preseason_bracket_locks: dict[int, asyncio.Lock] = {}
preseason_finalist = app_commands.Group(name="finalist", description="Award the preseason playoff role", parent=preseason)
preseason_award_active: set[int] = set()
PRESEASON_FINALIST_ROLE = "preseason playoff finalist S1"


async def saved_league_channel(guild, key, channel_type):
    channel_id = sget(guild.id, key)
    if not channel_id:
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.NotFound:
            return None
    return channel if isinstance(channel, channel_type) else None


def league_channel_overwrites(guild, *, stage=False, discussion=False):
    config = cfg(guild.id)
    verified = guild.get_role(config["verified_role"] or 0)
    everyone = guild.default_role
    verification_locked = verified is not None and any(
        category.overwrites_for(everyone).view_channel is False
        and category.overwrites_for(verified).view_channel is True
        for category in guild.categories
    )
    audience_view = False if verification_locked else None
    if stage:
        overwrites = {everyone: discord.PermissionOverwrite(view_channel=audience_view)}
        if verification_locked:
            overwrites[verified] = discord.PermissionOverwrite(view_channel=True)
        mod_permissions = {
            key: True for key in ("manage_channels", "mute_members", "move_members")
            if getattr(guild.me.guild_permissions, key)
        }
        for role in staff_roles_of(guild):
            if role != everyone:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, connect=True, speak=True, **mod_permissions,
                )
        overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, connect=True)
        suspended = guild.get_role(config["suspended_role"] or 0)
        if suspended:
            overwrites[suspended] = discord.PermissionOverwrite(connect=False, speak=False)
        return overwrites

    overwrites = {everyone: discord.PermissionOverwrite(
        view_channel=audience_view, send_messages=discussion, create_public_threads=False,
        create_private_threads=False, send_messages_in_threads=False,
    )}
    if verification_locked:
        overwrites[verified] = discord.PermissionOverwrite(view_channel=True)
    for role in staff_roles_of(guild):
        if role != everyone:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True)
    overwrites[guild.me] = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
    )
    if discussion:
        suspended = guild.get_role(config["suspended_role"] or 0)
        if suspended:
            overwrites[suspended] = discord.PermissionOverwrite(send_messages=False, send_messages_in_threads=False)
    return overwrites


async def build_preseason(guild):
    category = await saved_league_channel(guild, "preseason_category", discord.CategoryChannel)
    if category is None:
        category = discord.utils.get(guild.categories, name=PRESEASON_CATEGORY)
    if category is None:
        category = discord.utils.get(guild.categories, name="PRESEASON")
    if category is None:
        category = await guild.create_category(
            PRESEASON_CATEGORY, overwrites=league_channel_overwrites(guild), reason="PTW preseason setup",
        )
    elif category.name != PRESEASON_CATEGORY:
        category = await category.edit(name=PRESEASON_CATEGORY, reason="PTW preseason layout")
    sset(guild.id, "preseason_category", category.id)

    community = next((c for c in guild.categories if c.name.upper().endswith("COMMUNITY")), None)
    operations = next((c for c in guild.categories if c.name.upper().endswith("LEAGUE OPERATIONS")), None)
    if community and operations:
        await category.move(after=community, reason="PTW preseason category placement")
    elif operations:
        await category.move(before=operations, reason="PTW preseason category placement")
    channels = []
    for name, topic in PRESEASON_TEXT.items():
        channel = await saved_league_channel(guild, name, discord.TextChannel)
        if channel is None:
            channel = discord.utils.get(category.text_channels, name=name)
        display_name = f"{PRESEASON_ICONS[name]}・{name}"
        if channel is None:
            channel = discord.utils.get(category.text_channels, name=display_name)
        discussion = name == PRESEASON_DISCUSSION
        if channel is None and discussion:
            channel = await saved_league_channel(guild, "preseason-schedule", discord.TextChannel)
            if channel is None:
                channel = discord.utils.get(category.text_channels, name="preseason-schedule")
        if channel is None:
            channel = await guild.create_text_channel(
                display_name, category=category, topic=topic, overwrites=league_channel_overwrites(guild, discussion=discussion),
                reason="PTW preseason setup",
            )
        elif discussion:
            everyone = guild.default_role
            overwrites = channel.overwrites
            audience = channel.overwrites_for(everyone)
            audience.send_messages = True
            overwrites[everyone] = audience
            suspended = guild.get_role(cfg(guild.id)["suspended_role"] or 0)
            if suspended:
                restriction = channel.overwrites_for(suspended)
                restriction.send_messages = False
                restriction.send_messages_in_threads = False
                overwrites[suspended] = restriction
            if channel.name != display_name or channel.topic != topic or overwrites != channel.overwrites:
                channel = await channel.edit(
                    name=display_name, topic=topic, overwrites=overwrites, reason="PTW preseason schedule discussion",
                )
        elif channel.topic != topic or channel.name != display_name:
            channel = await channel.edit(name=display_name, topic=topic, reason="PTW preseason layout")
        sset(guild.id, name, channel.id)
        channels.append(channel)
        await channel.move(**({"after": channels[-2]} if len(channels) > 1 else {"beginning": True}), category=category, reason="PTW preseason channel order")

    stage = await saved_league_channel(guild, "preseason_stage", discord.StageChannel)
    if stage is None:
        stage = discord.utils.get(category.stage_channels, name=PRESEASON_STAGE)
    if stage is None:
        stage = discord.utils.get(category.stage_channels, name="Preseason Stage") or discord.utils.get(category.stage_channels, name="🎙️ Preseason Stage")
    if stage is None and "COMMUNITY" in guild.features:
        stage = await guild.create_stage_channel(
            PRESEASON_STAGE, category=category, overwrites=league_channel_overwrites(guild, stage=True),
            reason="PTW preseason setup",
        )
    elif stage is not None and stage.name != PRESEASON_STAGE:
        stage = await stage.edit(name=PRESEASON_STAGE, reason="PTW preseason layout")
    if stage is not None:
        sset(guild.id, "preseason_stage", stage.id)
    return channels, stage


def load_preseason_bracket(guild_id, season=None):
    if season is None:
        season = cfg(guild_id)["season"]
    stored = sget_text(guild_id, f"preseason_bracket_{season}")
    return season, json.loads(stored) if stored else None


def save_preseason_bracket(guild_id, season, bracket):
    sset_text(guild_id, f"preseason_bracket_{season}", json.dumps(bracket))


def preseason_roster_ids(guild_id, seeds):
    team_ids = [team_id for team_id, _ in seeds]
    placeholders = ",".join("?" for _ in team_ids)
    return [row["user_id"] for row in q(
        f"SELECT DISTINCT user_id FROM members WHERE guild_id=? AND crew_id IN ({placeholders}) ORDER BY user_id",
        guild_id, *team_ids,
    )]


def preseason_matches(bracket):
    ids = [team_id for team_id, _ in bracket["seeds"]]
    matches = {}
    winners = {}

    def add(name, home, away):
        score = bracket["scores"].get(name)
        matches[name] = (home, away, score)
        winners[name] = (home if score[0] > score[1] else away) if score is not None else None

    add("Quarterfinal 1", ids[2], ids[5])
    add("Quarterfinal 2", ids[3], ids[4])
    add("Semifinal 1", ids[0], winners["Quarterfinal 2"])
    add("Semifinal 2", ids[1], winners["Quarterfinal 1"])
    add("Final", winners["Semifinal 1"], winners["Semifinal 2"])
    return matches, winners["Final"]


def preseason_bracket_embed(season, bracket):
    matches, champion = preseason_matches(bracket)
    teams = {
        team_id: f"#{seed} {discord.utils.escape_markdown(label)}"
        for seed, (team_id, label) in enumerate(bracket["seeds"], 1)
    }
    e = embed(
        f"Season {season} Preseason Bracket",
        "Six teams seeded from the PTW power rankings across all divisions. "
        "Seeds #1 and #2 have a first-round bye.",
    )
    waiting = {
        "Semifinal 1": ("", "Winner of Quarterfinal 2"),
        "Semifinal 2": ("", "Winner of Quarterfinal 1"),
        "Final": ("Winner of Semifinal 1", "Winner of Semifinal 2"),
    }
    for name, (home, away, score) in matches.items():
        home_placeholder, away_placeholder = waiting.get(name, ("", ""))
        home_label = teams.get(home, home_placeholder)
        away_label = teams.get(away, away_placeholder)
        result = f"**{home_label}** · {score[0]}–{score[1]} · **{away_label}**" if score is not None else (
            f"**{home_label}** vs **{away_label}**"
        )
        e.add_field(name=name, value=result, inline=False)
    if champion is not None:
        e.add_field(name="Preseason Champion", value=f"🏆 **{teams[champion]}**", inline=False)
    e.set_footer(text="Bracket updates when staff post results with /preseason score")
    return e


async def publish_preseason_bracket(guild, channel):
    async with preseason_bracket_locks.setdefault(guild.id, asyncio.Lock()):
        season, state = load_preseason_bracket(guild.id)
        if state is None:
            return None
        key = f"preseason_bracket_message_{season}"
        message_id = sget(guild.id, key)
        bracket_embed = preseason_bracket_embed(season, state)
        if message_id:
            try:
                message = await channel.fetch_message(message_id)
            except discord.HTTPException:
                pass
            else:
                return await message.edit(embed=bracket_embed)
        message = await channel.send(embed=bracket_embed, allowed_mentions=discord.AllowedMentions.none())
        sset(guild.id, key, message.id)
        return message


@preseason.command(name="start", description="Create the preseason channels and seed a six-team bracket")
async def preseason_start(interaction: discord.Interaction):
    guild = interaction.guild
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        return await deny(interaction, "I need **Manage Channels** to set up preseason.")
    if guild.id in preseason_setup_active:
        return await deny(interaction, "Preseason setup is already running.")
    preseason_setup_active.add(guild.id)
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channels, stage = await build_preseason(guild)
            season, bracket = load_preseason_bracket(guild.id)
            if bracket is None:
                ranked = overall_ranking(guild.id)
                if len(ranked) >= 6:
                    bracket = {
                        "seeds": [[team["id"], crew_label(team)] for team, _, _, _ in ranked[:6]],
                        "scores": {},
                    }
                    if season == 1:
                        bracket["finalist_user_ids"] = preseason_roster_ids(guild.id, bracket["seeds"])
                    save_preseason_bracket(guild.id, season, bracket)
            bracket_message = None
            if bracket is not None:
                bracket_channel = channels[list(PRESEASON_TEXT).index(PRESEASON_BRACKET)]
                bracket_message = await publish_preseason_bracket(guild, bracket_channel)
        except discord.HTTPException as error:
            print(f"Preseason setup error in guild {guild.id}: {error}")
            return await interaction.followup.send(
                "Preseason setup could not finish. Check my channel permissions, then run "
                "/preseason start again to finish the channels or refresh the bracket.", ephemeral=True,
            )
        links = [channel.mention for channel in channels]
        if stage is not None:
            links.append(stage.mention)
        lines = [
            *links,
            "",
            "Use `/preseason schedule` for official matchups. Members can coordinate in schedule talk.",
            "Use `/preseason score` and `/preseason announce` for official updates.",
            "Regular transactions and score reporting keep their current settings.",
        ]
        if stage is None:
            lines.append("Enable Community in Server Settings and rerun this command to add the Stage.")
        if bracket is None:
            lines.append(f"The channels are ready. The bracket needs six teams, and the rankings currently have {len(ranked)}.")
            bracket_channel = channels[list(PRESEASON_TEXT).index(PRESEASON_BRACKET)]
            await bracket_channel.send(embed=embed("🏆 Preseason bracket pending", f"{len(ranked)}/6 registered teams available. Register six teams and rerun /preseason start."), allowed_mentions=discord.AllowedMentions.none())
        elif bracket_message is not None:
            lines.append(f"[Open the six-team bracket]({bracket_message.jump_url})")
        await interaction.followup.send(embed=embed("🏀 PTW Preseason is ready", "\n".join(lines)), ephemeral=True)
    finally:
        preseason_setup_active.discard(guild.id)


async def post_preseason(interaction, channel_name, announcement, teams=()):
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True)
    try:
        channel = await saved_league_channel(guild, channel_name, discord.TextChannel)
        if channel is None:
            return await interaction.followup.send("Run /preseason start first.", ephemeral=True)
        roles, users = [], []
        for team in teams:
            role = guild.get_role(team["role_id"]) if team["role_id"] else None
            if role and not role.is_default() and (role.mentionable or channel.permissions_for(guild.me).mention_everyone):
                roles.append(role)
            else:
                users.extend(discord.Object(id=p["user_id"]) for p in roster(team["id"]))
        content = " ".join([r.mention for r in roles] + [f"<@{u.id}>" for u in users])
        if len(content) > 2000:
            return await interaction.followup.send("Too many roster mentions; enable team role mentions for the bot.", ephemeral=True)
        await channel.send(content=content or None, embed=announcement, allowed_mentions=discord.AllowedMentions(everyone=False, roles=roles, users=users, replied_user=False))
    except discord.HTTPException as error:
        print(f"Preseason posting error in guild {guild.id}: {error}")
        return await interaction.followup.send(
            f"I couldn't post in #{channel_name}. Check View Channel, Send Messages and Embed Links.",
            ephemeral=True,
        )
    await interaction.followup.send(f"Posted in {channel.mention}.", ephemeral=True)


def preseason_teams(interaction, home, away):
    teams = (crew_by_name(interaction.guild_id, home), crew_by_name(interaction.guild_id, away))
    if not all(teams) or teams[0]["id"] == teams[1]["id"]:
        return None
    return teams


@preseason.command(name="schedule", description="Post an official matchup in scheduled-games")
@app_commands.autocomplete(home=crew_autocomplete, away=crew_autocomplete)
@app_commands.describe(when="Tip-off time, including the time zone")
async def preseason_schedule(
    interaction: discord.Interaction, home: str, away: str, when: app_commands.Range[str, 1, 150],
):
    teams = preseason_teams(interaction, home, away)
    if teams is None:
        return await deny(interaction, "Choose two different PTW teams.")
    announcement = embed(
        "📅 PTW | PRESEASON GAME DAY", "An official preseason matchup has been scheduled.",
    )
    announcement.add_field(name="HOME", value=crew_label(teams[0]), inline=True)
    announcement.add_field(name="AWAY", value=crew_label(teams[1]), inline=True)
    announcement.add_field(name="TIP-OFF", value=when, inline=False)
    announcement.set_footer(text="PTW • Preseason | Coordinate in schedule talk")
    announcement.timestamp = discord.utils.utcnow()
    await post_preseason(interaction, "scheduled-games", announcement, teams)


@preseason.command(name="score", description="Post a preseason result")
@app_commands.autocomplete(home=crew_autocomplete, away=crew_autocomplete)
async def preseason_score(
    interaction: discord.Interaction, home: str, away: str,
    home_score: app_commands.Range[int, 0, 999], away_score: app_commands.Range[int, 0, 999],
):
    teams = preseason_teams(interaction, home, away)
    if teams is None:
        return await deny(interaction, "Choose two different PTW teams.")
    guild = interaction.guild
    season, bracket = load_preseason_bracket(guild.id)
    updated = False
    if bracket is not None:
        matches, _ = preseason_matches(bracket)
        submitted_home, submitted_away = (team["id"] for team in teams)
        for match, (bracket_home, bracket_away, score) in matches.items():
            if {bracket_home, bracket_away} != {submitted_home, submitted_away}:
                continue
            if score is not None:
                return await deny(interaction, f"{match} already has a recorded bracket result.")
            if home_score == away_score:
                return await deny(interaction, "A bracket game needs a winner.")
            bracket["scores"][match] = (
                [home_score, away_score] if submitted_home == bracket_home else [away_score, home_score]
            )
            save_preseason_bracket(guild.id, season, bracket)
            updated = True
            break
    announcement = embed(
        "🏀 PTW | FINAL SCORE", "Official preseason game result",
        COLOR_GOOD,
    )
    announcement.add_field(name=crew_label(teams[0]), value=f"**{home_score}**", inline=True)
    announcement.add_field(name=crew_label(teams[1]), value=f"**{away_score}**", inline=True)
    announcement.add_field(name="RESULT", value=crew_label(teams[0] if home_score > away_score else teams[1]) + " wins" if home_score != away_score else "Draw", inline=False)
    announcement.set_footer(text="PTW • Preseason | Official results")
    announcement.timestamp = discord.utils.utcnow()
    await post_preseason(interaction, "preseason-scores", announcement, teams)
    if updated:
        try:
            channel = await saved_league_channel(guild, PRESEASON_BRACKET, discord.TextChannel)
            if channel is not None:
                await publish_preseason_bracket(guild, channel)
                return
        except discord.HTTPException as error:
            print(f"Preseason bracket refresh error in guild {guild.id}: {error}")
        await interaction.followup.send(
            "Bracket result saved. Run /preseason start to refresh the bracket post.", ephemeral=True,
        )


@preseason.command(name="announce", description="Post an update in the preseason announcements channel")
async def preseason_announce(interaction: discord.Interaction, message: app_commands.Range[str, 1, 2000]):
    await post_preseason(interaction, "preseason-announcements", embed("📢 Preseason Update", message))


@preseason_finalist.command(name="award", description="Give the Season 1 playoff finalist role to the seeded team rosters")
async def preseason_finalist_award(interaction: discord.Interaction):
    guild = interaction.guild
    if not guild.me or not guild.me.guild_permissions.manage_roles:
        return await deny(interaction, "I need **Manage Roles** to award the finalist role.")
    if guild.id in preseason_award_active:
        return await deny(interaction, "The Season 1 award is already running.")
    season, bracket = load_preseason_bracket(guild.id, season=1)
    if not bracket or not bracket.get("seeds"):
        return await deny(interaction, "I couldn't find a saved Season 1 preseason bracket.")
    recipients = bracket.get("finalist_user_ids")
    if recipients is None:
        recipients = preseason_roster_ids(guild.id, bracket["seeds"])
        if recipients:
            bracket["finalist_user_ids"] = recipients
            save_preseason_bracket(guild.id, season, bracket)
    if not recipients:
        return await deny(interaction, "I found no roster members for the Season 1 preseason bracket.")

    preseason_award_active.add(guild.id)
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        role_key = "preseason_finalist_role_1"
        role = guild.get_role(sget(guild.id, role_key) or 0)
        if role is None:
            role = discord.utils.get(guild.roles, name=PRESEASON_FINALIST_ROLE)
        if role is None:
            try:
                role = await guild.create_role(name=PRESEASON_FINALIST_ROLE, permissions=discord.Permissions.none(),
                                               reason="PTW Season 1 preseason playoff finalists")
            except discord.HTTPException as exc:
                logging.getLogger("ptw.playoffs").warning("Could not create finalist role in guild %s: HTTP %s",
                                                         guild.id, exc.status)
                return await interaction.followup.send("I couldn't create the finalist role. Check Manage Roles and try again.",
                                                       ephemeral=True)
        if role.permissions.value or not role.is_assignable():
            return await interaction.followup.send(
                f"Keep **{role.name}** below my highest role and leave its server permissions empty.", ephemeral=True,
            )
        sset(guild.id, role_key, role.id)

        awarded = already_had_role = unavailable = failed = 0
        for user_id in recipients:
            try:
                member = guild.get_member(user_id) or await guild.fetch_member(user_id)
            except discord.NotFound:
                unavailable += 1
                continue
            except discord.HTTPException as exc:
                logging.getLogger("ptw.playoffs").warning("Finalist member lookup failed for %s: HTTP %s", user_id, exc.status)
                failed += 1
                continue
            if member.bot:
                unavailable += 1
            elif member.get_role(role.id):
                already_had_role += 1
            else:
                try:
                    await member.add_roles(role, reason="PTW Season 1 preseason playoff finalist")
                    awarded += 1
                except discord.HTTPException as exc:
                    logging.getLogger("ptw.playoffs").warning("Finalist role assignment failed for %s: HTTP %s",
                                                             user_id, exc.status)
                    failed += 1
        summary = (f"🏆 **{role.name}** • {len(bracket['seeds'])} seeded teams\n"
                   f"Awarded: **{awarded}** • Already had it: **{already_had_role}**\n"
                   f"Left the server or bot accounts: **{unavailable}** • Failed: **{failed}**")
        if failed:
            summary += "\nRun this command again to retry failed assignments."
        await interaction.followup.send(summary, ephemeral=True)
    finally:
        preseason_award_active.discard(guild.id)


bot.tree.add_command(preseason)


# ----------------------------- Content Creators -----------------------------

CREATOR_CATEGORY = "🎬 ┃ CONTENT CREATORS"
CREATOR_CHANNELS = (
    ("📢・creator-announcements", "Official PTW creator updates, events and collaboration opportunities.", False),
    ("📚・creator-resources", "PTW branding, recording guides and creator resources from staff.", False),
    ("🎥・creator-showcase", "Share PTW game clips, highlights, streams and videos.", True),
    ("💬・creator-chat", "Discuss content ideas, find collaborators and coordinate recordings.", True),
)
content = app_commands.guild_only(GatedGroup(name="content", description="PTW content creator tools"))
content_setup_active: set[int] = set()


async def build_creator_channels(guild, creator):
    if creator.is_default() or creator.managed or creator.guild.id != guild.id:
        raise ValueError("Select the existing Content Creator role, not @everyone or a managed role.")

    def creator_overwrites(discussion=False):
        return {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            creator: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=discussion, attach_files=discussion, embed_links=discussion, create_public_threads=False, create_private_threads=False, send_messages_in_threads=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, manage_channels=True, manage_messages=True, embed_links=True, attach_files=True),
        }

    category = await saved_league_channel(guild, "content_creators_category", discord.CategoryChannel)
    if category is None:
        category = discord.utils.get(guild.categories, name=CREATOR_CATEGORY)
    if category is None:
        category = await guild.create_category(
            CREATOR_CATEGORY,
            overwrites=creator_overwrites(),
            reason="PTW content creator setup",
        )
    await category.edit(overwrites=creator_overwrites(), reason="Restrict to Content Creator role")
    sset(guild.id, "content_creators_category", category.id)

    operations = next(
        (item for item in guild.categories if item.name.upper().endswith("LEAGUE OPERATIONS")), None,
    )
    if operations is not None:
        ordered = guild.categories
        following = discord.utils.find(lambda pair: pair[0].id == operations.id, zip(ordered, ordered[1:]))
        if following is None or following[1].id != category.id:
            await category.move(after=operations, reason="PTW content creator category placement")

    posts = []
    for name, topic, discussion in CREATOR_CHANNELS:
        plain_name = name.split("・", 1)[1]
        key = f"content_{plain_name}"
        channel = await saved_league_channel(guild, key, discord.TextChannel)
        if channel is None:
            channel = next((item for item in category.text_channels if item.name in {name, plain_name}), None)
        overwrites = creator_overwrites(discussion)
        if channel is None:
            channel = await guild.create_text_channel(
                name, category=category, topic=topic, overwrites=overwrites, reason="PTW content creator setup",
            )
        else:
            await channel.edit(overwrites=overwrites, reason="Restrict to Content Creator role")
        sset(guild.id, key, channel.id)
        posts.append(channel)
    return posts


@content.command(name="setup", description="Create the PTW Content Creators category and channels")
@app_commands.describe(creator_role="Select your existing Content Creator role")
async def content_setup(interaction: discord.Interaction, creator_role: discord.Role):
    guild = interaction.guild
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        return await deny(interaction, "I need **Manage Channels** to set up the creator channels.")
    if guild.id in content_setup_active:
        return await deny(interaction, "Content Creator setup is already running.")
    content_setup_active.add(guild.id)
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channels = await build_creator_channels(guild, creator_role)
        except ValueError as error:
            return await interaction.followup.send(str(error), ephemeral=True)
        except discord.HTTPException as error:
            print(f"Content Creator setup error in guild {guild.id}: {error}")
            return await interaction.followup.send(
                "I couldn't finish setting up the creator channels. Check my channel permissions "
                "and rerun /content setup to finish the remaining channels.",
                ephemeral=True,
            )
        lines = (
            f"**Read-only creator channels**\n{channels[0].mention} • {channels[1].mention}\n\n"
            f"**Creator discussion**\n{channels[2].mention} • {channels[3].mention}"
        )
        await interaction.followup.send(embed=embed("🎬 PTW Content Creators", lines), ephemeral=True)
    finally:
        content_setup_active.discard(guild.id)


bot.tree.add_command(content)


# -------------------------- Playoff crew setup ---------------------------

PLAYOFF_CREW_CATEGORY = "🏀 ┃ PRESEASON PLAYOFFS CREW"
playoff_crew_setup_active: set[int] = set()


async def build_playoff_crew(guild, kind):
    emoji, label, applications_name, chat_name = PLAYOFF_CREWS[kind]
    reason = f"PTW playoff {kind} setup"
    role = playoff_crew_role(guild, kind)
    if role is None:
        role = await guild.create_role(name=f"PTW Playoff {label}", permissions=discord.Permissions.none(), reason=reason)
        sset(guild.id, f"playoff_{kind}_role", role.id)
    if role.permissions.value or not role.is_assignable():
        raise ValueError(f"Keep the {role.name} role below my highest role and leave its server permissions empty.")

    category = await saved_league_channel(guild, "playoff_crew_category", discord.CategoryChannel)
    if category is None:
        category = await guild.create_category(PLAYOFF_CREW_CATEGORY, overwrites=league_channel_overwrites(guild),
                                               reason=reason)
        sset(guild.id, "playoff_crew_category", category.id)

    application_perms = league_channel_overwrites(guild)
    crew_perms = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                              embed_links=True),
    }
    for staff_role in staff_roles_of(guild):
        if not staff_role.is_default() and staff_role != role:
            crew_perms[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                                read_message_history=True)

    channels = []
    for suffix, name, topic, overwrites in (
        ("applications", applications_name, f"Apply to be a PTW playoff {kind}.", application_perms),
        ("chat", chat_name, f"Private PTW playoff {kind} coordination.", crew_perms),
    ):
        key = f"playoff_{kind}_{suffix}"
        channel = await saved_league_channel(guild, key, discord.TextChannel)
        if channel is None:
            channel = await guild.create_text_channel(name, category=category, topic=topic, overwrites=overwrites,
                                                      reason=reason)
            sset(guild.id, key, channel.id)
        elif channel.overwrites != overwrites:
            channel = await channel.edit(overwrites=overwrites, reason=reason)
        channels.append(channel)

    applications, chat = channels
    panel_key = f"playoff_{kind}_apply_panel"
    panel_id = sget(guild.id, panel_key)
    panel = None
    if panel_id:
        try:
            panel = await applications.fetch_message(panel_id)
        except discord.NotFound:
            pass
    if panel is None:
        panel = await applications.send(
            embed=embed(f"{emoji} Playoff {label} Applications",
                        f"Want to {('referee' if kind == 'referee' else 'stream')} PTW preseason playoff games? "
                        "Click **Apply** to open a private application for staff to review."),
            view=buttons(("Apply", f"cw:panel:{kind}", discord.ButtonStyle.primary)),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        sset(guild.id, panel_key, panel.id)
    return applications, chat, role


async def setup_playoff_crew(interaction, kind):
    guild = interaction.guild
    if not guild.me or not (guild.me.guild_permissions.manage_channels and guild.me.guild_permissions.manage_roles):
        return await deny(interaction, "I need **Manage Channels** and **Manage Roles** to set up the playoff crew.")
    if guild.id in playoff_crew_setup_active:
        return await deny(interaction, "Playoff crew setup is already running.")
    playoff_crew_setup_active.add(guild.id)
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            applications, chat, role = await build_playoff_crew(guild, kind)
        except ValueError as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)
        except discord.HTTPException as exc:
            logging.getLogger("ptw.playoffs").warning("Could not finish %s setup in guild %s: HTTP %s",
                                                     kind, guild.id, exc.status)
            return await interaction.followup.send(
                f"I couldn't finish setup. Check my channel and role permissions, then run /{kind} again.", ephemeral=True,
            )
        await interaction.followup.send(
            f"✅ **{role.name}** is set up.\nApplications: {applications.mention}\nPrivate crew chat: {chat.mention}\n"
            "Use **Approve Application** inside an application ticket to give the applicant their role.",
            ephemeral=True,
        )
    finally:
        playoff_crew_setup_active.discard(guild.id)


@bot.tree.command(name="referee", description="Set up playoff referee applications and private crew chat")
@app_commands.guild_only()
async def referee_cmd(interaction: discord.Interaction):
    await setup_playoff_crew(interaction, "referee")


@bot.tree.command(name="streamer", description="Set up playoff streamer applications and private crew chat")
@app_commands.guild_only()
async def streamer_cmd(interaction: discord.Interaction):
    await setup_playoff_crew(interaction, "streamer")




async def after_war_final(guild: discord.Guild, war_id: int):
    """Call whenever a war's result becomes final. Moves playoff brackets forward."""
    w = q1("SELECT * FROM wars WHERE id=?", war_id)
    if not w or not w["playoff_match"] or w["status"] != "confirmed":
        return
    m = q1("SELECT * FROM playoff_matches WHERE id=?", w["playoff_match"])
    p = q1("SELECT * FROM playoffs WHERE id=?", m["playoff_id"]) if m else None
    if not p or p["status"] != "active" or m["winner"]:
        return
    winner = w["crew_a"] if w["score_a"] > w["score_b"] else w["crew_b"]
    run("UPDATE playoff_matches SET winner=? WHERE id=?", winner, m["id"])
    ms = q("SELECT * FROM playoff_matches WHERE playoff_id=? AND round=? ORDER BY slot", p["id"], m["round"])
    if all(x["winner"] for x in ms):
        if len(ms) == 1:  # that was the final
            run("UPDATE playoffs SET status='done', champion=? WHERE id=?", winner, p["id"])
            champ = crew_by_id(winner)
            e = embed(f"👑 {crew_label(champ)} are the {p['name']} CHAMPIONS! 👑",
                      f"Congratulations to **{crew_label(champ)}**! 🏆🎉", discord.Color.from_rgb(242, 201, 76))
            await post(guild, "announcements", e, content=f"<@&{champ['role_id']}>" if champ and champ["role_id"] else None)
            await log(guild, "results_ch", e)
        else:
            next_round = m["round"] + 1
            teams_left = p["size"] // (2 ** m["round"])
            for i in range(0, len(ms), 2):
                x, y = ms[i], ms[i + 1]
                sa_ = x["seed_a"] if x["winner"] == x["crew_a"] else x["seed_b"]
                sb_ = y["seed_a"] if y["winner"] == y["crew_a"] else y["seed_b"]
                mid = run("INSERT INTO playoff_matches (playoff_id, round, slot, crew_a, crew_b, seed_a, seed_b) VALUES (?,?,?,?,?,?,?)",
                          p["id"], next_round, i // 2, x["winner"], y["winner"], sa_, sb_)
                await create_playoff_war(guild, p, q1("SELECT * FROM playoff_matches WHERE id=?", mid), round_name(teams_left))
    await refresh_bracket(guild, p)


# ==========================================================================
#  WARNINGS
# ==========================================================================

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER, reason TEXT,
        mod_id INTEGER, created_at INTEGER, active INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS xp (
        guild_id INTEGER, user_id INTEGER, xp INTEGER DEFAULT 0, level INTEGER DEFAULT 0, last_at INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS activity_checks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, channel_id INTEGER, message_id INTEGER,
        ends_at INTEGER, host_id INTEGER, ended INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS activity_responses (check_id INTEGER, user_id INTEGER, PRIMARY KEY (check_id, user_id));
    """
)
db.commit()

WARN_LIMIT = 3
WARN_SUSPENSION = 3 * 86400  # 3 days


def active_warnings(guild_id, user_id):
    return q("SELECT * FROM warnings WHERE guild_id=? AND user_id=? AND active=1 ORDER BY created_at", guild_id, user_id)


async def auto_suspend(guild: discord.Guild, member: discord.Member, seconds: int, reason: str):
    await apply_suspension(guild, member, "warnings", None, reason, bot.user)


@bot.tree.command(name="warn", description="Warn a player (staff only). 3 warnings = automatic 3 day suspension")
@staff_check()
async def warn_cmd(interaction: discord.Interaction, player: discord.Member, reason: app_commands.Range[str, 3, 300]):
    g = interaction.guild
    if player.bot:
        return await interaction.response.send_message("You can't warn a bot.", ephemeral=True)
    wid = run("INSERT INTO warnings (guild_id, user_id, reason, mod_id, created_at) VALUES (?,?,?,?,?)",
              g.id, player.id, reason, interaction.user.id, now())
    count = len(active_warnings(g.id, player.id))
    e = embed(f"⚠️ Warning {count}/{WARN_LIMIT}", f"**Player:** {player.mention}\n**Reason:** {reason}\n"
                                                  f"**Warning ID:** `{wid}`\n**By:** {interaction.user.mention}", COLOR_BAD)
    await command_reply(interaction, embed=e)
    await modlog(g, e)
    try:
        await player.send(embed=embed(f"⚠️ You were warned in {g.name} ({count}/{WARN_LIMIT})",
                                      f"**Reason:** {reason}\n\nAt {WARN_LIMIT} warnings you're automatically suspended for 3 days.",
                                      COLOR_BAD))
    except discord.HTTPException:
        pass
    if count >= WARN_LIMIT:
        run("UPDATE warnings SET active=0 WHERE guild_id=? AND user_id=? AND active=1", g.id, player.id)
        await auto_suspend(g, player, WARN_SUSPENSION, f"Reached {WARN_LIMIT} warnings (latest: {reason})")
        await command_followup(interaction, f"🚫 {player.mention} hit {WARN_LIMIT} warnings and was suspended for 3 days. "
                                        f"Their warnings were reset.")


@bot.tree.command(name="warnings", description="See a player's warnings")
async def warnings_cmd(interaction: discord.Interaction, player: Optional[discord.Member] = None):
    player = player or interaction.user
    if player.id != interaction.user.id and not is_staff(interaction.user):
        return await interaction.response.send_message("You can only see your own warnings.", ephemeral=True)
    rows = active_warnings(interaction.guild_id, player.id)
    lines = [f"`{r['id']}` <t:{r['created_at']}:d> — {r['reason'][:100]} (by <@{r['mod_id']}>)" for r in rows]
    await interaction.response.send_message(embed=embed(f"⚠️ {player.display_name} — {len(rows)}/{WARN_LIMIT} warnings",
                                                        "\n".join(lines) or "No warnings. 😇"), ephemeral=True)


@bot.tree.command(name="unwarn", description="Remove a warning by its ID (staff only)")
@staff_check()
async def unwarn_cmd(interaction: discord.Interaction, warning_id: int):
    r = q1("SELECT * FROM warnings WHERE id=? AND guild_id=? AND active=1", warning_id, interaction.guild_id)
    if not r:
        return await interaction.response.send_message("No active warning with that ID.", ephemeral=True)
    run("UPDATE warnings SET active=0 WHERE id=?", warning_id)
    e = embed("✅ Warning Removed", f"Warning `{warning_id}` removed from <@{r['user_id']}> by {interaction.user.mention}.",
              COLOR_GOOD)
    await command_reply(interaction, embed=e)
    await modlog(interaction.guild, e)


# ==========================================================================
#  LEVELS
# ==========================================================================

LEVEL_ROLES = (5, 10, 20, 30, 50)


def xp_needed(level):
    """XP to go from this level to the next."""
    return 5 * level * level + 50 * level + 100


def level_from_xp(total):
    level = 0
    while total >= xp_needed(level):
        total -= xp_needed(level)
        level += 1
    return level, total


async def give_level_roles(member: discord.Member, level: int):
    earned = [n for n in LEVEL_ROLES if level >= n]
    if not earned:
        return
    top = max(earned)
    guild = member.guild
    for n in LEVEL_ROLES:
        role = discord.utils.get(guild.roles, name=f"🏅 Level {n}")
        if n == top:
            if not role:
                try:
                    role = await guild.create_role(name=f"🏅 Level {n}", color=discord.Color.from_rgb(255, 212, 59),
                                                   reason="Level role")
                except discord.HTTPException:
                    continue
            if role not in member.roles:
                try:
                    await member.add_roles(role, reason=f"Reached level {level}")
                except discord.HTTPException:
                    pass
        elif role and role in member.roles:
            try:
                await member.remove_roles(role, reason="Moved up a level role")
            except discord.HTTPException:
                pass


@bot.listen("on_message")
async def xp_on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    g, u = message.guild.id, message.author.id
    row = q1("SELECT * FROM xp WHERE guild_id=? AND user_id=?", g, u)
    if row and now() - row["last_at"] < 60:  # one reward per minute, so spam doesn't help
        return
    total = (row["xp"] if row else 0) + random.randint(15, 25)
    old_level = row["level"] if row else 0
    level, _ = level_from_xp(total)
    run("INSERT OR REPLACE INTO xp (guild_id, user_id, xp, level, last_at) VALUES (?,?,?,?,?)", g, u, total, level, now())
    if level > old_level:
        try:
            await message.channel.send(embed=embed("⬆️ Level Up!", f"{message.author.mention} reached **Level {level}**! 🎉",
                                                   discord.Color.from_rgb(255, 212, 59)), delete_after=30)
        except discord.HTTPException:
            pass
        await give_level_roles(message.author, level)


@bot.tree.command(name="rank", description="See your level and XP")
async def rank_cmd(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    row = q1("SELECT * FROM xp WHERE guild_id=? AND user_id=?", interaction.guild_id, member.id)
    total = row["xp"] if row else 0
    level, into = level_from_xp(total)
    need = xp_needed(level)
    place = q1("SELECT COUNT(*) AS n FROM xp WHERE guild_id=? AND xp > ?", interaction.guild_id, total)["n"] + 1
    filled = int(10 * into / need)
    e = embed(f"🏅 {member.display_name}", f"**Level {level}** • Rank **#{place}**\n"
                                           f"{'🟨' * filled}{'⬛' * (10 - filled)} {into}/{need} XP\nTotal XP: {total}",
              discord.Color.from_rgb(255, 212, 59))
    e.set_thumbnail(url=member.display_avatar.url)
    await command_reply(interaction, embed=e)


@bot.tree.command(name="levels", description="Top 10 most active members")
async def levels_cmd(interaction: discord.Interaction):
    rows = q("SELECT * FROM xp WHERE guild_id=? ORDER BY xp DESC LIMIT 10", interaction.guild_id)
    lines = [f"{['🥇', '🥈', '🥉'][i] if i < 3 else f'`{i + 1}.`'} <@{r['user_id']}> — Level **{r['level']}** ({r['xp']} XP)"
             for i, r in enumerate(rows)]
    await command_reply(interaction, embed=embed("🏅 Level Leaderboard", "\n".join(lines) or "Nobody has XP yet.",
                                                        discord.Color.from_rgb(255, 212, 59)))


# ==========================================================================
#  ACTIVITY CHECKS
# ==========================================================================

@bot.tree.command(name="activitycheck", description="Start an activity check for everyone on a team (staff only)")
@app_commands.choices(length=[app_commands.Choice(name=f"{h} hours", value=h) for h in (12, 24, 48, 72)])
@staff_check()
async def activitycheck_cmd(interaction: discord.Interaction, length: app_commands.Choice[int]):
    g = interaction.guild
    ch = chan(g, "announcements") or interaction.channel
    ends = now() + length.value * 3600
    cid = run("INSERT INTO activity_checks (guild_id, channel_id, ends_at, host_id) VALUES (?,?,?,?)",
              g.id, ch.id, ends, interaction.user.id)
    e = embed("📋 Activity Check", f"Everyone on a team, click **✅ I'm Active** before <t:{ends}:R>.\n\n"
                                  f"Team Owners get a list of anyone who doesn't respond.\n\n**Responses:** 0",
              discord.Color.from_rgb(77, 163, 255))
    player_role = cfg(g.id)["player_role"]
    msg = await ch.send(content=f"<@&{player_role}>" if player_role else None, embed=e,
                        view=buttons(("✅ I'm Active", f"cw:act:in:{cid}", discord.ButtonStyle.success)))
    run("UPDATE activity_checks SET message_id=? WHERE id=?", msg.id, cid)
    await interaction.response.send_message(f"Activity check posted in {ch.mention}.", ephemeral=True)


async def on_activity(interaction: discord.Interaction, parts):
    c = q1("SELECT * FROM activity_checks WHERE id=?", int(parts[3]))
    if not c or c["ended"]:
        return await deny(interaction, "This activity check is over.")
    run("INSERT OR IGNORE INTO activity_responses VALUES (?,?)", c["id"], interaction.user.id)
    n = q1("SELECT COUNT(*) AS n FROM activity_responses WHERE check_id=?", c["id"])["n"]
    e = interaction.message.embeds[0] if interaction.message.embeds else embed("📋 Activity Check")
    e.description = (e.description or "").rsplit("**Responses:**", 1)[0] + f"**Responses:** {n}"
    await interaction.response.edit_message(embed=e)
    await interaction.followup.send("✅ Marked as active!", ephemeral=True)


async def end_activity_check(c):
    run("UPDATE activity_checks SET ended=1 WHERE id=?", c["id"])
    guild = bot.get_guild(c["guild_id"])
    if not guild:
        return
    answered = {r["user_id"] for r in q("SELECT user_id FROM activity_responses WHERE check_id=?", c["id"])}
    report = []
    for crew in q("SELECT * FROM crews WHERE guild_id=? ORDER BY name", guild.id):
        missing = [p["user_id"] for p in roster(crew["id"]) if p["user_id"] not in answered]
        if not missing:
            continue
        report.append(f"**{crew_label(crew)}**: " + " ".join(f"<@{u}>" for u in missing))
        owner = next((p["user_id"] for p in roster(crew["id"]) if p["rank"] == "captain"), None)
        member = guild.get_member(owner) if owner else None
        if member:
            try:
                await member.send(embed=embed(f"📋 Activity check results for {crew_label(crew)}",
                                              "These players didn't respond:\n" + " ".join(f"<@{u}>" for u in missing)))
            except discord.HTTPException:
                pass
    e = embed("📋 Activity Check Results", f"**Responded:** {len(answered)}\n\n"
              + ("**Didn't respond:**\n" + "\n".join(report) if report else "Everyone on a team responded! 🎉"))
    await modlog(guild, e)
    ch = guild.get_channel(c["channel_id"])
    if ch:
        try:
            msg = await ch.fetch_message(c["message_id"])
            await msg.edit(embed=embed("📋 Activity Check (ended)", f"**Responses:** {len(answered)}", discord.Color.dark_grey()),
                           view=None)
        except discord.HTTPException:
            pass


# ==========================================================================
#  PLAYER CARDS (replaces the old /stats)
# ==========================================================================

async def roblox_headshot(roblox_id):
    url = f"https://thumbnails.roblox.com/v1/users/avatar-headshot?userIds={roblox_id}&size=150x150&format=Png"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as http:
            async with http.get(url) as r:
                data = (await r.json()).get("data", [])
                return data[0].get("imageUrl") if data else None
    except Exception:
        return None


async def player_card(interaction: discord.Interaction, player: discord.Member):
    await command_defer(interaction, thinking=True)
    g = interaction.guild_id
    season = cfg(g)["season"]
    w, l = player_record(g, player.id, season)
    cw_ = cl_ = 0
    for s_ in range(1, season + 1):
        a_, b_ = player_record(g, player.id, s_)
        cw_, cl_ = cw_ + a_, cl_ + b_
    m = membership(g, player.id)
    c = crew_by_id(m["crew_id"]) if m else None
    rb = q1("SELECT * FROM roblox_links WHERE guild_id=? AND user_id=?", g, player.id)
    xprow = q1("SELECT * FROM xp WHERE guild_id=? AND user_id=?", g, player.id)
    level = level_from_xp(xprow["xp"])[0] if xprow else 0
    color = discord.Color(TEAM_COLORS["Orange"])
    if c and c["role_id"]:
        role = interaction.guild.get_role(c["role_id"])
        if role and role.color.value:
            color = role.color
    pct = f"{round(100 * w / (w + l))}%" if w + l else "—"
    cpct = f"{round(100 * cw_ / (cw_ + cl_))}%" if cw_ + cl_ else "—"
    status = "🚫 Suspended" if is_suspended(g, player.id) else ("🆓 Free Agent" if not m else "✅ Active")
    e = discord.Embed(title=f"🏀 {player.display_name}", color=color,
                      description=(f"🎮 Roblox: [**{rb['username']}**](https://www.roblox.com/users/{rb['roblox_id']}/profile)\n"
                                   if rb else "🎮 Roblox: *not verified*\n") + f"Status: {status}")
    e.add_field(name="Team", value=f"{crew_label(c)}\n{RANK_ICON.get(m['rank'], '•')} {RANK_NAME.get(m['rank'], 'Player')}"
                if c else "Free Agent")
    e.add_field(name=f"Season {season}", value=f"**{w}-{l}**\nWin %: {pct}")
    e.add_field(name="Career", value=f"**{cw_}-{cl_}**\nWin %: {cpct}")
    pos = player_positions(g, player.id)
    e.add_field(name="Position" + ("s" if len(pos) > 1 else ""), value=f"**{'/'.join(pos)}**" if pos else "Not set")
    e.add_field(name="Games Played", value=str(cw_ + cl_))
    e.add_field(name="Level", value=f"🏅 {level}")
    e.add_field(name="Warnings", value=f"{len(active_warnings(g, player.id))}/{WARN_LIMIT}")
    thumb = await roblox_headshot(rb["roblox_id"]) if rb else None
    e.set_thumbnail(url=thumb or player.display_avatar.url)
    e.set_footer(text="PTW Player Card")
    await command_followup(interaction, embed=e)


@bot.tree.command(name="card", description="Show a player card")
async def card_cmd(interaction: discord.Interaction, player: Optional[discord.Member] = None):
    await player_card(interaction, player or interaction.user)


# ==========================================================================
#  STAFF DASHBOARD
# ==========================================================================

@admin.command(name="overview", description="Staff dashboard: everything that needs attention")
async def admin_overview(interaction: discord.Interaction):
    if not await staff_only(interaction):
        return
    g = interaction.guild
    gid = g.id
    tickets = q("SELECT * FROM tickets WHERE guild_id=? AND status='open' ORDER BY id", gid)
    disputes = q("SELECT * FROM wars WHERE guild_id=? AND status='disputed'", gid)
    pending = q("SELECT * FROM wars WHERE guild_id=? AND status='accepted'", gid)
    susp = q("SELECT * FROM suspensions WHERE guild_id=? AND active=1 AND (ends_at IS NULL OR ends_at > ?)", gid, now())
    struck = [c for c in q("SELECT * FROM crews WHERE guild_id=?", gid) if len(active_strikes(c["id"])) >= 3]
    warned = q("SELECT user_id, COUNT(*) AS n FROM warnings WHERE guild_id=? AND active=1 GROUP BY user_id HAVING n >= 2", gid)
    p = q1("SELECT * FROM playoffs WHERE guild_id=? AND status='active'", gid)
    teams = q1("SELECT COUNT(*) AS n FROM crews WHERE guild_id=?", gid)["n"]
    fas = q1("SELECT COUNT(*) AS n FROM free_agents WHERE guild_id=?", gid)["n"]

    e = embed("🛡️ Staff Dashboard", f"Season **{cfg(gid)['season']}** • **{teams}** teams • **{fas}** free agents\n"
                                   f"Rosters: {'🔒 **Locked**' if roster_locked(gid) else '🔓 Open'} • "
                                   f"Cooldown: {cooldown_hours(gid)}h • Auto void: {void_hours(gid)}h")
    e.add_field(name=f"🎫 Open tickets ({len(tickets)})",
                value="\n".join(f"<#{t['channel_id']}> {TICKET_KINDS.get(t['kind'], ('', t['kind']))[1]}"
                                + (" 🙋" if t["claimed_by"] else " **unclaimed**") for t in tickets[:10]) or "None 🎉",
                inline=False)
    e.add_field(name=f"⚖️ Disputed wars ({len(disputes)})",
                value="\n".join(f"War #{w['id']}: {w['score_a']}-{w['score_b']} → `/admin setresult`" for w in disputes[:8]) or "None",
                inline=False)
    e.add_field(name=f"⏳ Waiting for a score ({len(pending)})",
                value="\n".join(f"War #{w['id']}" + (f" • voids <t:{w['accepted_at'] + void_hours(gid) * 3600}:R>"
                                                     if w["accepted_at"] and void_hours(gid) and (w["kind"] or "") != "playoff" else "")
                                for w in pending[:8]) or "None", inline=False)
    e.add_field(name=f"🚫 Suspended ({len(susp)})", value=" ".join(f"<@{s['user_id']}>" for s in susp[:20]) or "None")
    e.add_field(name=f"⚠️ Teams at 3+ strikes ({len(struck)})", value="\n".join(crew_label(c) for c in struck) or "None")
    e.add_field(name=f"📣 2+ warnings ({len(warned)})", value=" ".join(f"<@{r['user_id']}>" for r in warned[:20]) or "None")
    e.add_field(name="🏆 Playoffs", value=f"{p['name']} in progress" if p else "Not running", inline=False)
    await interaction.response.send_message(embed=e, ephemeral=True)


async def background_extra():
    await auto_void_tick()
    await invite_board_tick()
    for c in q("SELECT * FROM activity_checks WHERE ended=0 AND ends_at <= ?", now()):
        await end_activity_check(c)


# ==========================================================================
#  PURGE (admins only)
# ==========================================================================

@bot.tree.command(name="purge", description="Delete every message in this channel (admins only)")
async def purge_cmd(interaction: discord.Interaction):
    if not is_admin(interaction.user):
        return await interaction.response.send_message("Only admins can use this.", ephemeral=True)
    if not interaction.channel.permissions_for(interaction.guild.me).manage_messages:
        return await interaction.response.send_message("I need **Manage Messages** in this channel to do that.", ephemeral=True)
    await interaction.response.send_message(
        embed=embed("⚠️ Delete everything?", f"This deletes **every message** in {interaction.channel.mention}. "
                                            f"It can't be undone.", COLOR_BAD),
        view=buttons(("🗑️ Yes, delete everything", f"cw:purge:yes:{interaction.channel.id}", discord.ButtonStyle.danger)),
        ephemeral=True)


async def on_purge(interaction: discord.Interaction, parts):
    if not is_admin(interaction.user):
        return await deny(interaction, "Only admins can use this.")
    ch = interaction.guild.get_channel(int(parts[3]))
    if not ch:
        return await deny(interaction, "That channel is gone.")
    await interaction.response.edit_message(embed=embed("🗑️ Deleting…", "This can take a while if there are old messages.",
                                                        COLOR_BAD), view=None)
    total = 0
    try:
        while True:
            # recent messages (under 14 days old) are deleted in fast batches, older ones one at a time
            gone = await ch.purge(limit=500, bulk=True, reason=f"/purge by {interaction.user}")
            total += len(gone)
            if len(gone) < 500:
                break
    except discord.HTTPException as ex:
        return await interaction.followup.send(f"Stopped after deleting {total} messages: {ex.text or ex}", ephemeral=True)
    await interaction.followup.send(f"🗑️ Deleted **{total}** messages from {ch.mention}.", ephemeral=True)
    await modlog(interaction.guild, embed("🗑️ Channel Purged", f"{interaction.user.mention} deleted **{total}** messages "
                                                              f"in {ch.mention}.", COLOR_BAD))


# ==========================================================================
#  FORCE REVERIFY (admins only)
# ==========================================================================

@bot.tree.command(name="forcereverify", description="Make everyone verify again (they keep their other roles)")
@app_commands.describe(include_staff="Also make staff reverify (default: no, so staff don't get locked out)")
async def forcereverify_cmd(interaction: discord.Interaction, include_staff: bool = False):
    if not is_admin(interaction.user):
        return await interaction.response.send_message("Admins only.", ephemeral=True)
    if not cfg(interaction.guild_id)["verified_role"]:
        return await interaction.response.send_message("Verification isn't set up. Run `/setup verification` first.",
                                                       ephemeral=True)
    verified = interaction.guild.get_role(cfg(interaction.guild_id)["verified_role"])
    count = sum(1 for m in interaction.guild.members if not m.bot and verified in m.roles
                and (include_staff or not is_staff(m)))
    await interaction.response.send_message(
        embed=embed("⚠️ Make everyone reverify?",
                    f"This takes **✅ Verified** from **{count}** people and gives them **❓ Unverified**. They'll only see "
                    f"the welcome area until they verify again with Roblox and pick their positions.\n\n"
                    f"Everyone keeps their team, rank, position and other roles."
                    + ("" if include_staff else "\n\nStaff are skipped."), COLOR_BAD),
        view=buttons(("🔁 Yes, make everyone reverify", f"cw:reverify:yes:{int(include_staff)}", discord.ButtonStyle.danger)),
        ephemeral=True)


async def on_reverify(interaction: discord.Interaction, parts):
    if not is_admin(interaction.user):
        return await deny(interaction, "Admins only.")
    g = interaction.guild
    include_staff = parts[3] == "1"
    verified = g.get_role(cfg(g.id)["verified_role"] or 0)
    if not verified:
        return await deny(interaction, "I can't find the ✅ Verified role.")
    await interaction.response.edit_message(embed=embed("🔁 Working on it…", "This can take a minute in big servers.",
                                                        COLOR_BAD), view=None)
    try:
        unv = await unverified_role(g, create=True)
    except discord.HTTPException:
        unv = None
    done = failed = 0
    for m in g.members:
        if m.bot or verified not in m.roles or (is_staff(m) and not include_staff) or m.id == interaction.user.id:
            continue
        try:
            await m.remove_roles(verified, reason=f"Force reverify by {interaction.user}")
            if unv and unv not in m.roles:
                await m.add_roles(unv, reason="Force reverify")
            done += 1
        except discord.HTTPException:
            failed += 1
    vch = chan(g, "verification")
    e = embed("🔁 Everyone Must Reverify",
              f"All members need to verify again" + (f" in {vch.mention}" if vch else "")
              + ": click **✅ Verify**, type your Roblox username and pick your positions.\n\nYou keep your team and roles.")
    await post(g, "announcements", e, content="@everyone", allowed_mentions=discord.AllowedMentions(everyone=True))
    await modlog(g, embed("🔁 Force Reverify", f"{interaction.user.mention} made **{done}** people reverify."
                                              + (f" Couldn't change {failed}." if failed else ""), COLOR_BAD))
    await interaction.followup.send(f"🔁 Done. **{done}** people have to reverify."
                                    + (f"\n⚠️ Couldn't change **{failed}**. Move my role above theirs." if failed else "")
                                    + "\n\nThey'll only be locked out of channels if the verification lock is on "
                                      "(`/setup verification`).", ephemeral=True)


# ------------------------------ Invite tracker ----------------------------
# Needs the bot to have the "Manage Server" permission so it can see invite use counts.
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS invite_joins (
        guild_id INTEGER, invitee_id INTEGER, inviter_id INTEGER, code TEXT,
        joined_at INTEGER, gone INTEGER DEFAULT 0,
        PRIMARY KEY (guild_id, invitee_id)
    );
    """
)
db.commit()

invite_cache = {}   # guild_id -> {code: (uses, max_uses, inviter_id)}
invite_lock = asyncio.Lock()
invite_dirty = set()   # guilds whose live leaderboard needs a refresh


async def snapshot_invites(guild: discord.Guild):
    """Current invite use counts, or None if the bot can't see invites."""
    try:
        invs = await guild.invites()
    except (discord.Forbidden, discord.HTTPException):
        return None
    return {i.code: (i.uses or 0, i.max_uses or 0, i.inviter.id if i.inviter else None) for i in invs}


@bot.listen("on_ready")
async def invite_cache_ready():
    for g in bot.guilds:
        snap = await snapshot_invites(g)
        if snap is not None:
            invite_cache[g.id] = snap
        if sget(g.id, "invite_board_ch"):
            invite_dirty.add(g.id)  # refresh the live board after a restart


@bot.listen("on_invite_create")
async def invite_created(invite: discord.Invite):
    if invite.guild:
        invite_cache.setdefault(invite.guild.id, {})[invite.code] = (
            invite.uses or 0, invite.max_uses or 0, invite.inviter.id if invite.inviter else None)


@bot.listen("on_member_join")
async def invite_member_joined(member: discord.Member):
    if member.bot:
        return
    g = member.guild
    async with invite_lock:  # two people joining at once could otherwise get mixed up
        before = invite_cache.get(g.id)
        after = await snapshot_invites(g)
        if after is None:
            return
        invite_cache[g.id] = after
    if before is None:
        return
    used = None
    for code, (uses, _mx, inviter) in after.items():
        if uses > before.get(code, (0, 0, None))[0]:
            used = (code, inviter)
            break
    if not used:  # single-use invites vanish the moment they're used
        for code, (uses, mx, inviter) in before.items():
            if code not in after and mx and uses + 1 >= mx:
                used = (code, inviter)
                break
    if not used or not used[1] or used[1] == member.id:
        return
    if q1("SELECT 1 FROM invite_joins WHERE guild_id=? AND invitee_id=?", g.id, member.id):
        # rejoining doesn't count twice, the original inviter keeps the credit
        run("UPDATE invite_joins SET gone=0 WHERE guild_id=? AND invitee_id=?", g.id, member.id)
    else:
        run("INSERT INTO invite_joins VALUES (?,?,?,?,?,0)", g.id, member.id, used[1], used[0], now())
    invite_dirty.add(g.id)


@bot.listen("on_member_remove")
async def invite_member_left(member: discord.Member):
    if q1("SELECT 1 FROM invite_joins WHERE guild_id=? AND invitee_id=?", member.guild.id, member.id):
        run("UPDATE invite_joins SET gone=1 WHERE guild_id=? AND invitee_id=?", member.guild.id, member.id)
        invite_dirty.add(member.guild.id)


def invite_board_embed(guild: discord.Guild) -> discord.Embed:
    rows = q("SELECT inviter_id, COUNT(*) AS total, SUM(gone) AS gone FROM invite_joins WHERE guild_id=? "
             "GROUP BY inviter_id ORDER BY (COUNT(*) - SUM(gone)) DESC, COUNT(*) DESC LIMIT 10", guild.id)
    if not rows:
        return embed("📨 Invite Leaderboard", "No invites tracked yet. Invites are counted from now on, "
                                              "so people who joined before tracking started aren't included.")
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, r in enumerate(rows):
        here = r["total"] - (r["gone"] or 0)
        lines.append(f"{medals[i] if i < 3 else f'**{i + 1}.**'} <@{r['inviter_id']}> — **{here}** invites "
                     f"({r['total']} joined, {r['gone'] or 0} left)")
    e = embed("📨 Invite Leaderboard", "\n".join(lines))
    e.set_footer(text="Ranked by people who joined with your invite and are still here")
    return e


@bot.tree.command(name="inviteleaderboard", description="Top inviters in the server")
async def inviteleaderboard(interaction: discord.Interaction):
    await command_reply(interaction, embed=invite_board_embed(interaction.guild))


async def refresh_invite_board(guild: discord.Guild) -> bool:
    """Edit the live leaderboard message (or post a new one if it's gone). False if no board is set up."""
    ch_id = sget(guild.id, "invite_board_ch")
    ch = guild.get_channel(ch_id) if ch_id else None
    if not ch:
        return False
    e = invite_board_embed(guild)
    e.set_footer(text="Updates automatically • ranked by people who joined with your invite and are still here")
    e.timestamp = discord.utils.utcnow()
    mid = sget(guild.id, "invite_board_msg")
    try:
        if mid:
            msg = await ch.fetch_message(mid)
            await msg.edit(embed=e)
            return True
    except discord.HTTPException:
        pass
    try:
        msg = await ch.send(embed=e)
        sset(guild.id, "invite_board_msg", msg.id)
        return True
    except discord.HTTPException:
        return False


async def invite_board_tick():
    """Called every minute by the background loop: refresh boards whose numbers changed."""
    for gid in list(invite_dirty):
        invite_dirty.discard(gid)
        g = bot.get_guild(gid)
        if g:
            await refresh_invite_board(g)


@admin.command(name="inviteboard", description="Post a live invite leaderboard in a channel that updates by itself")
@app_commands.describe(channel="Where the leaderboard should live")
async def admin_inviteboard(interaction: discord.Interaction, channel: discord.TextChannel):
    g = interaction.guild
    perms = channel.permissions_for(g.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        return await interaction.response.send_message(
            f"I need **View Channel**, **Send Messages** and **Embed Links** in {channel.mention}.", ephemeral=True)
    sset(g.id, "invite_board_ch", channel.id)
    sset(g.id, "invite_board_msg", 0)  # new channel, so start a fresh message
    ok = await refresh_invite_board(g)
    await interaction.response.send_message(
        f"Live invite leaderboard posted in {channel.mention}. It updates by itself from now on." if ok
        else "I couldn't post there. Check my permissions in that channel.", ephemeral=True)


@bot.tree.command(name="invites", description="See how many people someone has invited")
@app_commands.describe(user="Who to check (default: you)")
async def invites_cmd(interaction: discord.Interaction, user: Optional[discord.Member] = None):
    user = user or interaction.user
    r = q1("SELECT COUNT(*) AS total, COALESCE(SUM(gone),0) AS gone FROM invite_joins WHERE guild_id=? AND inviter_id=?",
           interaction.guild_id, user.id)
    here = r["total"] - r["gone"]
    await command_reply(interaction,
        embed=embed("📨 Invites", f"{user.mention} has **{here}** invites ({r['total']} joined, {r['gone']} left)."))


# ------------------------------ Background --------------------------------

@tasks.loop(seconds=60)
async def background():
    current = time.time()
    for key, (events, cooldown) in tuple(security_windows.items()):
        window = RAID_WINDOW if key[1] == "antiraid" else NUKE_WINDOW
        if cooldown <= current and all(at + window < current for at, _ in events.values()):
            del security_windows[key]
    # suspensions that ran out
    for s in q("SELECT * FROM suspensions WHERE active=1 AND ends_at IS NOT NULL AND ends_at <= ?", now()):
        guild = bot.get_guild(s["guild_id"])
        if guild:
            await lift_suspension(guild, s["user_id"], "Time served", "Your suspension ran out.")
        else:
            run("UPDATE suspensions SET active=0 WHERE id=?", s["id"])
    # giveaways that ended
    for gw in q("SELECT * FROM giveaways WHERE ended=0 AND ends_at <= ?", now()):
        await end_giveaway(gw)
    await background_extra()
    for guild in bot.guilds:
        await reconcile_guild_fa(guild)


@background.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


# ---------------------- Button / menu handling ---------------------------


@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type != discord.InteractionType.component:
        return
    cid = (interaction.data or {}).get("custom_id", "")
    if not cid.startswith("cw:"):
        return
    parts = cid.split(":")
    try:
        handler = {"offer": on_offer, "war": on_war, "trade": on_trade,
                   "played": on_played, "disband": on_disband, "gw": on_giveaway,
                   "ticket": on_ticket, "panel": on_panel, "verify": on_verify,
                   "act": on_activity, "purge": on_purge,
                   "pos": on_position, "reverify": on_reverify}[parts[1]]
        await handler(interaction, parts)
    except Exception as ex:  # keep the bot alive and tell the user
        print("Interaction error:", ex)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong. Try again.", ephemeral=True)


async def deny(interaction, msg):
    await interaction.response.send_message(msg, ephemeral=True)


async def close(interaction, e):
    """Replace the message's embed and remove its buttons."""
    await interaction.response.edit_message(content=None, embed=e, view=None)


async def on_offer(interaction, parts):
    _, _, choice, oid = parts
    o = q1("SELECT * FROM offers WHERE id=?", int(oid))
    if not o or o["status"] != "pending":
        return await deny(interaction, "This offer is no longer active.")
    if interaction.user.id != o["user_id"]:
        return await deny(interaction, "This offer isn't for you.")
    g = bot.get_guild(o["guild_id"])  # buttons may be clicked in DMs, where interaction.guild is None
    if not g:
        return await deny(interaction, "I can't find that server anymore.")
    c = crew_by_id(o["crew_id"])
    if choice == "no" or not c:
        run("UPDATE offers SET status='declined' WHERE id=?", o["id"])
        await close(interaction, embed("Offer Declined", f"You declined the offer from **{crew_label(c) if c else 'that team'}**.", COLOR_BAD))
        if c:
            await notify_owner(g, c, embed("❌ Offer Declined", f"<@{interaction.user.id}> declined your offer to join **{crew_label(c)}**.", COLOR_BAD))
        return
    if membership(g.id, interaction.user.id):
        return await deny(interaction, "You're already on a team.")
    if is_suspended(g.id, interaction.user.id):
        return await deny(interaction, "You're suspended, so you can't join a team right now.")
    blocked = move_block(g.id, interaction.user.id)
    if blocked:
        return await deny(interaction, blocked)
    if len(roster(c["id"])) >= cfg(g.id)["roster_limit"]:
        return await deny(interaction, "That team's roster is full now.")
    run("UPDATE offers SET status='accepted' WHERE id=?", o["id"])
    run("UPDATE offers SET status='void' WHERE guild_id=? AND user_id=? AND status='pending'", g.id, interaction.user.id)
    run("INSERT INTO members VALUES (?,?,?, 'member')", g.id, interaction.user.id, c["id"])
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", g.id, interaction.user.id)
    await give_role(g, interaction.user.id, c["role_id"], True)
    await sync_ranks(g, interaction.user.id)
    e = embed("✍️ Signed", f"{interaction.user.mention} signed with **{crew_label(c)}**!", COLOR_GOOD)
    await close(interaction, e)
    await log(g, "transactions_ch", e)
    await notify_owner(g, c, e)


async def notify_owner(guild: discord.Guild, c, e: discord.Embed):
    """DM the Team Owner about an offer result. Silently skips if their DMs are closed."""
    owner = next((p for p in roster(c["id"]) if p["rank"] == "captain"), None)
    member = guild.get_member(owner["user_id"]) if owner else None
    if member:
        try:
            await member.send(embed=e)
        except discord.HTTPException:
            pass


async def on_war(interaction, parts):
    _, _, action, wid = parts
    w = q1("SELECT * FROM wars WHERE id=?", int(wid))
    if not w:
        return await deny(interaction, "War not found.")
    mine = leader_crew(interaction.user)
    g = interaction.guild

    if action in ("accept", "decline"):
        if w["status"] != "pending":
            return await deny(interaction, "This challenge is no longer pending.")
        if not mine or mine["id"] != w["crew_b"]:
            return await deny(interaction, "Only the challenged team's leaders can answer.")
        if action == "decline":
            run("UPDATE wars SET status='declined' WHERE id=?", w["id"])
            return await close(interaction, embed("❌ Challenge Declined", war_title(w), COLOR_BAD))
        run("UPDATE wars SET status='accepted', accepted_at=? WHERE id=?", int(time.time()), w["id"])
        vh = void_hours(g.id)
        e = embed("✅ War Scheduled", f"**{war_title(w)}**\n🕒 {w['scheduled']}\n\nAfter the game, a team leader runs "
                                     f"`/war report war_id:{w['id']}`."
                                     + (f"\n⚪ If nobody reports by <t:{int(time.time()) + vh * 3600}:f>, it's voided." if vh else ""),
                  COLOR_GOOD)
        await close(interaction, e)
        return await log(g, "wars_ch", e)

    if action == "dispute":
        if w["status"] not in ("confirmed", "reported"):
            return await deny(interaction, "This result can't be disputed anymore.")
        other = w["crew_b"] if w["reported_by"] == w["crew_a"] else w["crew_a"]
        if not mine or mine["id"] != other:
            return await deny(interaction, "Only the other team's leaders can dispute.")
        run("UPDATE wars SET status='disputed' WHERE id=?", w["id"])
        staff = cfg(g.id)["staff_role"]
        e = embed("⚠️ Score Disputed", f"{war_title(w)}\nReported: {w['score_a']}-{w['score_b']}\n"
                                      f"Disputed by {interaction.user.mention}\n\n"
                                      f"It won't count until staff settle it with `/admin setresult`.", COLOR_BAD)
        await close(interaction, e)
        await modlog(g, e)
        if staff:
            await interaction.followup.send(f"<@&{staff}> a war needs review.")
        return

    if action == "confirm":  # old buttons from before the update
        if w["status"] != "reported":
            return await deny(interaction, "This score is already final.")
        other = w["crew_b"] if w["reported_by"] == w["crew_a"] else w["crew_a"]
        if not mine or mine["id"] != other:
            return await deny(interaction, "Only the other team's leaders can confirm.")
        run("UPDATE wars SET status='confirmed' WHERE id=?", w["id"])
        a, b = crew_by_id(w["crew_a"]), crew_by_id(w["crew_b"])
        winner = a if w["score_a"] > w["score_b"] else b
        e = embed("🏆 Final Result", f"**{war_title(w)}**\n**{w['score_a']} - {w['score_b']}**\n\n"
                                    f"Winner: **{crew_label(winner)}**", COLOR_GOOD)
        await close(interaction, e)
        await log(g, "results_ch", e)
        await after_war_final(g, w["id"])


async def on_played(interaction, parts):
    _, _, wid, crew_id = parts
    wid, crew_id = int(wid), int(crew_id)
    w = q1("SELECT * FROM wars WHERE id=?", wid)
    mine = leader_crew(interaction.user)
    if not w or not mine or mine["id"] not in (w["crew_a"], w["crew_b"]):
        return await deny(interaction, "Only leaders of the two teams can set this.")
    teams = (w["crew_a"], w["crew_b"]) if crew_id == 0 else (crew_id,)
    picked = [int(v) for v in interaction.data.get("values", [])]
    saved, not_on_team, suspended = [], [], []
    for uid in picked:
        m = membership(interaction.guild_id, uid)
        if not m or m["crew_id"] not in teams:
            not_on_team.append(uid)
        elif is_suspended(interaction.guild_id, uid):
            suspended.append(uid)
        else:
            saved.append((uid, m["crew_id"]))
    if not saved:
        msg = []
        if not_on_team:
            msg.append("Not on either team in this war: " + " ".join(f"<@{u}>" for u in not_on_team))
        if suspended:
            msg.append("Suspended right now: " + " ".join(f"<@{u}>" for u in suspended))
        return await deny(interaction, "\n".join(msg) or "Pick at least one player.")
    for t in teams:
        run("DELETE FROM war_players WHERE war_id=? AND crew_id=?", wid, t)
    for uid, cid in saved:
        run("INSERT OR REPLACE INTO war_players VALUES (?,?,?)", wid, cid, uid)
    lines = ["✅ Stats saved for: " + " ".join(f"<@{u}>" for u, _ in saved)]
    if not_on_team:
        lines.append("Skipped (not on either team): " + " ".join(f"<@{u}>" for u in not_on_team))
    if suspended:
        lines.append("Skipped (suspended): " + " ".join(f"<@{u}>" for u in suspended))
    await interaction.response.edit_message(content="\n".join(lines), view=None)


async def on_trade(interaction, parts):
    _, _, choice, tid = parts
    t = q1("SELECT * FROM trades WHERE id=?", int(tid))
    if not t or t["status"] != "pending":
        return await deny(interaction, "This trade is no longer active.")
    mine = leader_crew(interaction.user)
    if not mine or mine["id"] != t["crew_b"]:
        return await deny(interaction, "Only the other team's leaders can answer.")
    if choice != "no" and move_block(t["guild_id"]):
        return await deny(interaction, move_block(t["guild_id"]))
    if choice == "no":
        run("UPDATE trades SET status='declined' WHERE id=?", t["id"])
        return await close(interaction, embed("Trade Declined", "", COLOR_BAD))
    g = interaction.guild
    mg, mr = membership(g.id, t["give_user"]), membership(g.id, t["get_user"])
    if not mg or not mr or mg["crew_id"] != t["crew_a"] or mr["crew_id"] != t["crew_b"]:
        run("UPDATE trades SET status='void' WHERE id=?", t["id"])
        return await close(interaction, embed("Trade Void", "One of the players has changed teams.", COLOR_BAD))
    a, b = crew_by_id(t["crew_a"]), crew_by_id(t["crew_b"])
    run("UPDATE members SET crew_id=?, rank='member' WHERE guild_id=? AND user_id=?", b["id"], g.id, t["give_user"])
    run("UPDATE members SET crew_id=?, rank='member' WHERE guild_id=? AND user_id=?", a["id"], g.id, t["get_user"])
    run("UPDATE trades SET status='accepted' WHERE id=?", t["id"])
    await give_role(g, t["give_user"], a["role_id"], False)
    await give_role(g, t["give_user"], b["role_id"], True)
    await give_role(g, t["get_user"], b["role_id"], False)
    await give_role(g, t["get_user"], a["role_id"], True)
    await sync_ranks(g, t["give_user"])
    await sync_ranks(g, t["get_user"])
    e = embed("🔄 Trade Completed", f"<@{t['give_user']}> ➜ **{crew_label(b)}**\n<@{t['get_user']}> ➜ **{crew_label(a)}**", COLOR_GOOD)
    await close(interaction, e)
    await log(g, "transactions_ch", e)


async def on_disband(interaction, parts):
    c = crew_by_id(int(parts[2]))
    me = membership(interaction.guild_id, interaction.user.id)
    if not c or not me or me["crew_id"] != c["id"] or me["rank"] != "captain":
        return await deny(interaction, "You can't disband that team.")
    await interaction.response.edit_message(content="Disbanding…", embed=None, view=None)
    await delete_crew(interaction.guild, c)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set the DISCORD_TOKEN environment variable first.")
    bot.run(TOKEN)
