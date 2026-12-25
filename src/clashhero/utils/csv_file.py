"""CSV files people download (/export, /roster export)."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

# A cell starting with one of these is run as a formula by Excel, LibreOffice and Google Sheets
# (a player could name themselves "=HYPERLINK(...)").
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
# What Windows, macOS or Linux don't take in a file name.
_NOT_IN_FILE_NAMES = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_ROUNDED = 10**15  # Excel keeps 15 digits of a number, which would change the last ones of a Discord id


def csv_name(title: str, fallback: str) -> str:
    """The file name for a CSV file called ``title`` (``fallback`` when no file can be called that)."""
    return f"{_NOT_IN_FILE_NAMES.sub('-', title).strip(' .-') or fallback}.csv"


def csv_time(stored: str | None) -> str | None:
    """A stored time as spreadsheets read one, in UTC: "2026-12-25 05:52". Whatever isn't a time stays as
    it is."""
    if not stored:
        return None
    try:
        at = datetime.fromisoformat(stored)
    except ValueError:
        return stored
    return f"{at.astimezone(UTC) if at.tzinfo else at:%Y-%m-%d %H:%M}"


def safe_cell(value: Any) -> Any:
    """``value`` for a CSV cell: None as empty, and quoted with a leading ' what a spreadsheet would
    change: text it would run as a formula, and a number too long for it (the others are left alone, so
    negative numbers stay numbers)."""
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    if isinstance(value, int) and value >= _ROUNDED:
        return f"'{value}"
    return value


def to_csv(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> bytes:
    """A CSV file (UTF-8 with a BOM so Excel reads player names right) safe to open in a
    spreadsheet."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        w.writerow([safe_cell(v) for v in r])
    return buf.getvalue().encode("utf-8-sig")
