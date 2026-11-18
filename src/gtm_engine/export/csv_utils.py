"""CSV formatting and spreadsheet-safety helpers."""

from __future__ import annotations

import csv
from io import StringIO
from typing import Iterable, Mapping, Sequence


_FORMULA_CHARACTERS = "=+@-"


def safe_cell(value: object) -> str:
    """Render a cell without allowing user-controlled text to become a formula."""
    if value is None:
        return ""
    rendered = str(value)
    first_nonspace = rendered.lstrip()
    if (first_nonspace and first_nonspace[:1] in _FORMULA_CHARACTERS
            or rendered[:1] in {"\t", "\r", "\n", "\ufeff"}):
        return "'" + rendered
    return rendered


def encode_csv(headers: Sequence[str], rows: Iterable[Mapping[str, object]]) -> bytes:
    """Serialize a stable UTF-8-with-BOM Excel-compatible CSV payload."""
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="raise", quoting=csv.QUOTE_MINIMAL,
                            lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({header: safe_cell(row.get(header)) for header in headers})
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")
