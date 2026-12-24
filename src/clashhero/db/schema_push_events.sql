-- Push events (/pushevent): prizes for a clan's best Legend I finishes of a season
-- (repos/push_events.py). created_by and updated_by are the only Discord users in these tables; the
-- privacy cleanup finds them by those names, so no other column may hold one, lists of winners included.

CREATE TABLE IF NOT EXISTS push_events (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id           INTEGER NOT NULL,
    clan_tag           TEXT    NOT NULL,
    season_id          TEXT    NOT NULL,              -- the day the season starts (utils/seasons.py)
    days_required      INTEGER NOT NULL,              -- daily resets to be in the clan for
    clan_prizes        TEXT    NOT NULL,              -- by place in the clan, as understood (JSON)
    rank_prizes        TEXT    NOT NULL,              -- by global rank, as understood (JSON)
    clan_text          TEXT    NOT NULL DEFAULT '',   -- both as typed: only to fill the form with
    rank_text          TEXT    NOT NULL DEFAULT '',
    note               TEXT,
    cwl_check          INTEGER NOT NULL DEFAULT 1,    -- look for missed attacks after the next CWL
    history_from       TEXT,                          -- since when the clan was read, when created
    channel_id         INTEGER NOT NULL,              -- the standings and the winners
    message_id         INTEGER,
    leaders_channel_id INTEGER NOT NULL,
    leaders_message_id INTEGER,
    winners_channel_id INTEGER,
    winners_message_id INTEGER,
    posted             TEXT,                          -- the winners as last posted (JSON)
    winners_changed_at TEXT,                          -- when other winners last replaced those (NULL: never)
    results_shown      TEXT,                          -- the winners in the leaders' post (NULL: not sent)
    results_changed_at TEXT,                          -- when a corrected ranking last changed those
    results_before     TEXT,                          -- the winners in the first results (JSON)
    cwl_sent           INTEGER NOT NULL DEFAULT 0,
    created_by         INTEGER NOT NULL,
    created_at         TEXT    NOT NULL,
    updated_by         INTEGER,                       -- who edited it last (NULL: nobody yet)
    updated_at         TEXT,
    UNIQUE (guild_id, clan_tag, season_id)            -- pressing Post it twice can't make two
);

CREATE TABLE IF NOT EXISTS push_event_players (
    event_id   INTEGER NOT NULL REFERENCES push_events (id) ON DELETE CASCADE,
    player_tag TEXT    NOT NULL,
    name       TEXT    NOT NULL,                      -- when added
    decision   TEXT,                                  -- count | skip; NULL: the rules decide
    reason     TEXT,                                  -- for leaders only
    updated_by INTEGER NOT NULL,                      -- who decided, or else added them
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (event_id, player_tag)
);
