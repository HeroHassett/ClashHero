---
title: Self-hosting ClashHero
---

# Self-hosting ClashHero

Most servers can simply [add the hosted bot](https://herohassett.github.io/ClashHero/). This guide
is for running your own copy instead.

You'll need:

- an always-on machine (a spare computer, a Raspberry Pi or a small VPS is plenty for a few
  servers), with [Docker](https://docs.docker.com/get-docker/) or [uv](https://docs.astral.sh/uv/)
  and Python 3.11+
- a Discord application with a bot
- a Clash of Clans developer account (separate from your game account)

## 1. Create the Discord bot

1. Create an application at <https://discord.com/developers/applications> and add a bot to it.
   Copy its token for `DISCORD_TOKEN`.
2. Under **Bot → Privileged Gateway Intents**, enable **Server Members Intent**. Autoroles,
   nicknames, roster roles and reminders limited to a role need it.
3. Invite the bot with the `bot` and `applications.commands` scopes and these permissions: View
   Channels, Send Messages, Send Messages in Threads (posts in threads), Embed Links, Attach Files
   (image cards), Read Message History and Add Reactions (base voting), Use External Emojis (other
   servers' emojis in reminder and roster messages), Manage Roles (autoroles and roster roles),
   Manage Nicknames, and Mention Everyone. Mention Everyone is optional: it lets reminders, logs and
   Legend alerts ping roles that aren't mentionable. The bot never pings @everyone or @here. `/debug`
   shows which of these the bot is missing in a channel.

## 2. Get Clash of Clans API access

Sign up at <https://developer.clashofclans.com>. ClashHero uses the official API and never signs in to a
game account. Then choose one:

- **Developer login (recommended).** Put the developer-portal email and password in `COC_EMAIL`
  and `COC_PASSWORD`. The bot creates an API key for whatever IP it runs on, so a changing home IP
  is fine.
- **Your own key.** Create a key that allows your machine's public IP and put its token in
  `COC_API_TOKENS`. The key stops working if your IP changes; `/status` then says that the API
  refuses the bot's key.

## 3. Configure

```bash
git clone https://github.com/HeroHassett/ClashHero.git
cd ClashHero
cp .env.example .env
```

Fill in `.env`. The main settings:

| Setting | What it's for |
| --- | --- |
| `DISCORD_TOKEN` | The bot token from step 1 |
| `COC_EMAIL`, `COC_PASSWORD` | Developer-portal login (or use `COC_API_TOKENS`) |
| `COC_API_TOKENS` | API key token(s), comma-separated; takes priority over the login |
| `DEV_GUILD_ID` | A test server's ID, so slash commands appear there instantly instead of syncing globally (up to an hour) |
| `CLAN_POLL_SECONDS`, `PLAYER_POLL_SECONDS`, `WAR_POLL_SECONDS`, `RAID_POLL_SECONDS` | How often the API is checked. `PLAYER_POLL_SECONDS` decides how soon legend alerts arrive |
| `COC_KEY_COUNT`, `API_CONCURRENCY`, `QUIET_WARN_SECONDS` | Only needed once the bot tracks thousands of accounts; see [Growing](#growing) |
| `CWL_ARCHIVE_URL` | Where `/roster suggest` looks up signups' CWL seasons that the bot didn't record: ClashKing's public archive, which only gets player and clan tags. Set it to nothing to turn this off |
| `TERMS_URL`, `PRIVACY_URL`, `SUPPORT_URL` | Links shown by `/about` |
| `SEASON_ANCHOR` | Any known season start, only needed if Supercell shifts the season cycle |

`.env.example` documents every setting.

## 4. Run

With Docker (restarts automatically and stops cleanly with `docker compose stop`):

```bash
docker compose up -d --build   # build and start in the background
docker compose logs -f         # follow the logs
```

Without Docker:

```bash
uv sync
uv run clashhero
```

Run it under a process manager such as systemd or launchd to keep it up.

Then in Discord, run `/setup clan` with your clan tag. `/help` lists everything else.

## Updating ClashHero

In the `ClashHero` folder:

1. [Make a backup](#backups).
2. Get the newest version with `git pull`. "Already up to date" means there's nothing newer.
3. Start it with `docker compose up -d --build`. Without Docker, run `uv sync` and restart the bot.

The bot adapts its database by itself the first time a new version starts.

If `git pull` stops because your local changes would be overwritten, undo them with `git checkout`
and the name of the file it lists, for example `git checkout uv.lock`. Then pull again.

## Backups

The database is a single SQLite file. With Docker it lives in the `clashhero-data` volume at
`/app/data/clashhero.db`. Without Docker it's at `DATABASE_PATH` (default `data/clashhero.db`).

Don't copy that file while the bot runs: the newest changes are still in a second file next to it.
Have SQLite write a complete copy instead; the bot can keep running. With Docker, this puts
`backup.db` into the folder you're in:

```bash
docker compose exec clashhero python -c "import sqlite3; sqlite3.connect('file:data/clashhero.db?mode=rw', uri=True).backup(sqlite3.connect('data/backup.db'))"
docker compose cp clashhero:/app/data/backup.db .
docker compose exec clashhero sh -c "rm -f data/backup.db*"
```

Without Docker, the copy is `data/backup.db`:

```bash
uv run python -c "import sqlite3; sqlite3.connect('file:data/clashhero.db?mode=rw', uri=True).backup(sqlite3.connect('data/backup.db'))"
```

Keep a copy on another computer too. It holds your members' Discord IDs, so don't share it.

To go back to a backup, stop the bot and run the same line the other way round. With Docker:

```bash
docker compose cp backup.db clashhero:/app/data/backup.db
docker compose stop
docker compose run --rm clashhero python -c "import sqlite3; sqlite3.connect('file:data/backup.db?mode=rw', uri=True).backup(sqlite3.connect('data/clashhero.db'))"
docker compose up -d
docker compose exec clashhero sh -c "rm -f data/backup.db*"
```

Without Docker, stop the bot, put the copy at `data/backup.db`, run this and start the bot again.
Then `data/backup.db` can be deleted:

```bash
uv run python -c "import sqlite3; sqlite3.connect('file:data/backup.db?mode=rw', uri=True).backup(sqlite3.connect('data/clashhero.db'))"
```

If a line stops with `unable to open database file`, the file isn't where the line looks for it, and
nothing was changed.

## Growing

ClashHero reads every tracked account from the Clash of Clans API: each member of a tracked clan,
each linked account and each followed legend player. The API allows about 30 requests a second
per key, and one developer account can have up to 10 keys, so keys are what a bigger bot needs
first.

| Tracked accounts | API keys | How often accounts are read |
| --- | --- | --- |
| Up to about 1,000 | 1 | Everyone every minute |
| 10,000 | 3 | Legend I and followed players every minute, everyone else about every 5 minutes |
| 10,000 | 6 | Everyone else about every 2 minutes |
| 10,000 | 10 | Everyone about every minute |
| 50,000 | 10 | Legend I and followed players every minute, everyone else about every 10 minutes |

50,000 accounts is about the most one developer account's 10 keys can carry.

To add keys:

- **Developer login:** set `COC_KEY_COUNT` (up to 10). The bot creates the keys for the machine's IP.
- **Your own keys:** create more keys for the machine's IP and list all their tokens in
  `COC_API_TOKENS`, separated by commas.

`API_CONCURRENCY` follows the number of keys (10 requests in flight per key), so it rarely needs
setting.

**Who is read first.** Followed players and Legend I players are read every minute, whatever
happens: their legend battles are tracked minute by minute. Battle-tracked players below Legend I
(Dragon League 28 to Legend II) are read every 10 minutes, which is how often their battle log is
checked anyway. Then come members whose clan entry shows they just played (donations, trophies up,
experience, Town Hall), then everyone else, oldest read first, for as long as each minute allows.
While the bot is small, that's everyone, every minute.

**Server size.** Measured with a simulated API that takes 150 ms per request, with the bot's clan,
player and war loops running together, 3% of accounts in Legend I and 15% in Dragon League 28 to
Legend II. In the test every Legend I player battled every minute; real players battle less, which
leaves more requests for everyone else.

- **10,000 accounts:** about 200 MB of memory and at most a third of one CPU core. Two CPU cores
  and 4 GB of memory is plenty.
- **50,000 accounts:** under half of one CPU core, and up to about 1 GB of memory once every account
  has been read. Large Discord servers add a few hundred MB more, because the bot keeps their
  member lists. Two dedicated cores with 4 to 8 GB of memory is enough.

The bot's main work runs on one CPU core, so a fast core helps more than many cores.

**When to grow.** `/status` shows "Quiet players every ~N min" when the bot can't read everyone
every minute, and "Falling behind: add API keys or a bigger server" when a cycle keeps running
past its interval, or some player hasn't been read for longer than `QUIET_WARN_SECONDS` (10
minutes by default). The logs say the same, once when it starts and once when it's over. The
catch-up after a restart, after Clash maintenance or after the nightly Legend I ranking doesn't
count.

With all 10 keys already in use, the warning means the bot has reached what one developer account
can carry. If quiet players being read every 10 to 15 minutes is fine for your servers, raise
`QUIET_WARN_SECONDS` (for example to 900) so the warning only shows when it gets worse than that.

**Test copies.** Run test copies with a separate developer account. With the developer login, a
copy that signs in from another IP replaces the live bot's keys with keys for its own IP, and the
two keep taking the keys from each other.

**Discord.** Discord requires verification for bots in more than 100 servers, and you can apply from
75 servers on, in the Developer Portal. The Server Members intent needs its own approval. Since June
2026 that starts when more than 10,000 different people can see the bot, counted over all its
servers. Discord then gives you 90 days to apply in the Developer Portal, asks why you store data,
for how long and how it is protected, and wants the application renewed every year. Bots that don't
apply lose the intent: ClashHero uses it for autoroles (clan role, Town Hall, league and war roles
from linked accounts), nicknames, roster roles, reminders limited to a role, and to name only people
who are in the server in its lists and downloads. Sharding is automatic: the bot opens as many shards
as Discord recommends, about one per 1,000 servers.

## Game icons

ClashHero shows game icons as Discord app emojis, with plain-text fallbacks when one is missing.

- **Official icons** from the API (league tiers, clan and player labels) are uploaded automatically
  the first time the bot starts.
- **Game art** (troops, heroes, pets, spells, equipment, Town Halls, resources, and the Clan War
  League and Clan Capital league badges) isn't in the API.
  `scripts/game_icons.py` finds an icon for every home-village unit (the Clash of Clans wiki's
  in-game icons first, then Supercell's Fan Kit) and saves them, resized, in the git-ignored
  `game-assets/icons/` folder. Then upload them:

  ```bash
  uv run python scripts/game_icons.py              # dry run: lists what it would download
  uv run python scripts/game_icons.py --download
  uv run clashhero-emojis game-assets/icons
  ```

  You can also add your own PNGs to that folder, named after the emoji (`barbarian_king.png`,
  `rage_spell.png`, `th18.png`). Docker mounts `game-assets/` read-only so image cards can draw the
  icons straight from disk. The bot reads its emoji list when it starts, so restart it after
  uploading new icons.

Supercell's art is used under its [Fan Content Policy](https://supercell.com/en/fan-content-policy/)
and isn't republished in the repository.

## Keeping up with game updates

Clash of Clans changes often: new Town Halls, new ranked tiers, new troop levels. ClashHero is
built to keep running through updates rather than break:

- Unknown troops, heroes, equipment or Town Hall levels don't stop data collection. A player or
  clan that can't be processed is logged once and skipped; everyone else keeps updating. `/status`
  shows how many are skipped.
- Ranked league tiers are loaded from the API at startup, after maintenance and once a day, so new
  tiers are recognized without a restart.
- Unknown battle log types are logged once. If trophies move without a recognized ranked battle,
  the battle is recorded from the trophy change after 30 minutes.
- Starting up during maintenance waits for the API instead of exiting.
- coc.py's bundled game data (max levels per Town Hall) can lag behind the game. `/player upgrades`
  falls back to the API's overall max for units it doesn't cover, and `/player rushed` skips them.

After an update, once maintenance ends, run the compatibility check:

```bash
docker compose exec clashhero clashhero-check   # or: uv run clashhero-check
```

It makes a few real API calls and lists anything this version doesn't recognize: new tiers,
battle types, units missing from coc.py's data, or a season schedule change. Then:

1. [Update ClashHero](#updating-clashhero). A newer version may already know what changed and bring
   a newer coc.py.
2. Watch the logs for "Skipping ..." or "Unknown ..." warnings.
3. If there's no newer ClashHero yet but a newer coc.py, update that yourself and rebuild:
   `uv lock --upgrade-package coc.py && docker compose up -d --build`. Undo it before you update
   ClashHero: `git checkout uv.lock`
4. If rules, lists or dates changed, see
   [What to change after a game update](#what-to-change-after-a-game-update).

Command options that take a Town Hall already accept the next one.

## What to change after a game update

Most of an update arrives by itself, from the API or with a newer coc.py. The rest are these lists
and numbers in `src/clashhero/`. Look for a newer ClashHero first: it may have them already. After a
change of your own, rebuild with `docker compose up -d --build`, or restart the bot if it runs
without Docker. Undo the change before you update ClashHero, with `git checkout` and the file's name.

| New in the game, and what people see until it's changed | Where to change it |
| --- | --- |
| **Town Hall:** it's missing in the menu for a new base, and the one after it can't be picked anywhere | `NEWEST_TOWN_HALL` in `constants.py` |
| **Troop, squad, spell, hero, pet or equipment:** armies say "New troop", "New spell" and so on; the log names the ID to add | `NEWER_IDS` in `services/army.py`, and its housing space in `NEWER_HOUSING`; a squad in `SQUADS` |
| **Siege machine:** the same, and it's listed under Troops | As above, and `NEWER_SIEGES` in `services/units.py` |
| **Higher levels:** `/player upgrades` calls a unit maxed too early | coc.py; until it has them, `NEWER_LEVELS` in `services/units.py` (`NEWER_UNITS` for units it doesn't have) |
| **Hero equipment:** `/player units` and `/player upgrades` show its limit with a `~` when it isn't of a known kind | Common and Epic pieces get the limits and ore costs of the ones coc.py has; Epic pieces from late 2026 on cost less, so their Glowy Ore shows about 5 % and their Starry Ore about 12 % too high until coc.py has them. Another kind, such as Legendary: `NEWER_EQUIPMENT` in `services/units.py` |
| **Upgrade times and costs:** `/player upgrades` shows the ones of the month it names | They come with a newer coc.py. Then add its version and the month its data is from to `COSTS_FROM` in `services/units.py`; until then the page names no month |
| **Ranked leagues, their battles per day or week, how many players move up, trophies at the season reset:** wrong or missing numbers on legend pages, in to-do lists, in reminders and in roster suggestions | `utils/ranked.py`; the 8 battles a day of Legend League I also in `repos/legends.py`, `cogs/legends.py` and `services/snapshots.py` |
| **Trophies per battle:** wrong trophies on legend pages | The rules in `services/battlelog.py`. Also empty `db/fixes.sql`, which gives stored battles the old trophies again at every start. The most a battle brings, 40, is also in `repos/legends.py`, `services/cards.py`, `services/snapshots.py` and `utils/ranked.py` |
| **Kind of battle:** if it brings trophies, legend pages show it 30 minutes late, without stars or opponent | `RANKED_TYPES` in `services/battlelog.py`; if it brings none, `KNOWN_TYPES` |
| **War league:** CWL pages show no medals and no promotion, and the clan log no arrow | `_ROWS` in `utils/cwl_leagues.py`, `LEAGUE_TIERS` in `cogs/summary.py` and `CLAN_LEAGUES` in `cogs/_log_embeds.py`; for its badge, `CWL_LEAGUES` in `scripts/game_icons.py` |
| **Dates of seasons and events:** they begin and end at the wrong time | `SEASON_ANCHOR` in `.env` for seasons, `utils/seasons.py` for the rest, and the days of CWL for push events in `repos/push_events.py` |
| **Clan Games points:** wrong totals, rewards and check marks | `GAMES_PLAYER_CAP`, `GAMES_GOAL` and `GAMES_TIERS` in `repos/capital.py` |
| **Raid attacks:** reminders and to-do lists give the old number, and a clan's requirements can't ask for more than the old one | `RAID_BASE_ATTACKS` in `repos/reminders.py` and `repos/todo.py`, and `raid_attacks` in `repos/requirement_rules.py` |
| **Town Hall needed for raids and Clan Games:** reminders and to-do lists name accounts that can't take part yet, or miss some that can | `RAIDS_AND_GAMES_MIN_TH` in `repos/capital.py` |
| **Pictures:** names or signs instead of game icons | Run `scripts/game_icons.py` again, see [Game icons](#game-icons) |

## Privacy and policies

The [Terms of Service](terms-of-service.md) and [Privacy Policy](privacy-policy.md) in this
folder are for the hosted ClashHero bot. If you open your own copy to other servers, publish your
own and set `TERMS_URL`, `PRIVACY_URL` and `SUPPORT_URL` so `/about` links to them. Data retention
windows are set in `src/clashhero/services/privacy.py`, and the one for ClashHero's daily Legend
League I ranking in `src/clashhero/repos/ranks.py` (`FULL_RANK_DAYS`). Keep your privacy policy in
step with them.

ClashHero is unofficial fan content under
[Supercell's Fan Content Policy](https://supercell.com/en/fan-content-policy/). If you run your
own copy, follow that policy too and keep the disclaimer shown in `/help` and `/about`.
