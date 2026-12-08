"""
Practical Basketball Team Wars Bot
A PCW / PW-style league bot: teams, rosters, team wars, standings, stats,
free agency and trades.  discord.py 2.4+  |  SQLite storage.
"""
import os
import sqlite3
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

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
for col in ("owner_role", "coach_role", "captain_role", "fa_role", "player_role"):
    try:
        db.execute(f"ALTER TABLE config ADD COLUMN {col} INTEGER")
    except sqlite3.OperationalError:
        pass  # already there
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
    for war in q("SELECT * FROM wars WHERE season=? AND status='confirmed' AND (crew_a=? OR crew_b=?)",
                 season, crew_id, crew_id):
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


def is_staff(member: discord.Member) -> bool:
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return True
    staff_role = cfg(member.guild.id)["staff_role"]
    return bool(staff_role and any(r.id == staff_role for r in member.roles))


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


async def log(guild: discord.Guild, kind: str, e: discord.Embed):
    """kind = transactions_ch | wars_ch | results_ch"""
    ch_id = cfg(guild.id)[kind]
    ch = guild.get_channel(ch_id) if ch_id else None
    if ch:
        try:
            await ch.send(embed=e)
        except discord.HTTPException:
            pass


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


async def sync_ranks(guild: discord.Guild, user_id: int):
    """Give the member the league-wide role that matches their spot (Team Owner, Head Coach,
    Captain, Player or Free Agent) and take away the others. Roles come from /setup quick."""
    c = cfg(guild.id)
    member = guild.get_member(user_id)
    if not member:
        return
    m = membership(guild.id, user_id)
    is_fa = q1("SELECT 1 FROM free_agents WHERE guild_id=? AND user_id=?", guild.id, user_id)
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
            await member.add_roles(*add, reason="PBL rank sync")
        if remove:
            await member.remove_roles(*remove, reason="PBL rank sync")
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
                                     placeholder=f"Pick the {size} players who played",
                                     min_values=1, max_values=size))
    return v


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"Logged in as {bot.user} — commands synced.")


async def crew_autocomplete(interaction: discord.Interaction, current: str):
    rows = q("SELECT name FROM crews WHERE guild_id=? AND name LIKE ? ORDER BY name LIMIT 25",
             interaction.guild_id, f"%{current}%")
    return [app_commands.Choice(name=r["name"], value=r["name"]) for r in rows]


# ------------------------------- /setup ----------------------------------
setup = app_commands.Group(name="setup", description="League setup (admins)",
                           default_permissions=discord.Permissions(manage_guild=True))


@setup.command(name="channels", description="Set the log channels")
async def setup_channels(interaction: discord.Interaction, transactions: discord.TextChannel,
                         wars: discord.TextChannel, results: discord.TextChannel):
    cfg(interaction.guild_id)
    run("UPDATE config SET transactions_ch=?, wars_ch=?, results_ch=? WHERE guild_id=?",
        transactions.id, wars.id, results.id, interaction.guild_id)
    await interaction.response.send_message(embed=embed(
        "✅ Channels set",
        f"Transactions: {transactions.mention}\nWars: {wars.mention}\nResults: {results.mention}", COLOR_GOOD))


@setup.command(name="staffrole", description="Role that can manage the league")
async def setup_staff(interaction: discord.Interaction, role: discord.Role):
    cfg(interaction.guild_id)
    run("UPDATE config SET staff_role=? WHERE guild_id=?", role.id, interaction.guild_id)
    await interaction.response.send_message(embed=embed("✅ Staff role set", role.mention, COLOR_GOOD))


@setup.command(name="rosterlimit", description="Max players per team")
async def setup_limit(interaction: discord.Interaction, limit: app_commands.Range[int, 2, 30]):
    cfg(interaction.guild_id)
    run("UPDATE config SET roster_limit=? WHERE guild_id=?", limit, interaction.guild_id)
    await interaction.response.send_message(embed=embed("✅ Roster limit", f"Teams can now have **{limit}** players.", COLOR_GOOD))


