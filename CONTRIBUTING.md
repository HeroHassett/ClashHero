# Contributing to ClashHero

Thanks for helping out. Bug reports, ideas and pull requests are all welcome. For anything big,
open an issue first so we can agree on the approach before you write the code.

## Development setup

You'll need [uv](https://docs.astral.sh/uv/) (it installs the right Python for you), a test
Discord bot and Clash of Clans API access. The [self-hosting guide](docs/self-hosting.md) covers
creating both.

```bash
git clone https://github.com/HeroHassett/ClashHero.git
cd ClashHero
uv sync
cp .env.example .env   # set DEV_GUILD_ID to your test server so commands appear instantly
uv run clashhero
```

Before opening a pull request:

```bash
uv run pytest
uv run ruff check . && uv run ruff format .
uv run python -m clashhero.commands_doc   # if you added or changed commands: regenerates docs/commands.md
```

## How the code is organized

```
src/clashhero/
  bot.py                Bot: Discord client, coc.py client, database, collector; loads every cog
  config.py             .env -> Config
  constants.py          Log types, live message kinds, role names
  events.py             Typed events dispatched by the collector (on_clash_* listeners)
  services/collector.py The only API poller: clans, players, wars, raids -> database + events
  services/snapshots.py Pure snapshot, diff and legend-inference logic
  services/battlelog.py Reading each player's battle log for ranked battles
  services/legend_days.py A player's legend days: which day a battle is on, each day's start and end
  services/outbox.py    Sending to log channels and maintaining live messages
  db/schema*.sql        Core tables plus one file per feature (loaded automatically)
  db/database.py        Core queries
  repos/                Feature queries and pure calculators
  cogs/                 One module per feature (files starting with _ are helpers)
  utils/                Seasons, tags, permission checks, clan/player resolution, formatting
tests/
```

To add a feature:

1. Create `cogs/<feature>.py` with a cog subclassing `BaseCog`. It's discovered automatically.
2. Put its tables in `db/schema_<feature>.sql` and its queries in `repos/<feature>.py`. Columns
   added to an existing table go in `db/columns_<feature>.py`, since `CREATE TABLE IF NOT EXISTS`
   never alters a table that's already there.
3. Listen to the collector's events instead of polling the API yourself.

Season boundaries live in `utils/seasons.py`: 28-day Legend I seasons and weekly ranked
tournaments both reset Monday 05:00 UTC, the legend day resets at 05:00 UTC, plus the raid weekend
and Clan Games windows.

## Style

- Python 3.11+, formatted and linted with ruff (line length 110).
- Keep logic that doesn't need Discord or the API in pure functions so it can be tested without
  either, and add tests for new behavior.
- Embed builders live in the `_*_embeds.py` helpers next to their cog.

## Game art

Don't commit Supercell's art. Icons go in the git-ignored `game-assets/` folder; see
[Game icons](docs/self-hosting.md#game-icons) in the self-hosting guide.
