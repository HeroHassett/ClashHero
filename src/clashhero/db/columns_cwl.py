"""Columns added for CWL rounds after the war tables first shipped (see Database._add_missing_columns)."""

COLUMNS = [
    # How many rounds the CWL has that a war belongs to: 7, or 5 in a group of six clans. NULL on
    # rounds stored before the bot noted it, and on other wars.
    ("wars", "cwl_round_count", "INTEGER"),
]
