"""Base-layout columns added after the tables first shipped (CWL base layouts)."""

COLUMNS = [
    # Clan-castle troops to request with this base, e.g. "2 Ice Golems".
    ("war_bases", "cc_troops", "TEXT"),
    # The clan the base was used in, so CWL freshness is tracked per clan. NULL on older rows.
    ("base_usages", "clan_tag", "TEXT"),
]
