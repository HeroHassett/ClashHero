-- Servers the bot was found to no longer be in at startup. Their data is purged right away; if most
-- servers seem gone at once, it waits here for a week in case the bot is back in them by then.
CREATE TABLE IF NOT EXISTS guild_departures (
    guild_id   INTEGER PRIMARY KEY,
    noticed_at TEXT NOT NULL
);
