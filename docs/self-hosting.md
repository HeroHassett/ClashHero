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
   nicknames and roster roles need it.
3. Invite the bot with the `bot` and `applications.commands` scopes and these permissions: View
   Channels, Send Messages, Embed Links, Attach Files, Read Message History, Add Reactions, Use
   External Emojis, Mention Everyone (for reminder role pings), Manage Roles and Manage Nicknames.

## 2. Get Clash of Clans API access

Sign up at <https://developer.clashofclans.com>. ClashHero only uses the official API and never
signs in to a game account. Then choose one:

- **Developer login (recommended).** Put the developer-portal email and password in `COC_EMAIL`
  and `COC_PASSWORD`. The bot creates an API key for whatever IP it runs on, so a changing home IP
  is fine.
- **Your own key.** Create a key that allows your machine's public IP and put its token in
  `COC_API_TOKENS`. The key stops working if your IP changes.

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
| `CLAN_POLL_SECONDS`, `PLAYER_POLL_SECONDS`, `WAR_POLL_SECONDS`, `RAID_POLL_SECONDS` | How often the API is checked. Keep players at about 60 seconds to separate legend battles |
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

## Backups

The database is a single SQLite file. With Docker it lives in the `clashhero-data` volume at
`/app/data/clashhero.db`; copy it out of the container to back it up. Without Docker it's at
`DATABASE_PATH` (default `data/clashhero.db`).

## Game icons

ClashHero shows game icons as Discord app emojis, with plain-text fallbacks when one is missing.

- **Official icons** from the API (league tiers, clan and player labels) are uploaded automatically
  the first time the bot starts.
- **Game art** (troops, heroes, pets, spells, equipment, Town Halls, resources) isn't in the API.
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
  icons straight from disk.

Supercell's art is used under its [Fan Content Policy](https://supercell.com/en/fan-content-policy/)
and isn't republished in the repository.

## Keeping up with game updates

Clash of Clans changes often: new Town Halls, new ranked tiers, new troop levels. ClashHero is
built to keep running through updates rather than break:

- Unknown troops, heroes, equipment or Town Hall levels don't stop data collection. A player or
  clan that can't be processed is logged once and skipped; everyone else keeps updating.
- Ranked league tiers are loaded from the API at startup, so new tiers are recognised.
- Unknown battle log types are logged once. If trophies move without a recognised ranked battle,
  the battle is recorded from the trophy change after 30 minutes.
- Starting up during maintenance waits for the API instead of exiting.
- coc.py's bundled game data (max levels per Town Hall) can lag behind the game. `/player upgrades`
  falls back to the API's overall max for units it doesn't cover, and `/player rushed` skips them.

After an update, once maintenance ends, run the compatibility check:

```bash
docker compose exec clashhero clashhero-check   # or: uv run clashhero-check
```

It makes a few real API calls and lists anything this version doesn't recognise: new tiers,
battle types, units missing from coc.py's data, or a season schedule change. Then:

1. Watch the logs for "Skipping ..." or "Unknown ..." warnings.
2. If a newer coc.py is out, update it and rebuild:
   `uv lock --upgrade-package coc.py && docker compose up -d --build`
3. If ranked rules changed (battle caps, tracked tiers), edit `src/clashhero/utils/ranked.py`. If
   the season schedule moved, set `SEASON_ANCHOR` in `.env`.

Command options that take a Town Hall already accept up to Town Hall 20.

## Privacy and policies

The [Terms of Service](terms-of-service.md) and [Privacy Policy](privacy-policy.md) in this
folder are for the hosted ClashHero bot. If you open your own copy to other servers, publish your
own and set `TERMS_URL`, `PRIVACY_URL` and `SUPPORT_URL` so `/about` links to them. Data retention
windows are set in `src/clashhero/services/privacy.py`; keep your privacy policy in step with them.

ClashHero is unofficial fan content under
[Supercell's Fan Content Policy](https://supercell.com/en/fan-content-policy/). If you run your
own copy, follow that policy too and keep the disclaimer shown in `/help` and `/about`.