@setup.command(name="newseason", description="Start a new season (records reset, old seasons kept)")
async def setup_season(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        return await interaction.response.send_message("Only people with **Manage Server** can start a new season.", ephemeral=True)
    c = cfg(interaction.guild_id)
    new = c["season"] + 1
    run("UPDATE config SET season=? WHERE guild_id=?", new, interaction.guild_id)
    run("UPDATE wars SET status='cancelled' WHERE guild_id=? AND status IN ('pending','accepted','reported','disputed')",
        interaction.guild_id)
    e = embed(f"🏀 Season {new} has started!", "All team records are back to 0-0. Good luck!")
    await interaction.response.send_message(embed=e)
    await log(interaction.guild, "results_ch", e)


# ---------------------------- /setup quick --------------------------------
# Every channel quick setup builds. "ro" = members can read but not type (bot logs, rules...).
# "cfg" = which bot log this channel is used for.
LAYOUT = [
    ("📌 ┃ WELCOME", [
        ("👋・welcome", "ro", None, "Welcome to the Practical Basketball League!"),
        ("📜・rules", "ro", None, "Server and league rules. Read before you play."),
        ("✅・verification", "rw", None, "Verify to get access to the server."),
    ]),
    ("📢 ┃ IMPORTANT", [
        ("📢・announcements", "ro", None, "Official PBL announcements."),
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
    ("staff_role", "🛡️ PBL Staff", discord.Color.from_rgb(242, 201, 76)),
    ("owner_role", "👑 Team Owner", discord.Color.from_rgb(240, 33, 58)),
    ("coach_role", "📋 Head Coach", discord.Color.from_rgb(255, 122, 26)),
    ("captain_role", "⭐ Captain", discord.Color.from_rgb(77, 163, 255)),
    ("player_role", "🏀 Player", discord.Color.from_rgb(47, 162, 90)),
    ("fa_role", "🆓 Free Agent", discord.Color.from_rgb(170, 170, 170)),
]


STAFF_PERMS = discord.Permissions(manage_messages=True, moderate_members=True, mute_members=True,
                                  move_members=True, manage_nicknames=True)


async def _get_or_make_role(guild, name, color, perms=None):
    role = discord.utils.get(guild.roles, name=name)
    if role:
        if perms and not perms.is_subset(role.permissions):
            try:
                await role.edit(permissions=role.permissions | perms, reason="PBL quick setup: staff permissions")
            except discord.HTTPException:
                pass
        return role, False
    return await guild.create_role(name=name, color=color, hoist=True, mentionable=True,
                                   permissions=perms or discord.Permissions.none(),
                                   reason="PBL quick setup"), True


@setup.command(name="quick", description="Build every PBL channel, category and role in one go")
async def setup_quick(interaction: discord.Interaction):
    g = interaction.guild
    me = g.me
    if not (me.guild_permissions.manage_channels and me.guild_permissions.manage_roles):
        return await interaction.response.send_message(
            "I need **Manage Channels** and **Manage Roles** to do this. Give my role those permissions and try again.",
            ephemeral=True)
    await interaction.response.defer(thinking=True)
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
            cat = await g.create_category(cat_name, reason="PBL quick setup")
        for ch_name, mode, cfg_key, topic in channels:
            ch = discord.utils.get(cat.text_channels, name=ch_name)
            if not ch:
                ch = await g.create_text_channel(ch_name, category=cat, topic=topic,
                                                 overwrites=perms[mode], reason="PBL quick setup")
                made_channels += 1
                created[ch_name] = ch
            if cfg_key:
                run(f"UPDATE config SET {cfg_key}=? WHERE guild_id=?", ch.id, g.id)

    vcat = discord.utils.get(g.categories, name=VOICE[0]) or await g.create_category(VOICE[0], reason="PBL quick setup")
    for vc in VOICE[1]:
        if not discord.utils.get(vcat.voice_channels, name=vc):
            await g.create_voice_channel(vc, category=vcat, reason="PBL quick setup")
            made_channels += 1

    # Starter posts, only in channels made just now
    if "👋・welcome" in created:
        e = embed("🏀 Welcome to the Practical Basketball League!",
                  "The home of competitive **Practical Basketball** team wars.\n\n"
                  "**Getting started**\n"
                  "📜 Read the rules\n"
                  "🆓 No team? Run `/fa join` so teams can find you\n"
                  "🏗️ Want your own team? Ask staff in the make-a-team channel\n"
                  "⚔️ Challenge other teams with `/war challenge`\n\n"
                  "Good luck and have fun! 🎄")
        await created["👋・welcome"].send(embed=e)
    if "📜・rules" in created:
        e = embed("📜 PBL Rules",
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

    e = embed("✅ Quick Setup Complete",
              f"Made **{made_channels}** channels and **{made_roles}** roles. Anything that already existed was kept.\n\n"
              f"• Bot logs are linked to 📝・transactions, ⚔️・team-wars and 🏆・team-war-scores\n"
              f"• Staff role: {staff.mention}\n"
              f"• Team Owner / Head Coach / Captain / Player / Free Agent roles are given out automatically\n\n"
              f"**Last step:** in Server Settings → Roles, drag my role **above** all of these so I can hand them out. "
              f"Old channels weren't touched, so delete any you don't need.", COLOR_GOOD)
    await interaction.followup.send(embed=e)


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
                       hex="Or type your own color as a hex code, like #FF7A1A", tag="Short tag, like BAL")
@app_commands.choices(color=[app_commands.Choice(name=n, value=n) for n in TEAM_COLORS])
async def crew_create(interaction: discord.Interaction, owner: discord.Member, name: app_commands.Range[str, 2, 32],
                      color: app_commands.Choice[str],
                      hex: Optional[app_commands.Range[str, 3, 7]] = None,
                      tag: Optional[app_commands.Range[str, 1, 5]] = None):
    g = interaction.guild
    if not is_staff(interaction.user):
        return await interaction.response.send_message(
            "Only staff can make teams. Ask in the make-a-team channel and staff will set it up for you.", ephemeral=True)
    if owner.bot:
        return await interaction.response.send_message("A bot can't own a team.", ephemeral=True)
    if membership(g.id, owner.id):
        return await interaction.response.send_message(f"{owner.mention} is already on a team. They need to leave it first.", ephemeral=True)
    if crew_by_name(g.id, name):
        return await interaction.response.send_message("A team with that name already exists.", ephemeral=True)
    team_color = discord.Color(TEAM_COLORS[color.value])
    if hex:
        try:
            team_color = discord.Color(int(hex.strip().lstrip("#"), 16))
        except ValueError:
            return await interaction.response.send_message("That hex code isn't valid. Try something like `#FF7A1A`.", ephemeral=True)
    role_id = None
    try:
        role = await g.create_role(name=name, color=team_color, hoist=True, mentionable=True, reason="Team created")
        role_id = role.id
    except discord.HTTPException:
        pass
    crew_id = run("INSERT INTO crews (guild_id, name, tag, role_id, created_at) VALUES (?,?,?,?,?)",
                  g.id, name, tag.upper() if tag else None, role_id, int(time.time()))
    run("INSERT INTO members VALUES (?,?,?, 'captain')", g.id, owner.id, crew_id)
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", g.id, owner.id)
    await give_role(g, owner.id, role_id, True)
    await sync_ranks(g, owner.id)
    c = crew_by_id(crew_id)
    e = embed("🏀 Team Created", f"**{crew_label(c)}**\nTeam Owner: {owner.mention}\n"
                                 f"Color: **{color.name if not hex else hex.upper()}**\nMade by {interaction.user.mention}", team_color)
    await interaction.response.send_message(embed=e)
    await log(g, "transactions_ch", e)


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
    lines = [f"{RANK_ICON.get(p['rank'], '•')} <@{p['user_id']}>" + (f" — {RANK_NAME[p['rank']]}" if p['rank'] != 'member' else "")
             for p in players]
    e = embed(crew_label(c))
    e.add_field(name=f"Season {season} Record", value=f"**{w}-{l}**  (PF {pf} / PA {pa})", inline=False)
    e.add_field(name=f"Roster ({len(players)}/{cfg(g.id)['roster_limit']})",
                value="\n".join(lines) or "Empty", inline=False)
    await interaction.response.send_message(embed=e)


@crew.command(name="list", description="List all teams")
async def crew_list(interaction: discord.Interaction):
    rows = q("SELECT * FROM crews WHERE guild_id=? ORDER BY name", interaction.guild_id)
    if not rows:
        return await interaction.response.send_message("No teams yet. Staff can make one with `/team create`.")
    text = "\n".join(f"• **{crew_label(c)}** — {len(roster(c['id']))} players" for c in rows)
    await interaction.response.send_message(embed=embed("Teams", text[:4000]))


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
    run("DELETE FROM members WHERE guild_id=? AND user_id=?", g.id, player.id)
    await give_role(g, player.id, c["role_id"], False)
    await sync_ranks(g, player.id)
    e = embed("❌ Released", f"{player.mention} was released from **{crew_label(c)}**.", COLOR_BAD)
    await interaction.response.send_message(embed=e)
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
    run("DELETE FROM members WHERE guild_id=? AND user_id=?", g.id, interaction.user.id)
    await give_role(g, interaction.user.id, c["role_id"], False)
    await sync_ranks(g, interaction.user.id)
    e = embed("🚪 Left Team", f"{interaction.user.mention} left **{crew_label(c)}**.", COLOR_BAD)
    await interaction.response.send_message(embed=e)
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
    await interaction.response.send_message(embed=e)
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
    await interaction.response.send_message(embed=e)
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
    leaders = " ".join(f"<@{p['user_id']}>" for p in roster(opp["id"]) if p["rank"] in LEADER_RANKS)
    e = embed("⚔️ Team War Challenge", f"**{war_title(w)}**\n🕒 {when}\n\n{crew_label(opp)} leaders, accept or decline below.")
    await interaction.response.send_message(
        content=leaders, embed=e,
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
    run("UPDATE wars SET status='reported', score_a=?, score_b=?, reported_by=? WHERE id=?", sa, sb, mine["id"], war_id)
    other_id = w["crew_b"] if mine["id"] == w["crew_a"] else w["crew_a"]
    leaders = " ".join(f"<@{p['user_id']}>" for p in roster(other_id) if p["rank"] in LEADER_RANKS)
    e = embed("📋 Score Reported", f"**{war_title(w)}**\nScore: **{sa} - {sb}**\nReported by {interaction.user.mention}\n\n"
                                   f"Other team's leaders: confirm or dispute.")
    await interaction.response.send_message(
        content=leaders, embed=e,
        view=buttons(("Confirm", f"cw:war:confirm:{war_id}", discord.ButtonStyle.success),
                     ("Dispute", f"cw:war:dispute:{war_id}", discord.ButtonStyle.danger)))
    await interaction.followup.send("Pick who played for your team (counts toward player stats):",
                                    view=player_picker(war_id, mine["id"], FORMAT_SIZE[w["format"]]), ephemeral=True)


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
    await interaction.response.send_message(embed=e)
    await log(interaction.guild, "wars_ch", e)


@war.command(name="list", description="Upcoming and recent wars")
async def war_list(interaction: discord.Interaction):
    g = interaction.guild_id
    up = q("SELECT * FROM wars WHERE guild_id=? AND status IN ('pending','accepted','reported','disputed') ORDER BY id DESC LIMIT 10", g)
    done = q("SELECT * FROM wars WHERE guild_id=? AND status='confirmed' ORDER BY id DESC LIMIT 10", g)
    e = embed("🏀 Team Wars")
    e.add_field(name="Open", value="\n".join(f"`{w['status']}` {war_title(w)} — {w['scheduled']}" for w in up) or "None", inline=False)
    e.add_field(name="Recent Results", value="\n".join(f"{war_title(w)} — **{w['score_a']}-{w['score_b']}**" for w in done) or "None", inline=False)
    await interaction.response.send_message(embed=e)


bot.tree.add_command(war)

# ------------------------- standings / stats -----------------------------


@bot.tree.command(name="standings", description="Team standings for this season")
async def standings(interaction: discord.Interaction):
    season = cfg(interaction.guild_id)["season"]
    table = []
    for c in q("SELECT * FROM crews WHERE guild_id=?", interaction.guild_id):
        w, l, pf, pa = crew_record(c["id"], season)
        table.append((w, -l, pf - pa, c, l, pf, pa))
    table.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    lines = []
    for i, (w, _, diff, c, l, pf, pa) in enumerate(table[:25], 1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"`{i}.`")
        lines.append(f"{medal} **{crew_label(c)}** — {w}-{l}  (diff {diff:+})")
    await interaction.response.send_message(embed=embed(f"🏆 Season {season} Standings", "\n".join(lines) or "No teams yet."))


@bot.tree.command(name="leaderboard", description="Top players by war wins this season")
async def leaderboard(interaction: discord.Interaction):
    g = interaction.guild_id
    season = cfg(g)["season"]
    users = {r["user_id"] for r in q("""SELECT DISTINCT wp.user_id FROM war_players wp JOIN wars w ON w.id=wp.war_id
                                         WHERE w.guild_id=? AND w.season=? AND w.status='confirmed'""", g, season)}
    rows = sorted(((uid, *player_record(g, uid, season)) for uid in users), key=lambda r: (r[1], -r[2]), reverse=True)
    lines = [f"`{i}.` <@{uid}> — **{w}W** {l}L" for i, (uid, w, l) in enumerate(rows[:20], 1)]
    await interaction.response.send_message(embed=embed(f"⭐ Season {season} Player Leaderboard", "\n".join(lines) or "No games yet."))


@bot.tree.command(name="stats", description="Player stats")
async def stats(interaction: discord.Interaction, player: Optional[discord.Member] = None):
    player = player or interaction.user
    g = interaction.guild_id
    season = cfg(g)["season"]
    w, l = player_record(g, player.id, season)
    m = membership(g, player.id)
    c = crew_by_id(m["crew_id"]) if m else None
    career_w = career_l = 0
    for s in range(1, season + 1):
        a, b = player_record(g, player.id, s)
        career_w, career_l = career_w + a, career_l + b
    e = embed(f"📊 {player.display_name}")
    e.set_thumbnail(url=player.display_avatar.url)
    e.add_field(name="Team", value=crew_label(c) if c else "Free Agent")
    e.add_field(name=f"Season {season}", value=f"{w}-{l}")
    e.add_field(name="Career", value=f"{career_w}-{career_l}")
    await interaction.response.send_message(embed=e)


# ------------------------------- /fa -------------------------------------
fa = app_commands.Group(name="fa", description="Free agency")


@fa.command(name="join", description="List yourself as a free agent")
@app_commands.describe(note="Position, playstyle, availability, etc.")
async def fa_join(interaction: discord.Interaction, note: Optional[app_commands.Range[str, 0, 200]] = None):
    g = interaction.guild
    if membership(g.id, interaction.user.id):
        return await interaction.response.send_message("You're on a team already.", ephemeral=True)
    run("INSERT OR REPLACE INTO free_agents VALUES (?,?,?,?)", g.id, interaction.user.id, note or "", int(time.time()))
    await sync_ranks(g, interaction.user.id)
    e = embed("🆓 New Free Agent", f"{interaction.user.mention}\n{note or ''}")
    await interaction.response.send_message(embed=e)
    await log(g, "transactions_ch", e)


@fa.command(name="leave", description="Remove yourself from the free agent list")
async def fa_leave(interaction: discord.Interaction):
    run("DELETE FROM free_agents WHERE guild_id=? AND user_id=?", interaction.guild_id, interaction.user.id)
    await sync_ranks(interaction.guild, interaction.user.id)
    await interaction.response.send_message("You're off the free agent list.", ephemeral=True)


@fa.command(name="list", description="See all free agents")
async def fa_list(interaction: discord.Interaction):
    rows = q("SELECT * FROM free_agents WHERE guild_id=? ORDER BY created_at DESC LIMIT 30", interaction.guild_id)
    text = "\n".join(f"• <@{r['user_id']}> {('— ' + r['note']) if r['note'] else ''}" for r in rows)
    await interaction.response.send_message(embed=embed("🆓 Free Agents", text or "Nobody is listed right now."))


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
admin = app_commands.Group(name="admin", description="Staff tools",
                           default_permissions=discord.Permissions(manage_messages=True))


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
    await interaction.response.send_message(embed=e)
    await log(interaction.guild, "results_ch", e)


@admin.command(name="deleteteam", description="Force-delete a team")
@app_commands.autocomplete(name=crew_autocomplete)
async def admin_deletecrew(interaction: discord.Interaction, name: str):
    if not await staff_only(interaction):
        return
    c = crew_by_name(interaction.guild_id, name)
    if not c:
        return await interaction.response.send_message("Team not found.", ephemeral=True)
    await interaction.response.defer()
    await delete_crew(interaction.guild, c)
    await interaction.followup.send(f"Deleted **{crew_label(c)}**.")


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
    await give_role(interaction.guild, player.id, c["role_id"], False)
    await sync_ranks(interaction.guild, player.id)
    e = embed("🛠️ Removed by Staff", f"{player.mention} removed from **{crew_label(c)}**.", COLOR_BAD)
    await interaction.response.send_message(embed=e)
    await log(interaction.guild, "transactions_ch", e)


bot.tree.add_command(admin)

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
                   "played": on_played, "disband": on_disband}[parts[1]]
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
        run("UPDATE wars SET status='accepted' WHERE id=?", w["id"])
        e = embed("✅ War Scheduled", f"**{war_title(w)}**\n🕒 {w['scheduled']}\n\nAfter the game, a team leader runs "
                                     f"`/war report war_id:{w['id']}`.", COLOR_GOOD)
        await close(interaction, e)
        return await log(g, "wars_ch", e)

    if action in ("confirm", "dispute"):
        if w["status"] != "reported":
            return await deny(interaction, "This score isn't waiting for confirmation.")
        other = w["crew_b"] if w["reported_by"] == w["crew_a"] else w["crew_a"]
        if not mine or mine["id"] != other:
            return await deny(interaction, "Only the other team's leaders can confirm or dispute.")
        if action == "dispute":
            run("UPDATE wars SET status='disputed' WHERE id=?", w["id"])
            staff = cfg(g.id)["staff_role"]
            e = embed("⚠️ Score Disputed", f"{war_title(w)}\nReported: {w['score_a']}-{w['score_b']}\n"
                                          f"Staff will review. Use `/admin setresult` to settle it.", COLOR_BAD)
            await close(interaction, e)
            if staff:
                await interaction.followup.send(f"<@&{staff}> a war needs review.")
            return
        run("UPDATE wars SET status='confirmed' WHERE id=?", w["id"])
        a, b = crew_by_id(w["crew_a"]), crew_by_id(w["crew_b"])
        winner = a if w["score_a"] > w["score_b"] else b
        e = embed("🏆 Final Result", f"**{war_title(w)}**\n**{w['score_a']} - {w['score_b']}**\n\n"
                                    f"Winner: **{crew_label(winner)}**", COLOR_GOOD)
        await close(interaction, e)
        await log(g, "results_ch", e)
        await interaction.followup.send("Pick who played for your team (counts toward player stats):",
                                        view=player_picker(w["id"], mine["id"], FORMAT_SIZE[w["format"]]), ephemeral=True)


async def on_played(interaction, parts):
    _, _, wid, crew_id = parts
    wid, crew_id = int(wid), int(crew_id)
    mine = leader_crew(interaction.user)
    if not mine or mine["id"] != crew_id:
        return await deny(interaction, "Only your team's leaders can set this.")
    picked = [int(v) for v in interaction.data.get("values", [])]
    on_crew = {p["user_id"] for p in roster(crew_id)}
    bad = [u for u in picked if u not in on_crew]
    if bad:
        return await deny(interaction, "Only pick players on your team: " + " ".join(f"<@{u}>" for u in bad))
    run("DELETE FROM war_players WHERE war_id=? AND crew_id=?", wid, crew_id)
    for uid in picked:
        run("INSERT OR REPLACE INTO war_players VALUES (?,?,?)", wid, crew_id, uid)
    await interaction.response.edit_message(
        content="✅ Players saved: " + " ".join(f"<@{u}>" for u in picked), view=None)


async def on_trade(interaction, parts):
    _, _, choice, tid = parts
    t = q1("SELECT * FROM trades WHERE id=?", int(tid))
    if not t or t["status"] != "pending":
        return await deny(interaction, "This trade is no longer active.")
    mine = leader_crew(interaction.user)
    if not mine or mine["id"] != t["crew_b"]:
        return await deny(interaction, "Only the other team's leaders can answer.")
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
