"""CSV files people download (/export, /roster export)."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Sequence
from typing import Any

# A cell starting with one of these is run as a formula by Excel, LibreOffice and Google Sheets
# (a player could name themselves "=HYPERLINK(...)").
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
# What Windows, macOS or Linux don't take in a file name.
_NOT_IN_FILE_NAMES = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')


def csv_name(title: str, fallback: str) -> str:
    """The file name for a CSV file called ``title`` (``fallback`` when no file can be called that)."""
    return f"{_NOT_IN_FILE_NAMES.sub('-', title).strip(' .-') or fallback}.csv"


def safe_cell(value: Any) -> Any:
    """``value`` for a CSV cell: None as empty, and text that a spreadsheet would run as a
    formula quoted with a leading ' (numbers are left alone, so negative numbers stay numbers)."""
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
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
