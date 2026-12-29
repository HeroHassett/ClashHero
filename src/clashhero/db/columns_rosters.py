"""Roster columns added after the tables first shipped (auto-ping, group rules, placements)."""

COLUMNS = [
    # Ping unregistered clan members this many hours before start_time / end_time (NULL = off).
    ("rosters", "autoping_start_hours", "REAL"),
    ("rosters", "autoping_end_hours", "REAL"),
    ("rosters", "autoping_message", "TEXT"),
    ("rosters", "autoping_channel_id", "INTEGER"),
    # The start_time / end_time value last pinged for, so each window pings once. Editing the
    # roster's time re-arms the ping.
    ("rosters", "autoping_start_sent", "TEXT"),
    ("rosters", "autoping_end_sent", "TEXT"),
    # Only roster managers can put players in this group (e.g. a CWL roster's Confirmed).
    ("roster_groups", "managers_only", "INTEGER NOT NULL DEFAULT 0"),
    # A roster manager chose this signup's group, so the player signing up again can't change it.
    ("roster_members", "placed_by_manager", "INTEGER NOT NULL DEFAULT 0"),
    # How /roster suggest weighs its factors (repos/roster_weights.py); NULL = the category default.
    ("rosters", "scoring_preset", "TEXT"),
    ("rosters", "scoring_weights", "TEXT"),  # JSON {factor: percent}, adds up to 100
    # A roster manager locked this signup: suggestions and Apply never move it.
    ("roster_members", "locked", "INTEGER NOT NULL DEFAULT 0"),
    # In a group that managers fill: the last group they were in that players can choose, so what they
    # said about their availability isn't lost (NULL = not known).
    ("roster_members", "answer_group_id", "INTEGER REFERENCES roster_groups (id) ON DELETE SET NULL"),
    # After every Apply lineup, players who weren't picked go on to the next clan's CWL roster.
    ("guild_settings", "roster_pass_on", "INTEGER NOT NULL DEFAULT 0"),
]
