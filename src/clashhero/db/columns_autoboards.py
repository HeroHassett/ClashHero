"""Columns added to the scheduled boards after they first shipped (see Database._add_missing_columns)."""

COLUMNS = [
    # 1: the last post couldn't be sent, e.g. without the right to write in the channel.
    ("autoboards", "failed", "INTEGER"),
]
