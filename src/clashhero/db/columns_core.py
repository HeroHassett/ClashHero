"""Columns added to core tables after they first shipped (see Database._add_missing_columns)."""

COLUMNS = [
    # Ranked battles from the player battle log (NULL for battles inferred from trophy changes).
    ("legend_events", "battle_type", "TEXT"),
    ("legend_events", "opponent_tag", "TEXT"),
    ("legend_events", "opponent_name", "TEXT"),
    ("legend_events", "opponent_th", "INTEGER"),
    ("legend_events", "stars", "INTEGER"),
    ("legend_events", "destruction", "INTEGER"),
    ("legend_events", "army_share_code", "TEXT"),
    ("legend_events", "battle_time", "TEXT"),
    # Both clans' names and badges, for the war logs.
    ("wars", "clan_name", "TEXT"),
    ("wars", "clan_badge_url", "TEXT"),
    ("wars", "opponent_badge_url", "TEXT"),
    # Roster scoring: account strength and lifetime CWL stars, refreshed on every player poll.
    ("players", "hero_pct", "REAL"),  # hero levels / their max at this Town Hall (0..1)
    ("players", "rushed_pct", "REAL"),  # levels missing below the previous Town Hall's max (0..1)
    ("players", "cwl_stars_total", "INTEGER"),  # "War League Legend" achievement value
    # The clan's read before the one that noticed a join or leave: a long hole between the two hides
    # when it happened (NULL: not recorded, or the clan's first read).
    ("clan_membership_events", "last_read", "TEXT"),
]
