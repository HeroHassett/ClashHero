-- What clans ask of their members. updated_by and added_by are the only Discord users in here: the privacy
-- cleanup finds them by those names, so the rules themselves may never hold one.

CREATE TABLE IF NOT EXISTS clan_requirements (
    guild_id        INTEGER NOT NULL,
    clan_tag        TEXT    NOT NULL,
    rules           TEXT    NOT NULL DEFAULT '{}', -- {rule: value} (JSON), see repos/requirement_rules.py
    channel_id      INTEGER,                       -- the leaders' channel (NULL: only by command)
    posts           TEXT    NOT NULL,              -- what the bot posts there by itself, with commas
    reported_season TEXT,                          -- the last season whose report went out, or needn't
    created_at      TEXT    NOT NULL,
    updated_by      INTEGER NOT NULL,              -- 0: asked for their data to be deleted
    updated_at      TEXT    NOT NULL,
    PRIMARY KEY (guild_id, clan_tag)
);

-- Accounts the rules aren't for, or not all of them. Each season is one to be left out of by itself.
CREATE TABLE IF NOT EXISTS clan_requirement_skips (
    guild_id   INTEGER NOT NULL,
    clan_tag   TEXT    NOT NULL,
    player_tag TEXT    NOT NULL,
    what       TEXT    NOT NULL,                   -- all | join: taken in although they're below those rules
    until      TEXT,                               -- the end of a season (NULL: for good)
    added_by   INTEGER NOT NULL,
    added_at   TEXT    NOT NULL,                   -- with an end, it counts from then on
    PRIMARY KEY (guild_id, clan_tag, player_tag, what, added_at)
);

-- What the leaders were told already, so they hear of it once.
CREATE TABLE IF NOT EXISTS clan_requirement_notes (
    guild_id   INTEGER NOT NULL,
    clan_tag   TEXT    NOT NULL,
    player_tag TEXT    NOT NULL,
    what       TEXT    NOT NULL,                   -- "join" and when they did, or a rule and its season
    told_at    TEXT    NOT NULL,
    PRIMARY KEY (guild_id, clan_tag, player_tag, what)
);
