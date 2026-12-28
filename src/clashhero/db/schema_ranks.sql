-- Global player ranks (repos/ranks.py). The Clash API only publishes the global top 200, so only
-- players in it have a rank here; everyone else simply has no row.

-- The latest fetch of the global ranking (replaced as a whole each time).
CREATE TABLE IF NOT EXISTS player_ranks (
    player_tag TEXT    PRIMARY KEY,
    rank       INTEGER NOT NULL,
    trophies   INTEGER NOT NULL,
    fetched_at TEXT    NOT NULL
);

-- Rank per legend day: overwritten by every fetch during the day, so after the 05:00 UTC reset it
-- holds the rank from the last fetch before it (the end-of-day rank).
CREATE TABLE IF NOT EXISTS legend_day_ranks (
    player_tag TEXT    NOT NULL,
    legend_day TEXT    NOT NULL,
    rank       INTEGER NOT NULL,
    trophies   INTEGER NOT NULL,
    PRIMARY KEY (player_tag, legend_day)
);

-- Country leaderboards: each country's top 200 (players who set that country in-game). A player
-- is in at most one country's ranking; replaced country by country on each fetch.
CREATE TABLE IF NOT EXISTS player_country_ranks (
    player_tag   TEXT    PRIMARY KEY,
    location_id  INTEGER NOT NULL,
    country_code TEXT    NOT NULL,
    country_name TEXT    NOT NULL,
    rank         INTEGER NOT NULL,
    trophies     INTEGER NOT NULL,
    fetched_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_country_ranks_location ON player_country_ranks (location_id);

-- Each player's country, as last seen in a country's top 200 (the only way the API tells it),
-- kept after they drop out of it: for their flag on the cards and /player.
CREATE TABLE IF NOT EXISTS player_countries (
    player_tag   TEXT PRIMARY KEY,
    country_code TEXT NOT NULL,
    country_name TEXT NOT NULL,
    seen_at      TEXT NOT NULL
);

-- Final global rankings of finished Legend I seasons (GET /leagues/{legend}/seasons/{id}): every
-- ranked player's finishing rank and trophies. Stored once two looks in a row agree on a complete
-- list, and replaced if the game corrects it within two days of the season's end. One that never
-- looks complete is stored as it is after a week.
CREATE TABLE IF NOT EXISTS season_finishes (
    season_id  TEXT    NOT NULL,  -- the API's id, e.g. "v2-2026-10-26T05:00:00Z"
    player_tag TEXT    NOT NULL,
    rank       INTEGER NOT NULL,
    trophies   INTEGER NOT NULL,
    PRIMARY KEY (season_id, player_tag)
);
CREATE INDEX IF NOT EXISTS idx_season_finishes_player ON season_finishes (player_tag);

-- ClashHero's own daily Legend I ranking: every known Legend I player's trophies, read just before
-- the 05:00 UTC reset and ranked (the API publishes only the top 200 each day). Kept ~60 days. Read twice
-- more after it for what the day ended with; the first count is then in before_reset (columns_ranks.py).
-- rank 0: hasn't played this season, so nobody is ranked behind them. Equal trophies get the middle of
-- their places, or the game's own order within its top 200 (repos/ranks.py).
CREATE TABLE IF NOT EXISTS legend_day_full_ranks (
    player_tag TEXT    NOT NULL,
    legend_day TEXT    NOT NULL,
    rank       INTEGER NOT NULL,
    trophies   INTEGER NOT NULL,
    PRIMARY KEY (player_tag, legend_day)
);
CREATE INDEX IF NOT EXISTS idx_full_ranks_day ON legend_day_full_ranks (legend_day);
