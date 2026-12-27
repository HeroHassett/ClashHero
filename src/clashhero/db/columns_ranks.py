"""Columns added to the ranking tables after they first shipped (see Database._add_missing_columns)."""

COLUMNS = [
    # The player's ranked league in a country leaderboard ("Legend I", ...): finds Legend I players
    # for the daily full ranking.
    ("player_country_ranks", "league", "TEXT"),
    # The count that ClashHero's nightly ranking read before the reset, from when ``trophies`` is what the
    # day ended with after it. NULL: nobody has looked yet, and ``trophies`` is that count.
    ("legend_day_full_ranks", "before_reset", "INTEGER"),
]
