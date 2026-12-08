# Practical Basketball Crew Wars Bot

A PCW / PW-style league bot: crews, signings, crew wars (2v2 / 3v3 / 4v4), standings, player stats, free agency and trades.

## 1. Create the bot on Discord
1. Go to https://discord.com/developers/applications → **New Application**.
2. **Bot** tab → **Reset Token** → copy the token (keep it secret).
3. On the same page, turn on **Server Members Intent**.
4. **OAuth2 → URL Generator**: tick `bot` and `applications.commands`. Under bot permissions tick
   **Manage Roles, Send Messages, Embed Links, Mention Everyone, Read Message History**. Open the URL and add the bot to your server.
5. In Server Settings → Roles, drag the bot's role **above** where crew roles will go (otherwise it can't give them out).

## 2. Host it 24/7 on Railway
1. Put these files in a GitHub repo (bot.py, requirements.txt, Procfile).
2. On https://railway.app → New Project → Deploy from GitHub repo.
3. In the service's **Variables**, add `DISCORD_TOKEN` = your token.
4. Add a **Volume** mounted at `/data` and set `DB_PATH=/data/league.db`
   (without a volume, all crews/stats are wiped every redeploy).

To run on your PC instead: `pip install -r requirements.txt`, set `DISCORD_TOKEN`, then `python bot.py`.

## 3. First-time setup in your server
- `/setup channels` – pick transactions, wars and results channels
- `/setup staffrole` – role that can fix results / remove players
- `/setup rosterlimit` – default 8

## Commands
| Area | Commands |
|---|---|
| Crews | `/crew create` `/crew info` `/crew list` `/crew sign` `/crew release` `/crew leave` `/crew promote` `/crew demote` `/crew transfer` `/crew disband` |
| Wars | `/war challenge` → opponent accepts → play → `/war report` → opponent confirms or disputes. `/war cancel` `/war list` |
| Stats | `/standings` `/leaderboard` `/stats` |
| Free agency | `/fa join` `/fa leave` `/fa list` `/trade` |
| Staff | `/admin setresult` `/admin deletecrew` `/admin removeplayer` `/setup newseason` |

After reporting or confirming a war, each captain picks who played. That's what player stats count.
