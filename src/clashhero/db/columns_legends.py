"""Columns added to the legend tables after they first shipped."""

COLUMNS = [
    # Remind the subscriber an hour before the legend day (or ranked week) ends if attacks are left.
    ("legend_subscriptions", "day_end_reminder", "INTEGER NOT NULL DEFAULT 0"),
]
