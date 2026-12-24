"""Columns added to the push event tables after they first shipped (see Database._add_missing_columns)."""

COLUMNS = [
    # Whether the winners' post says that a missed CWL attack can still cost a prize: after the CWL
    # check it's out of date. NULL: posted before the bot noted it.
    ("push_events", "cwl_noted", "INTEGER"),
]
