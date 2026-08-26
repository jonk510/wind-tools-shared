"""
CSV export encoding — single source for "opens cleanly in Excel".

Excel (Windows, and Excel for Mac) does **not** assume UTF-8 when it opens a
`.csv` by double-click: without a byte-order mark it falls back to the system
ANSI codepage, so every non-ASCII character in the file turns to mojibake —
`°C` renders as `Â°C`, `—` as `â€”`, `×` as `Ã—`, `R²` as `RÂ²`.

The fix is one byte-order mark at the front of the file (encoding
`utf-8-sig`). Excel then decodes UTF-8 correctly; pandas/`csv` readers strip
the BOM automatically (`pd.read_csv` handles it, and `shared.csv_loader`
strips it explicitly), so nothing downstream needs to change.

Use `csv_bytes()` for every CSV handed to a user — `st.download_button`,
`zipfile.writestr`, or a file written to disk. Passing a `str` straight to
`st.download_button` encodes as plain UTF-8 with no BOM, which is exactly the
broken case, so always wrap it here.
"""

from __future__ import annotations

import io
from typing import Any

__all__ = ["CSV_ENCODING", "csv_bytes", "write_csv"]

#: Encoding for any CSV a user will open in Excel.
CSV_ENCODING = "utf-8-sig"


def csv_bytes(data: Any, header: str = "", **to_csv_kwargs: Any) -> bytes:
    """Return `data` as Excel-safe CSV bytes (UTF-8 with BOM).

    `data` may be:
      * a DataFrame / Series (rendered with `to_csv(**to_csv_kwargs)`),
      * an already-rendered CSV `str`,
      * `bytes` (decoded as UTF-8 first, so an existing plain-UTF-8 payload
        is re-encoded with the BOM rather than double-encoded).

    `header` is optional leading text (e.g. `#`-prefixed metadata lines); a
    trailing newline is added if it lacks one.
    """
    if isinstance(data, bytes):
        text = data.decode("utf-8-sig")
    elif isinstance(data, str):
        text = data
    else:
        buf = io.StringIO()
        data.to_csv(buf, **to_csv_kwargs)
        text = buf.getvalue()

    if header:
        if not header.endswith("\n"):
            header += "\n"
        text = header + text

    return text.encode(CSV_ENCODING)


def write_csv(data: Any, path, header: str = "", **to_csv_kwargs: Any) -> None:
    """Write `data` to `path` as Excel-safe CSV (see `csv_bytes`)."""
    with open(path, "wb") as fh:
        fh.write(csv_bytes(data, header=header, **to_csv_kwargs))
