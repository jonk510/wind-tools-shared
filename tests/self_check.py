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


@check("windpro_park: per-WTG rows parse in plain, other-losses and curtailed layouts")
def _():
    from shared.windpro_park import _parse_wtg_row, _is_curtailed
    # Format B — numbered WTG, merged "1Yes", Result wake free reduced
    r = _parse_wtg_row(
        "1Yes VESTAS V136-3.6-3,600 3,600 136.0 84.0 USER V136 17,397.9 9.5 8.0 7.6",
        has_other_losses=False, has_curtailment=False)
    assert r and r["wtg_num"] == 1 and r["net_mwh"] == 17397.9
    assert r["wake_loss_pct"] == 9.5 and r["curtailment_pct"] == 0.0
    # Format A — two MWh columns (other losses)
    r = _parse_wtg_row(
        "12Yes VESTAS V136-3.6-3,600 3,600 136.0 84.0 USER V136 16,900.0 17,500.0 6.1 8.1 7.7",
        has_other_losses=True, has_curtailment=False)
    assert r and r["net_mwh"] == 16900.0 and r["wake_free_mwh"] == 17500.0
    # Format C — named WTG, curtailment column (noise-reduced modes)
    line = ("WT01 Yes ENVISION EN-182/7.8-7,800 7,800 181.1 159.0 USER "
            "EN-182/7.8 SSPC: TTWF Mode N01/N02 35,352.6 0.6 8.4 9.62 9.08")
    r = _parse_wtg_row(line, has_other_losses=False, has_curtailment=True)
    assert r and r["wtg_num"] == 1 and r["net_mwh"] == 35352.6
    assert r["curtailment_pct"] == 0.6 and r["wake_loss_pct"] == 8.4
    assert r["free_ws"] == 9.62 and r["reduced_ws"] == 9.08
    # header detection missed → fallback layout still reads it correctly
    r2 = _parse_wtg_row(line, has_other_losses=False, has_curtailment=False)
    assert r2 == r
    # non-rows ignored
    assert _parse_wtg_row("WT01 New 115.45° E -29.87° N 270.0", False, True) is None
    assert _is_curtailed({"curtailment_loss_pct": 1.5})
    assert not _is_curtailed({"curtailment_loss_pct": 0.0}) and not _is_curtailed({})


@check("windpro_park: curtailment appendix data (sectors, types, rule hours)")
def _():
    from shared.windpro_park import _extract_curtailment, _mode_labels
    prod = "\n".join([
        "Sector 0 N 1 NNE 2 ENE 3 E Total",
        "-Decrease due to curtailments [MWh] 10.0 20.0 30.0 40.0 100.0",
        "Noise [MWh] 10.0 20.0 30.0 40.0 100.0",
        "-Decrease due to wake losses [MWh] 1.0 1.0 1.0 1.0 4.0",
        "-Decrease due to curtailments [%] 1.0 2.0 3.0 4.0 2.5",
        "Noise [%] 1.0 2.0 3.0 4.0 2.5",
        "Decrease due to wake losses [%] 5.0 5.0 5.0 5.0 5.0",
    ])
    rules = "\n".join([
        "PARK - Curtailment assumptions",
        "WT01Noise 1 1 Noise EN-182 SSPC: Mode N01/N02 Time [22:00;09:00], WS [2.5;8.5], Wdir [5;15] 0 0 0",
        "WT01Noise 2 2 Noise EN-182 SSPC: Mode N04 Time [22:00;09:00], WS [8.5;9.5], Wdir [5;15] 40 0 0",
        "WT02Noise 1 1 Noise EN-182 SSPC: Mode N03 Time [22:00;09:00], WS [9.5;12.5], Wdir [5;15] 20 0 0",
    ])
    full = "Scaling factor from 20.0 years to 1 year: 0.050\n" + rules
    c = _extract_curtailment({1: rules}, prod, full)
    assert c["sectors"] == ["N", "NNE", "ENE", "E"]
    assert c["sector_pct"] == [1.0, 2.0, 3.0, 4.0]
    assert c["by_type"] == {"Noise": (100.0, 2.5)}
    assert c["modes"] == ["N03", "N04"]            # base mode (0 applied) dropped
    assert c["hours"] == {1: {"N04": 2.0}, 2: {"N03": 1.0}}
    assert c["time_windows"] == ["22:00–09:00"]
    assert _mode_labels(["A B Mode N03", "A B Mode N04"]) == {
        "A B Mode N03": "N03", "A B Mode N04": "N04"}


@check("windpro_park: generation-profile appendix data (monthly, diurnal, roses)")
def _():
    from shared.windpro_park import _extract_profiles
    row = lambda h, v, tot=None: (f"{h} " + " ".join([f"{v:,.1f}"] * 12)
                                  + f" {(v * 12 if tot is None else tot):,.1f}")
    tv = "\n".join(["PARK - Time varying AEP", "Hour/Month 1 2 3 4 5 6 7 8 9 10 11 12 Grand Total", "[MWh]"]
                   + [row(h, 1000.0) for h in range(24)] + [row("Grand Total", 24000.0),
                   "Hour/Month 1 2 3 4 5 6 7 8 9 10 11 12 Grand Total", "[MW]"]
                   + [row(h, 100.0 + h, tot=100.0 + h) for h in range(24)])  # MW: total col = mean
    wind = "\n".join(["PARK - Wind Data Analysis"]
                     + [f" {i} {s} {8.0 + i} 7.0 {f}" for i, (s, f) in
                        enumerate(zip(["N", "NNE", "ENE", "E", "ESE", "SSE", "S", "SSW",
                                       "WSW", "W", "WNW", "NNW"],
                                      [5, 5, 10, 10, 10, 10, 10, 10, 10, 10, 5, 5]))]
                     + ["All 9.6 9.1 100.0"])
    prod = "\n".join(["Sector 0 N 1 NNE 2 ENE 3 E Total",
                      "Gross [MWh] 10.0 20.0 30.0 40.0 100.0",
                      "Resulting energy [MWh] 9.0 18.0 27.0 36.0 90.0"])
    p = _extract_profiles({1: tv, 2: wind}, prod)
    assert p["monthly_mwh"] == [24000.0] * 12
    assert p["diurnal_mw"][0] == 100.0 and p["diurnal_mw"][23] == 123.0  # MW table wins
    assert p["energy_net"] == [9.0, 18.0, 27.0, 36.0] and p["sectors"][3] == "E"
    assert p["wind_freq"][2] == 10.0 and p["wind_ws"][0] == 8.0 and p["wind_pages"] == 1
    assert _extract_profiles({}, "") == {}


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
