"""
Self-check regression tests for the wind-tools shared library.

Run from the repo root with:

    python tests/self_check.py

Offline — no network. Exits non-zero on any failure. This library is the
foundation of all 11 deployed tools, so a regression here breaks everything;
these lock the pure-logic helpers.
"""

import io
import os
import sys
import traceback

# This repo IS the `shared` package (root-mapped via package-dir), so its PARENT
# directory must be on the path to `import shared.*`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

FAILURES: list[str] = []


def check(name):
    def wrap(fn):
        try:
            fn()
            print(f"  PASS  {name}")
        except Exception:
            FAILURES.append(name)
            print(f"  FAIL  {name}")
            traceback.print_exc()
        return fn
    return wrap


@check("csv_loader: BOM strip + delimiter auto-detect (comma/semicolon/tab)")
def _():
    from shared.csv_loader import load_csv
    # UTF-8 BOM + comma
    d1 = load_csv(b"\xef\xbb\xbfX,Y\n1,2\n3,4")
    assert list(d1.columns) == ["X", "Y"] and d1.shape == (2, 2)
    # semicolon
    d2 = load_csv(b"X;Y\n1;2")
    assert list(d2.columns) == ["X", "Y"] and int(d2.iloc[0]["Y"]) == 2
    # tab
    d3 = load_csv(b"X\tY\n5\t6")
    assert list(d3.columns) == ["X", "Y"] and int(d3.iloc[0]["X"]) == 5


@check("csv_loader: file-like source is rewound after read")
def _():
    from shared.csv_loader import load_csv
    buf = io.BytesIO(b"A,B\n1,2")
    load_csv(buf)
    assert buf.tell() == 0, "source not rewound — a second read would fail"


@check("timezone_lookup: known coordinates and international-waters fallback")
def _():
    from shared.timezone_lookup import get_timezone
    try:
        import timezonefinder  # noqa: F401
    except ImportError:
        return  # optional dependency absent — skip
    assert get_timezone(-31.95, 115.86) == "Australia/Perth"
    assert get_timezone(-34.93, 138.60) == "Australia/Adelaide"
    # Mid-Atlantic: timezonefinder ≥6 covers oceans with Etc/GMT± zones;
    # older versions return None and the wrapper falls back. Accept either.
    tz = get_timezone(0.0, -30.0, fallback="UTC")
    assert tz == "UTC" or tz.startswith("Etc/GMT"), tz


@check("epsg_selector: MGA presets are valid, distinct EPSG codes")
def _():
    from shared.epsg_selector import _MGA_PRESETS
    codes = list(_MGA_PRESETS.values())
    assert len(codes) == len(set(codes)), "duplicate EPSG codes in presets"
    # GDA94 MGA zones are 283xx; WGS84 is 4326
    for c in codes:
        assert c == 4326 or 28349 <= c <= 28356, c


@check("wtg_presets: loader returns a dict without raising")
def _():
    from shared.wtg_presets import load_wtg_presets
    presets = load_wtg_presets()
    assert isinstance(presets, dict)


@check("style: apply_theme / page_header / plotly_dark_layout are importable")
def _():
    from shared import style
    for fn in ("apply_theme", "page_header", "plotly_dark_layout"):
        assert callable(getattr(style, fn)), fn


@check("fulcrum subpackage imports (packaging sanity)")
def _():
    import shared.fulcrum  # noqa: F401
    from shared.fulcrum import load_fulcrum_wind, wind_speed_series  # noqa: F401


@check("acoustics: engine imports and basic ISO 9613-2 sanity")
def _():
    import numpy as np
    from shared.acoustics import (
        OCTAVE_BANDS, overall_lwa, third_oct_to_octave, compute_noise_grid,
    )
    assert len(OCTAVE_BANDS) == 8
    # flat 100 dB across 8 octave bands → overall Lw,A well above any band
    lw = {f: 100.0 for f in OCTAVE_BANDS}
    assert 100.0 < overall_lwa(lw) < 115.0
    # 0.0 band entries are no-data, must not inject phantom energy
    lw0 = {**lw, 63: 0.0}
    assert overall_lwa(lw0) <= overall_lwa(lw)
    # tiny grid run: one turbine, flat terrain, finite output
    xi = np.linspace(-500.0, 500.0, 5)
    xx, yy = np.meshgrid(xi, xi)
    grid = compute_noise_grid(
        np.array([[0.0, 0.0]]), np.array([0.0]), lw, 100.0,
        xx, yy, np.zeros_like(xx))
    assert np.all(np.isfinite(grid))
    assert callable(third_oct_to_octave)


@check("windpro_park: engine imports and builds a cover-only deck")
def _():
    from shared.windpro_park import (
        DEFAULT_LOSSES, _ordinal, _min_spacing_d, apply_losses, build,
    )
    assert _ordinal(1) == "1st" and _ordinal(12) == "12th"
    # multiplicative loss chain (park_yield → p50); None losses skipped
    d = {"park_yield_mwh": 1000.0}
    apply_losses(d, {"Availability loss [%]": 10.0, "Electrical loss [%]": None})
    assert abs(d["p50_aep_mwh"] - 900.0) < 1e-9
    # zero-PDF build must not crash (cover-only deck), returns PPTX bytes
    data = build([], template_path=None, cover_title="T", cover_subtitle="S")
    assert isinstance(data, (bytes, bytearray)) and data[:2] == b"PK"


@check("csv_export: Excel-safe CSV bytes carry the UTF-8 BOM")
def _():
    import pandas as pd
    from shared.csv_export import csv_bytes, CSV_ENCODING
    BOM = b"\xef\xbb\xbf"
    assert CSV_ENCODING == "utf-8-sig"
    # DataFrame with a degree sign in a column name
    df = pd.DataFrame({"Temp \u00b0C": [1.0], "Dir \u00b0": [90.0]})
    out = csv_bytes(df, index=False)
    assert out.startswith(BOM)
    assert out.decode("utf-8-sig").splitlines()[0] == "Temp \u00b0C,Dir \u00b0"
    # str payload gets the BOM prepended, header lines land first
    out = csv_bytes("a,b\n1,2\n", header="# R\u00b2 \u00d7 \u2014")
    txt = out.decode("utf-8-sig")
    assert out.startswith(BOM) and txt.startswith("# R\u00b2 \u00d7 \u2014\n")
    # bytes payload is re-encoded, never double-encoded
    assert csv_bytes("\u00b0C\n".encode("utf-8")) == BOM + "\u00b0C\n".encode("utf-8")
    assert csv_bytes(BOM + "\u00b0C\n".encode("utf-8")).count(BOM) == 1


print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED: {', '.join(FAILURES)}")
    sys.exit(1)
print("All self-checks passed.")
