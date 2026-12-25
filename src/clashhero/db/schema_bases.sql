-- Base layouts a server keeps, their posts, and when each was used in the current CWL.

CREATE TABLE IF NOT EXISTS war_bases (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    town_hall  INTEGER NOT NULL,
    type       TEXT    NOT NULL DEFAULT 'war',   -- war | cwl | legend | farming | hybrid | fun
    link       TEXT,                             -- in-game copy link
    image_url  TEXT,
    notes      TEXT,
    added_by   INTEGER NOT NULL,
    channel_id INTEGER,                          -- last /bases post
    message_id INTEGER,
    added_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (guild_id, name COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS base_usages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    base_id    INTEGER NOT NULL REFERENCES war_bases (id) ON DELETE CASCADE,
    season_id  TEXT    NOT NULL,                 -- CWL season "YYYY-MM"
    war_round  INTEGER,
    player_tag TEXT,
    used_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_base_usages_season ON base_usages (season_id, base_id);

CREATE TABLE IF NOT EXISTS base_settings (
    guild_id INTEGER PRIMARY KEY,
    voting   INTEGER NOT NULL DEFAULT 1
);

-- A base's screenshot, kept here because the link to a slash command's attachment expires after a
-- day or so; posts attach the file again. Its own table so listing bases doesn't load images.
CREATE TABLE IF NOT EXISTS base_images (
    base_id  INTEGER PRIMARY KEY REFERENCES war_bases (id) ON DELETE CASCADE,
    filename TEXT    NOT NULL,
    data     BLOB    NOT NULL
);

-- CWL base layouts: per-clan settings, the bases handed out each round, and who got which.
CREATE TABLE IF NOT EXISTS cwl_base_settings (
    guild_id                INTEGER NOT NULL,
    clan_tag                TEXT    NOT NULL,
    enabled                 INTEGER NOT NULL DEFAULT 0,
    delivery                TEXT    NOT NULL DEFAULT 'dm',   -- dm | channel | both
    channel_id              INTEGER,
    swap_every              INTEGER NOT NULL DEFAULT 1,      -- rounds between scheduled swaps
    only_three_starred      INTEGER NOT NULL DEFAULT 0,
    reminders               INTEGER NOT NULL DEFAULT 1,
    auto_send               INTEGER NOT NULL DEFAULT 1,
    auto_send_after_minutes INTEGER NOT NULL DEFAULT 180,
    reuse_when_out          INTEGER NOT NULL DEFAULT 0,
    updated_by              INTEGER,
    updated_at              TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (guild_id, clan_tag)
);

CREATE TABLE IF NOT EXISTS cwl_base_rounds (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    clan_tag         TEXT    NOT NULL,
    season_id        TEXT    NOT NULL,                       -- CWL season "YYYY-MM"
    round_no         INTEGER NOT NULL,
    war_tag          TEXT,
    locks_at         TEXT,                                   -- battle start (ISO-8601 UTC)
    prepared_at      TEXT,
    sent_at          TEXT,
    panel_channel_id INTEGER,
    panel_message_id INTEGER,
    recorded_at      TEXT,                                   -- when its usage was recorded (battle start)
    pending_notices  TEXT,                                   -- out-of-fresh Town Halls still to announce ("16,15")
    UNIQUE (guild_id, clan_tag, season_id, round_no)
);

CREATE TABLE IF NOT EXISTS cwl_base_assignments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id      INTEGER NOT NULL REFERENCES cwl_base_rounds (id) ON DELETE CASCADE,
    player_tag    TEXT    NOT NULL,
    player_name   TEXT,
    town_hall     INTEGER,
    base_id       INTEGER REFERENCES war_bases (id) ON DELETE SET NULL,
    reason        TEXT,           -- initial | schedule | three_star | leader | deleted | kept | unknown | paused
    status        TEXT,           -- draft | sent | set | kept | withdrawn
    reused        INTEGER NOT NULL DEFAULT 0,
    three_starred INTEGER NOT NULL DEFAULT 0,
    sent_at       TEXT,
    set_at        TEXT,
    reminded_at   TEXT,
    delivered_via TEXT,
    dm_message_id INTEGER,
    UNIQUE (round_id, player_tag)
);
