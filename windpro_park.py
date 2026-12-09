#!/usr/bin/env python3
"""
WindPRO PARK Results Summary — park_summary.py

Core logic: extract data from WindPRO PARK PDF exports and build a
PowerPoint presentation.  Works as a standalone CLI script and as an
importable module (used by the Streamlit app in app.py).

Slide structure:
  • Cover slide (uses Cover_Renewables_Wind template layout)
  • One slide per calculation — satellite map + key metrics + per-WTG wake loss chart
  • Final slide — comparison table across all calculations

CLI usage:
    python park_summary.py                                  # auto-discover PARK_*.pdf
    python park_summary.py a.pdf b.pdf                      # specific files
    python park_summary.py --template template.pptx a.pdf   # branded template
"""

import io
import math
import re
import sys
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.colors as mcolors
import matplotlib.patches as mpatches
import matplotlib.patheffects as mpe
import matplotlib.ticker
import matplotlib.pyplot as plt
from matplotlib.path import Path as MplPath
import pdfplumber

_NOISE_IMPORT_ERR = None
try:
    from shared.acoustics import (
        compute_noise_grid as _compute_noise_grid,
        overall_lwa as _overall_lwa,
        _build_elev_interp,
    )
    from shared.srtm import fetch_srtm_elevation as _fetch_srtm_elevation
    HAS_NOISE = True
except Exception as _e:
    HAS_NOISE = False
    _NOISE_IMPORT_ERR = str(_e)

try:
    import fitz  # pymupdf
    HAS_FITZ = True
except ImportError:
    HAS_FITZ = False

try:
    import contextily as cx
    from pyproj import Transformer
    HAS_CTX = True
except ImportError:
    HAS_CTX = False

try:
    import geopandas as gpd
    HAS_GPD = True
except ImportError:
    HAS_GPD = False

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt
from lxml import etree

# ── Default loss assumptions ──────────────────────────────────────────────────
DEFAULT_LOSSES: dict = {
    'Temp derating loss [%]':           None,
    'Availability loss [%]':            3.0,
    'Electrical loss [%]':              2.0,
    'Turbine performance loss [%]':     1.5,
    'Degradation [%]':                  1.5,
}


def load_shapefile(path: str):
    """
    Load a shapefile or zipped shapefile (.zip containing .shp/.dbf/.shx).
    Returns a GeoDataFrame, or None if geopandas is unavailable or loading fails.
    """
    if not HAS_GPD:
        return None
    try:
        return gpd.read_file(path)
    except Exception:
        return None


def _assume_crs(gdf, wtg_coords: dict):
    """Give a CRS-less GeoDataFrame a best-guess CRS.

    A shapefile ZIP without a readable `.prj` loads with `crs=None`. Plotting
    that as-is drops raw eastings/northings straight onto a Web Mercator axis —
    e.g. MGA (310000, 6450000) against a view around (12800000, -3750000) — so
    the overlay lands far off canvas and *silently* never appears.

    Guess from the coordinate magnitudes: lon/lat-shaped bounds are WGS84,
    anything bigger is assumed to be in the site's own UTM zone (WA sites are
    MGA zone 50, which agrees with WGS84 UTM 50S to well under a pixel here).
    """
    if gdf is None or gdf.crs is not None or len(gdf) == 0:
        return gdf
    bounds = gdf.total_bounds
    if not np.all(np.isfinite(bounds)):
        return gdf
    minx, miny, maxx, maxy = bounds
    if max(abs(minx), abs(maxx)) <= 180 and max(abs(miny), abs(maxy)) <= 90:
        return gdf.set_crs('EPSG:4326', allow_override=True)
    if not wtg_coords:
        return gdf
    lon = sum(v[0] for v in wtg_coords.values()) / len(wtg_coords)
    lat = sum(v[1] for v in wtg_coords.values()) / len(wtg_coords)
    epsg = (32700 if lat < 0 else 32600) + int((lon + 180) // 6) + 1
    return gdf.set_crs(f'EPSG:{epsg}', allow_override=True)


def _ordinal(n: int) -> str:
    """Return ordinal string for integer n, e.g. 1 → '1st', 3 → '3rd'."""
    suffix = ('th' if 11 <= n % 100 <= 13
              else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th'))
    return f'{n}{suffix}'


# ── Colour palette — extracted directly from template01.pptx ─────────────────
DARK_NAVY  = RGBColor(0x0F, 0x24, 0x3E)  # table label-col bg  (#0F243E)
NAVY       = RGBColor(0x24, 0x45, 0x7E)  # accent1             (#24457E)
ORANGE     = RGBColor(0xEB, 0x9E, 0x05)  # gold highlight      (#EB9E05)
WHITE      = RGBColor(0xFF, 0xFF, 0xFF)
BLACK      = RGBColor(0x00, 0x00, 0x00)
GREY       = RGBColor(0x80, 0x80, 0x80)  # secondary / loss data
BORDER_CLR = RGBColor(0xA2, 0xA2, 0xA2)  # cell border
FONT_NAME  = 'Arial'

# ── Template layout geometry (10" × 5.62") ────────────────────────────────────
HDR_H   = 0.94   # master header image height [inches]
FOOT_Y  = 5.26   # conservative footer boundary [inches]
LM      = 0.41   # left margin
RM      = 9.59   # right edge


# ─────────────────────────────────────────────────────────────────────────────
# Data extraction
# ─────────────────────────────────────────────────────────────────────────────

def _last_number(text: str) -> float | None:
    nums = re.findall(r'[\d,]+\.?\d*', text)
    return float(nums[-1].replace(',', '')) if nums else None


# Per-WTG result row: "1Yes VESTAS …" (numbered WTGs, columns merged by
# pdfplumber) or "WT01 Yes ENVISION …" (named WTGs).
_WTG_ROW_RE = re.compile(
    r'^\s*(?:(?P<pre>[A-Za-z_]+)[\s-]?)?(?P<num>\d+)\s*(?:Yes|No)\s+')


def _parse_wtg_row(line: str, has_other_losses: bool,
                   has_curtailment: bool) -> dict | None:
    """
    Parse one per-WTG row of the PARK Main Result table, or return None.

    Reads the trailing numeric columns (avoids numbers embedded in model /
    Name fields).  Right-to-left the tail is always
        … [MWh col(s)] [curtailment %]? wake %  free ws  reduced ws
    with one MWh column (Result) or two (Result + wake-free, "other losses"
    format).  The layout detected from the header is tried first; the
    curtailed / un-curtailed alternative is a fallback, accepted only if it
    passes the same sanity check.
    """
    wm = _WTG_ROW_RE.match(line)
    if not wm:
        return None
    nums = [float(n.replace(',', ''))
            for n in re.findall(r'[\d,]+\.?\d*', line[wm.end():])]
    n_mwh = 2 if has_other_losses else 1

    for curt in (has_curtailment, not has_curtailment):
        k = n_mwh + (1 if curt else 0) + 3
        if len(nums) < k:
            continue
        tail = nums[-k:]
        mwh, rest = tail[:n_mwh], tail[n_mwh:]
        curt_pct = rest.pop(0) if curt else 0.0
        wake_pct, free_ws, reduced_ws = rest
        if not (0 <= wake_pct <= 50 and 0 <= curt_pct <= 100
                and 2 <= free_ws <= 30 and 2 <= reduced_ws <= 30
                and all(v > 100 for v in mwh)):
            continue
        return {
            'wtg_num':          int(wm.group('num')),
            # WindPRO's own name when the PDF names WTGs ("WT01"), else None
            'name':             (wm.group('pre') + wm.group('num'))
                                if wm.group('pre') else None,
            'wake_free_mwh':    max(mwh),
            'net_mwh':          min(mwh),
            'wake_loss_pct':    wake_pct,
            'curtailment_pct':  curt_pct,
            'free_ws':          free_ws,
            'reduced_ws':       reduced_ws,
        }
    return None


# "Curtailment assumptions" rule row.  pdfplumber merges the WTG and rule
# name columns ("WT01Noise 2 2 Noise <action> Time [..], WS [..] 33 0 0").
_CURT_RULE_RE = re.compile(
    r'^(?P<wtg>[A-Za-z_]*\d+)\s*(?P<name>.*?)\s(?P<idx>\d+)\s(?P<prio>\d+)\s'
    r'(?P<type>\S+)\s(?P<action>.+?)\s(?P<cond>[A-Za-z]+\s?\[.*\])\s'
    r'(?P<applied>\d+)\s(?P<not_applied>\d+)\s(?P<skipped>\d+)\s*$')


def _sector_row(text: str, label: str) -> list[float] | None:
    """Numbers on a Production Analysis row whose label starts with `label`."""
    m = re.search(rf'^\s*-?{re.escape(label)}(.*)$', text, re.M)
    if not m:
        return None
    return [float(n.replace(',', ''))
            for n in re.findall(r'-?[\d,]*\d\.?\d*', m.group(1))]


def _mode_labels(actions: list[str]) -> dict[str, str]:
    """Shorten power-curve names to what differs between them
    ('EN-182/7.8 SSPC: TTWF Mode N04' → 'N04')."""
    words = [a.split() for a in actions]
    if len(words) < 2:
        return {a: a for a in actions}
    n = 0
    while all(len(w) > n + 1 for w in words) and len({w[n] for w in words}) == 1:
        n += 1
    return {a: ' '.join(w[n:]) for a, w in zip(actions, words)}


def _extract_curtailment(pages: dict, prod: str, full: str) -> dict:
    """
    Curtailment detail for the appendix slide (empty dict if none).

    Returns keys:
      sectors      : 12 direction labels (N, NNE, …)
      sector_pct   : park curtailment loss per sector [%]
      by_type      : {type: (MWh, %)}  e.g. {'Noise': (18535.4, 1.5)}
      hours        : {wtg_num: {mode: hours/yr}}  reduced-mode time per WTG
      modes        : reduced modes in first-seen order
      time_windows : distinct 'Time [..]' conditions
      hours_per_step : scaling from rule counts to hours/yr (None if unknown)
    """
    out: dict = {}

    # ── Directional split (Production Analysis, new WTGs) ──────────────────
    m = re.search(r'^Sector\s+(.*)$', prod, re.M)
    if m:
        out['sectors'] = re.findall(r'\d+\s+([A-Z]{1,3})\b', m.group(1))
    pct = _sector_row(prod, 'Decrease due to curtailments [%]')
    if pct and out.get('sectors') and len(pct) == len(out['sectors']) + 1:
        out['sector_pct'] = pct[:-1]

    # Per-type breakdown: indented rows between the curtailment total and
    # the wake row, e.g. "Noise [MWh] …" / "Noise [%] …"
    by_type: dict = {}
    lines = prod.splitlines()
    for unit, idx in (('MWh', 0), ('%', 1)):
        start = next((i for i, ln in enumerate(lines)
                      if f'Decrease due to curtailments [{unit}]' in ln), None)
        if start is None:
            continue
        for ln in lines[start + 1:]:
            tm = re.match(rf'^\s*([A-Za-z][\w /-]*?)\s*\[{re.escape(unit)}\](.*)$', ln)
            if not tm or ln.lstrip().startswith(('-', 'Decrease', 'Resulting')):
                break
            val = _last_number(tm.group(2))
            by_type.setdefault(tm.group(1).strip(), [None, None])[idx] = val
    if by_type:
        out['by_type'] = {k: tuple(v) for k, v in by_type.items()}

    # ── Rule table (Curtailment assumptions pages) ─────────────────────────
    applied: dict = {}       # wtg_num -> {action: count}
    actions: list = []
    windows: list = []
    for text in pages.values():
        if 'Curtailment assumptions' not in text:
            continue
        for ln in text.splitlines():
            rm = _CURT_RULE_RE.match(ln)
            if not rm:
                continue
            num = int(re.search(r'\d+$', rm.group('wtg')).group())
            act = rm.group('action').strip()
            cnt = int(rm.group('applied'))
            if act not in actions:
                actions.append(act)
            tw = re.search(r'Time\s?\[[^\]]*\]', rm.group('cond'))
            if tw and tw.group() not in windows:
                windows.append(tw.group())
            if cnt:
                per = applied.setdefault(num, {})
                per[act] = per.get(act, 0) + cnt

    if applied:
        labels = _mode_labels(actions)
        sm = re.search(r'Scaling factor from [\d.]+ years to 1 year:\s*([\d.]+)', full)
        scale = float(sm.group(1)) if sm else None
        out['hours_per_step'] = scale
        f = scale if scale else 1.0
        out['hours'] = {n: {labels[a]: c * f for a, c in per.items()}
                        for n, per in applied.items()}
        used = {a for per in applied.values() for a in per}
        out['modes'] = sorted({labels[a] for a in actions if a in used},
                              key=lambda m: [int(t) if t.isdigit() else t
                                             for t in re.split(r'(\d+)', m)])
    if windows:
        out['time_windows'] = [w.replace('Time', '').strip(' []')
                               .replace(';', '–') for w in windows]
    return out


_ROW13_RE = re.compile(r'^(\d{1,2}|Grand Total)\s+((?:[\d,]+\.?\d*\s+){12}[\d,]+\.?\d*)\s*$')
_WIND_ROW_RE = re.compile(
    r'^\s*\d{1,2}\s+([A-Z]{1,3})\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$')


def _extract_profiles(pages: dict, prod: str) -> dict:
    """
    Generation profile + rose data for the appendix (keys present only when
    found):
      monthly_mwh  : 12 monthly totals [MWh]           (Time varying AEP)
      diurnal_mw   : 24 hourly means [MW], hour 0–23   (Time varying AEP)
      sectors      : 12 sector labels
      energy_gross / energy_net : per-sector MWh       (Production Analysis)
      wind_freq / wind_ws : per-sector frequency [%] and free mean wind
                     speed [m/s], averaged over the WTG wind-data pages
      wind_pages   : number of WTG wind-data pages averaged
    """
    out: dict = {}

    # ── Time varying AEP: month × hour tables (MWh first, then MW) ─────────
    mwh_rows, mw_rows = {}, {}
    for text in pages.values():
        if 'Time varying AEP' not in text or 'Hour/Month' not in text:
            continue
        table = None
        for ln in text.splitlines():
            s = ln.strip()
            if s == '[MWh]':
                table = mwh_rows
            elif s == '[MW]':
                table = mw_rows
            elif table is not None:
                m = _ROW13_RE.match(s)
                if m:
                    key = m.group(1) if m.group(1) == 'Grand Total' else int(m.group(1))
                    table.setdefault(key, [float(v.replace(',', ''))
                                           for v in m.group(2).split()])
        if mwh_rows:
            break
    if 'Grand Total' in mwh_rows:
        out['monthly_mwh'] = mwh_rows['Grand Total'][:12]
    if all(h in mw_rows for h in range(24)):
        out['diurnal_mw'] = [mw_rows[h][12] for h in range(24)]
    elif all(h in mwh_rows for h in range(24)):
        out['diurnal_mw'] = [mwh_rows[h][12] / 365.25 for h in range(24)]

    # ── Energy rose: Production Analysis per-sector rows ───────────────────
    m = re.search(r'^Sector\s+(.*)$', prod, re.M)
    if m:
        sectors = re.findall(r'\d+\s+([A-Z]{1,3})\b', m.group(1))
        n = len(sectors)
        gross = (_sector_row(prod, 'Gross [MWh]')
                 or _sector_row(prod, 'Model based energy [MWh]'))
        net = _sector_row(prod, 'Resulting energy [MWh]')
        if n and gross and net and len(gross) == len(net) == n + 1:
            out.update(sectors=sectors, energy_gross=gross[:n], energy_net=net[:n])

    # ── Wind rose: per-WTG "Wind data for site" tables, averaged ───────────
    tables = []
    for text in pages.values():
        if 'Wind Data Analysis' not in text:
            continue
        rows = [r.groups() for r in map(_WIND_ROW_RE.match, text.splitlines()) if r]
        if len(rows) >= 8:
            tables.append(rows)
    if tables:
        n = len(tables[0])
        tables = [t for t in tables if len(t) == n]
        out['wind_sectors'] = [r[0] for r in tables[0]]
        out['wind_ws'] = [float(np.mean([float(t[i][1]) for t in tables])) for i in range(n)]
        out['wind_freq'] = [float(np.mean([float(t[i][3]) for t in tables])) for i in range(n)]
        out['wind_pages'] = len(tables)
    return out


def _min_spacing_d(wtg_coords: dict, rotor_m: float) -> float | None:
    """Minimum inter-WTG distance as a multiple of rotor diameter."""
    if len(wtg_coords) < 2 or not rotor_m:
        return None
    import math
    pts = list(wtg_coords.values())
    mean_lat = math.radians(sum(p[1] for p in pts) / len(pts))
    m_per_lon = 111_320 * math.cos(mean_lat)
    m_per_lat = 111_320
    min_sq = float('inf')
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dx = (pts[j][0] - pts[i][0]) * m_per_lon
            dy = (pts[j][1] - pts[i][1]) * m_per_lat
            d = dx * dx + dy * dy
            if d < min_sq:
                min_sq = d
    return math.sqrt(min_sq) / rotor_m


def _page_texts(pdf) -> dict[int, str]:
    """
    {page_no: text} for every page, releasing each page's parsed objects as
    soon as its text is read.  pdfplumber otherwise caches every char/line
    of every page until the file closes — ~170 MB for a 53-page curtailed
    PARK report — and a few such PDFs exceed Streamlit Cloud's ~1 GB limit
    (the app is killed: "healthz: EOF").
    """
    texts = {}
    for i, page in enumerate(pdf.pages):
        texts[i + 1] = page.extract_text() or ''
        page.close()                 # flush this page's object cache
    return texts


def extract(pdf_path: str) -> dict:
    """
    Extract PARK metrics from a WindPRO PDF export.

    Handles two main result table formats:
      Format A (with "other losses" column):
        … NAME  net_MWh  wake_free_MWh  wake_%  free_ws  reduced_ws
      Format B (without "other losses" column):
        … NAME  result_MWh  wake_%  free_ws  reduced_ws

    Returns a dict with summary scalars, 'wtgs' list, and 'wtg_coords' dict.
    """
    d: dict = {'wtgs': [], 'wtg_coords': {}}

    with pdfplumber.open(pdf_path) as pdf:
        pages = _page_texts(pdf)
        full  = '\n'.join(pages.values())

        # ── Calculation name & date ─────────────────────────────────────────
        m = re.search(r'Calculation:\s*(.+?)(?:\n|WTG:)', full)
        d['calc_name'] = m.group(1).strip() if m else Path(pdf_path).stem

        m = re.search(r'Calculated:\s*\n(\d{1,2}/\d{2}/\d{4})', full)
        d['calc_date'] = m.group(1) if m else ''

        # ── Total capacity + turbine count (Time varying AEP section) ───────
        m = re.search(r'([\d.]+) MW based on (\d+) turbines', full)
        if m:
            d['total_mw'] = float(m.group(1))
            d['num_wtgs'] = int(m.group(2))

        # ── Detect per-WTG table format ─────────────────────────────────────
        main_result_text = pages.get(1, '') + pages.get(2, '') + pages.get(3, '')
        has_other_losses = 'other losses' in main_result_text.lower()
        # Curtailed calcs (e.g. noise-reduced modes) add a "Curtailment loss
        # [%]" column between Result and Wake loss in the per-WTG table.
        has_curtailment = any(
            'Valid' in ln and 'Curtailment' in ln
            for ln in main_result_text.splitlines())

        # ── Parse per-WTG rows ───────────────────────────────────────────────
        manuf = model = ''
        rated_kw = rotor_m = hub_m = 0.0

        for page_num in range(1, min(len(pages) + 1, 8)):
            page_text = pages.get(page_num, '')
            if 'Reference WTGs' in page_text and 'Main Result' not in page_text:
                break
            for line in page_text.splitlines():
                row = _parse_wtg_row(line, has_other_losses, has_curtailment)
                if row is None:
                    continue
                wm = _WTG_ROW_RE.match(line)

                if not manuf:
                    kw_m = re.search(r'(?<= )(\d{1,2},\d{3})(?= )', line)
                    if kw_m:
                        rated_kw  = float(kw_m.group(1).replace(',', ''))
                        diam_nums = re.findall(r'\d+\.\d+', line[kw_m.end():])
                        if len(diam_nums) >= 2:
                            rotor_m = float(diam_nums[0])
                            hub_m   = float(diam_nums[1])
                        before_kw = line[wm.end():kw_m.start()].strip()
                        parts = before_kw.split()
                        model = parts[-1] if parts else ''
                        manuf = ' '.join(parts[:-1]) if len(parts) > 1 else (parts[0] if parts else '')

                d['wtgs'].append(row)

        d.update({
            'manufacturer': manuf,
            'wtg_model':    model,
            'rated_mw':     round(rated_kw / 1000, 1) if rated_kw else None,
            'rotor_m':      rotor_m,
            'hub_m':        hub_m,
        })

        if d['wtgs']:
            d['mean_free_ws']    = round(
                sum(w['free_ws']    for w in d['wtgs']) / len(d['wtgs']), 1)
            d['mean_reduced_ws'] = round(
                sum(w['reduced_ws'] for w in d['wtgs']) / len(d['wtgs']), 1)

        # ── Production Analysis (page varies; scan dynamically) ──────────────
        # Older/plain exports label the gross row "Model based energy"; newer
        # and curtailed exports label it "Gross".
        prod = ''
        for page_num, text in pages.items():
            if ('Production Analysis' in text
                    and 'new WTGs' in text
                    and ('Model based energy' in text
                         or re.search(r'^Gross \[MWh\]', text, re.M))):
                prod = text
                break

        m = (re.search(r'Model based energy \[MWh\](.*)', prod)
             or re.search(r'^Gross \[MWh\](.*)', prod, re.M))
        if m:
            d['gross_aep_mwh'] = _last_number(m.group(1))

        # Curtailment (noise / sector management etc.) — park total
        m = re.search(r'Decrease due to curtailments \[MWh\](.*)', prod)
        if m:
            d['curtailment_mwh'] = _last_number(m.group(1))
        m = re.search(r'Decrease due to curtailments \[%\](.*)', prod)
        if m:
            nums = re.findall(r'\d+\.\d+', m.group(1))
            d['curtailment_loss_pct'] = float(nums[-1]) if nums else None

        m = re.search(r'Resulting energy \[MWh\](.*)', prod)
        if m:
            d['park_yield_mwh'] = _last_number(m.group(1))

        m = re.search(r'Decrease due to wake losses \[%\]([\d.\s]+)', prod)
        if m:
            nums = re.findall(r'\d+\.\d+', m.group(1))
            d['wake_loss_pct'] = float(nums[-1]) if nums else None

        # ── Curtailment detail (appendix slide) ───────────────────────────
        if _is_curtailed(d):
            d['curtailment'] = _extract_curtailment(pages, prod, full)

        # ── Generation profiles + roses (appendix slide) ──────────────────
        d['profile'] = _extract_profiles(pages, prod)

        # ── WTG coordinates (lon/lat) from coordinate/description pages ──────
        coord_re = re.compile(
            r'(?<![\d.])(\d+)\s*(?:New|Yes|No)?\s+([\d.]+)°\s*E\s+([-\d.]+)°\s*N'
        )
        # Collect only new-WTG numbers (from the energy table)
        new_wtg_nums = {w['wtg_num'] for w in d['wtgs']}
        for page_text in pages.values():
            if '°' not in page_text:
                continue
            for m in coord_re.finditer(page_text):
                num = int(m.group(1))
                if num in new_wtg_nums and num not in d['wtg_coords']:
                    d['wtg_coords'][num] = (float(m.group(2)), float(m.group(3)))

        # ── UTM fallback: coordinate table with merged Easting/Northing ─────
        # Some exports use a UTM Easting/Southing table.  pdfplumber merges
        # adjacent columns without spaces, so easting and northing appear
        # concatenated: "1New 350,9496,690,869297.2ENVISION…"
        # Easting is always 6 digits (###,###), southing 7 digits (#,###,###).
        if not d['wtg_coords']:
            try:
                from pyproj import Transformer as _Tr
                zone_m = re.search(r'UTM[^\n]*Zone:\s*(\d+)', full, re.IGNORECASE)
                utm_zone = int(zone_m.group(1)) if zone_m else 50
                to_wgs84 = _Tr.from_crs(f'EPSG:{32700 + utm_zone}',
                                        'EPSG:4326', always_xy=True)

                # Merged UTM table rows (coordinate table pages)
                utm_row_re = re.compile(
                    r'(?<![\d.])(\d+)\s*New\s+(\d{3},\d{3})(\d,\d{3},\d{3})'
                )
                # Spaced UTM (per-WTG wind-data pages)
                utm_spaced_re = re.compile(r'East:\s*([\d,]+)\s+North:\s*([\d,]+)')
                wtg_hdr_re    = re.compile(r'Wind data:\s*[A-Za-z_]*\s*(\d+)\s+-')

                for page_text in pages.values():
                    # Merged table format
                    if 'Easting' in page_text or 'Southing' in page_text:
                        for m in utm_row_re.finditer(page_text):
                            num = int(m.group(1))
                            if num not in new_wtg_nums or num in d['wtg_coords']:
                                continue
                            e = float(m.group(2).replace(',', ''))
                            n = float(m.group(3).replace(',', ''))
                            lon, lat = to_wgs84.transform(e, n)
                            d['wtg_coords'][num] = (lon, lat)
                    # Per-WTG page format
                    wm = wtg_hdr_re.search(page_text)
                    um = utm_spaced_re.search(page_text)
                    if wm and um:
                        num = int(wm.group(1))
                        if num in new_wtg_nums and num not in d['wtg_coords']:
                            e = float(um.group(1).replace(',', ''))
                            n = float(um.group(2).replace(',', ''))
                            lon, lat = to_wgs84.transform(e, n)
                            d['wtg_coords'][num] = (lon, lat)
            except Exception:
                pass

        # ── Renumber WTGs north → south ───────────────────────────────────
        # Only for numbered WTGs (1, 2, 3…) with coords for all; lat
        # descending = north first.  Named WTGs (WT01…) keep WindPRO's
        # numbering so the deck matches the PDF.
        named = bool(d['wtgs']) and all(w.get('name') for w in d['wtgs'])
        if (not named and d['wtg_coords']
                and len(d['wtg_coords']) == len(d['wtgs'])):
            ordered = sorted(d['wtg_coords'], key=lambda n: d['wtg_coords'][n][1],
                             reverse=True)
            remap = {old: new for new, old in enumerate(ordered, 1)}
            d['wtg_coords'] = {remap[k]: v for k, v in d['wtg_coords'].items()}
            for w in d['wtgs']:
                if w['wtg_num'] in remap:
                    w['wtg_num'] = remap[w['wtg_num']]
            hrs = d.get('curtailment', {}).get('hours')
            if hrs:
                d['curtailment']['hours'] = {remap.get(k, k): v
                                             for k, v in hrs.items()}

        # ── Minimum inter-WTG spacing ──────────────────────────────────────
        if d['wtg_coords'] and d.get('rotor_m'):
            d['min_spacing_d'] = _min_spacing_d(d['wtg_coords'], d['rotor_m'])

    return d


def _is_curtailed(d: dict) -> bool:
    """True when the PARK calc applied a non-zero curtailment loss."""
    return bool(d.get('curtailment_loss_pct'))


def apply_losses(d: dict, losses: dict) -> dict:
    """Calculate p50_aep_mwh from park_yield_mwh × (1 − each loss)."""
    if 'park_yield_mwh' in d:
        f = 1.0
        for v in losses.values():
            if v:
                f *= 1.0 - v / 100.0
        d['p50_aep_mwh'] = d['park_yield_mwh'] * f
    return d


# ─────────────────────────────────────────────────────────────────────────────
# Visual assets (matplotlib)
# ─────────────────────────────────────────────────────────────────────────────

def _pdf_page_bytes(pdf_path: str, dpi: int = 200) -> bytes | None:
    """Render the last PDF page (WindPRO map) as PNG bytes via pymupdf."""
    if not HAS_FITZ:
        return None
    doc = fitz.open(pdf_path)
    page = doc[-1]
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    pix = page.get_pixmap(matrix=mat)
    return pix.tobytes('png')


def _make_wtg_marker() -> MplPath:
    """3-bladed rotor plan-view marker — tapered blades + hub circle."""
    def _blade(angle_deg):
        a = np.radians(angle_deg)
        c, s = np.cos(a), np.sin(a)
        pts = np.array([
            [ 0.00,  0.00],
            [-0.10,  0.18],
            [-0.05,  1.00],
            [ 0.05,  1.00],
            [ 0.10,  0.18],
            [ 0.00,  0.00],
        ])
        rot = np.array([[c, -s], [s, c]])
        return (pts @ rot.T).tolist()

    verts, codes = [], []
    for angle in [90, 210, 330]:
        blade = _blade(angle)
        verts += blade
        codes += [MplPath.MOVETO] + [MplPath.LINETO] * (len(blade) - 2) + [MplPath.CLOSEPOLY]

    t = np.linspace(0, 2 * np.pi, 16, endpoint=False)
    hub = np.column_stack([0.16 * np.cos(t), 0.16 * np.sin(t)])
    verts += hub.tolist() + [hub[0].tolist()]
    codes += [MplPath.MOVETO] + [MplPath.LINETO] * (len(hub) - 1) + [MplPath.CLOSEPOLY]

    return MplPath(verts, codes)


_WTG_MARKER = _make_wtg_marker()

# ── Noise contour colours (green → yellow → orange → red → purple) ────────────
_NOISE_COLOURS = [
    '#27ae60', '#a9d65d', '#f9ca24', '#f0932b', '#eb4d4b', '#8e44ad', '#2d3436',
]


def _noise_cmap_norm(levels):
    n      = len(levels) - 1
    colors = (_NOISE_COLOURS * ((n // len(_NOISE_COLOURS)) + 1))[:n]
    cmap   = mcolors.ListedColormap(colors)
    norm   = mcolors.BoundaryNorm(levels, len(colors))
    return cmap, norm


def compute_noise_overlay(wtg_coords: dict, hub_height: float, Lw_bands: dict,
                           resolution: int = 150, buffer_m: float = 3000.0,
                           hr: float = 4.0, G: float = 0.5,
                           terrain_xyz=None,
                           use_terrain: bool = False,
                           use_shielding: bool = False,
                           source_label: str = '',
                           uncertainty_db: float = 0.0) -> dict | None:
    """
    Compute a noise grid from WGS84 WTG coordinates.

    Auto-detects the UTM zone so distances are accurate, optionally loads
    SRTM terrain or a user-supplied XYZ DataFrame, then reprojects the
    finished UTM grid to Web Mercator for satellite-map overlay.

    Parameters
    ----------
    terrain_xyz   : pd.DataFrame with X, Y, Z columns (projected to epsg_utm)
                    or None.  When None and use_terrain=True, SRTM is downloaded.
    use_terrain   : if False, flat terrain is assumed (fast).
    use_shielding : apply ISO 9613-2 §8 terrain barrier attenuation.
    source_label  : name of the sound power curve, for the map legend.
    uncertainty_db: flat margin already applied to `Lw_bands`, for the legend.
                    Pass it so the map can say so — a deck built with a margin
                    is otherwise indistinguishable from one without.
    """
    if not HAS_NOISE or not HAS_CTX or not wtg_coords:
        return None
    try:
        from scipy.interpolate import griddata as _griddata

        lons = [v[0] for v in wtg_coords.values()]
        lats = [v[1] for v in wtg_coords.values()]

        # ── Auto-detect UTM zone ──────────────────────────────────────────
        clon = sum(lons) / len(lons)
        clat = sum(lats) / len(lats)
        zone = int((clon + 180) / 6) + 1
        epsg_utm = (32700 if clat < 0 else 32600) + zone

        # ── WGS84 → UTM ───────────────────────────────────────────────────
        to_utm  = Transformer.from_crs('EPSG:4326', f'EPSG:{epsg_utm}', always_xy=True)
        xs_utm, ys_utm = to_utm.transform(lons, lats)
        wtg_xy  = np.column_stack([xs_utm, ys_utm])

        # ── Terrain ───────────────────────────────────────────────────────
        if terrain_xyz is not None:
            get_elev  = _build_elev_interp(terrain_xyz)
            wtg_elevs = get_elev(wtg_xy)
        elif use_terrain:
            xyz_df    = _fetch_srtm_elevation(
                wtg_xy, epsg_utm, buffer_m=buffer_m + 2000, grid_n=40)
            get_elev  = _build_elev_interp(xyz_df)
            wtg_elevs = get_elev(wtg_xy)
        else:
            get_elev  = None
            wtg_elevs = np.zeros(len(wtg_xy))

        # ── UTM noise grid ────────────────────────────────────────────────
        xmin = min(xs_utm) - buffer_m;  xmax = max(xs_utm) + buffer_m
        ymin = min(ys_utm) - buffer_m;  ymax = max(ys_utm) + buffer_m
        xx_utm, yy_utm = np.meshgrid(np.linspace(xmin, xmax, resolution),
                                     np.linspace(ymin, ymax, resolution))
        grid_pts  = np.column_stack([xx_utm.ravel(), yy_utm.ravel()])
        elev_grid = (get_elev(grid_pts).reshape(xx_utm.shape)
                     if get_elev is not None else np.zeros_like(xx_utm))

        noise_utm = _compute_noise_grid(
            wtg_xy, wtg_elevs, Lw_bands, hub_height,
            xx_utm, yy_utm, elev_grid,
            hr=hr, G=G, use_shielding=use_shielding)

        # ── Reproject UTM → Web Mercator for satellite map overlay ────────
        to_merc     = Transformer.from_crs(f'EPSG:{epsg_utm}', 'EPSG:3857', always_xy=True)
        xm, ym      = to_merc.transform(xx_utm.ravel(), yy_utm.ravel())
        xx_merc, yy_merc = np.meshgrid(np.linspace(xm.min(), xm.max(), resolution),
                                        np.linspace(ym.min(), ym.max(), resolution))
        noise_merc  = _griddata(
            np.column_stack([xm, ym]),
            noise_utm.ravel(),
            np.column_stack([xx_merc.ravel(), yy_merc.ravel()]),
            method='linear',
        ).reshape(xx_merc.shape)

        return {'xx': xx_merc, 'yy': yy_merc, 'noise_grid': noise_merc,
                'epsg_utm': epsg_utm,
                'source_label': source_label,
                'uncertainty_db': uncertainty_db,
                'lwa': _overall_lwa(Lw_bands)}
    except Exception:
        return None


def _wtg_labels(wtgs: list[dict], prefix: str = '') -> dict[int, str]:
    """{wtg_num: label}: WindPRO's own name ("WT01") where the PDF has one,
    else prefix + number ("T3" on the map, "3" on chart axes)."""
    return {w['wtg_num']: w.get('name') or f"{prefix}{w['wtg_num']}" for w in wtgs}


def _wtg_xticks(ax, wtgs: list[dict], nums: list[int]):
    """Label per-WTG bar charts with WindPRO names when the PDF has them."""
    names = {w['wtg_num']: w.get('name') for w in wtgs}
    if nums and all(names.get(n) for n in nums):
        ax.set_xticks(nums)
        ax.set_xticklabels([names[n] for n in nums], rotation=90, fontsize=5.5)


def _render_wtg_map(ax, fig, wtg_coords: dict, wtgs: list[dict],
                    xs: list, ys: list, dpi: int,
                    rotor_m: float = 0, coord_is_meters: bool = True,
                    shapes: list | None = None,
                    noise_overlay: dict | None = None) -> bytes:
    """
    Shared render: scatter WTG markers + labels + 3D circles onto ax/fig,
    then return PNG bytes.  xs/ys are already in the axes coordinate system
    (either Web Mercator or plain lon/lat).
    """
    wake_by_num = {w['wtg_num']: w['wake_loss_pct'] for w in wtgs}
    net_by_num  = {w['wtg_num']: w['net_mwh']       for w in wtgs}
    n_wtgs      = len(wtg_coords)

    wakes   = [wake_by_num.get(n, 0) for n in wtg_coords]
    max_w   = max(wakes) if max(wakes) > 0 else 1
    cmap    = plt.cm.RdYlGn_r
    colours = [cmap(w / max_w) for w in wakes]

    span_x  = max(xs) - min(xs) if len(xs) > 1 else 1
    span_y  = max(ys) - min(ys) if len(ys) > 1 else 1
    area    = span_x * span_y if span_x > 0 else 1
    s       = max(150, min(600, int(40_000_000 / max(area, 1) * n_wtgs)))

    # Shapefile overlays — white 20% fill / 50% border, above basemap, below WTGs
    if HAS_GPD and shapes:
        target_crs = 'EPSG:3857' if coord_is_meters else 'EPSG:4326'
        for gdf in shapes:
            try:
                gdf = _assume_crs(gdf, wtg_coords)
                gdf_proj = gdf.to_crs(target_crs) if gdf.crs is not None else gdf
                gdf_proj.plot(ax=ax,
                              facecolor=(1.0, 1.0, 1.0, 0.20),
                              edgecolor=(1.0, 1.0, 1.0, 0.50),
                              linewidth=1.2,
                              zorder=7)
            except Exception:
                pass

    # Noise contour overlay — zorder 6, above basemap/shapes, below WTG markers
    if noise_overlay and coord_is_meters:
        try:
            lvls           = noise_overlay.get('contour_levels', [35, 40, 45])
            cmap_n, norm_n = _noise_cmap_norm(lvls)
            xx_n  = noise_overlay['xx']
            yy_n  = noise_overlay['yy']
            ng    = noise_overlay['noise_grid']

            # Coloured contour lines only (no fill)
            from matplotlib.lines import Line2D as _Line2D
            colours_n   = [cmap_n(norm_n(lv + 0.01)) for lv in lvls]
            legend_lines = []
            for lv, col in zip(lvls, colours_n):
                try:
                    ax.contour(xx_n, yy_n, ng, levels=[lv],
                               colors=[col], linewidths=1.4, alpha=0.95, zorder=7)
                    legend_lines.append(
                        _Line2D([0], [0], color=col, linewidth=1.4,
                                label=f'{lv:g} dB(A)'))
                except Exception:
                    pass

            # Inline labels
            cl = ax.contour(xx_n, yy_n, ng, levels=lvls,
                            colors='white', linewidths=0.0, alpha=0.0, zorder=7)
            ax.clabel(cl, fmt='%g dB(A)', fontsize=4.5, inline=True,
                      manual=False, use_clabeltext=True)

            if legend_lines:
                # Spell out which curve produced these contours, its overall
                # Lw,A and any uncertainty margin — without this a map built
                # with a +1 dB(A) margin looks identical to one without.
                title_lines = ['Noise']
                if noise_overlay.get('source_label'):
                    title_lines.append(str(noise_overlay['source_label']))
                if noise_overlay.get('lwa') is not None:
                    lwa_txt = f"Lw,A {noise_overlay['lwa']:.1f} dB(A)"
                    margin  = noise_overlay.get('uncertainty_db') or 0.0
                    if margin:
                        lwa_txt += f' (incl. +{margin:.0f} dB(A))'
                    title_lines.append(lwa_txt)
                leg = ax.legend(handles=legend_lines, loc='lower right',
                                fontsize=4.5, framealpha=0.6,
                                title='\n'.join(title_lines), title_fontsize=4.5,
                                facecolor='#1e2a3a', labelcolor='white',
                                edgecolor='white')
                # labelcolor doesn't reach the title — it would render black
                # on the dark legend face
                leg.get_title().set_color('white')
                leg.get_title().set_horizontalalignment('left')
        except Exception:
            pass

    ax.scatter(xs, ys,
               marker=_WTG_MARKER, s=s, c=colours,
               edgecolors='white', linewidths=0.8, zorder=10)

    # 3D exclusion circles (radius = 3 × rotor diameter)
    if rotor_m > 0:
        r = 3 * rotor_m if coord_is_meters else 3 * rotor_m / 111_320
        xlim, ylim = ax.get_xlim(), ax.get_ylim()
        for x, y in zip(xs, ys):
            ax.add_patch(mpatches.Circle(
                (x, y), r, fill=False,
                edgecolor='white', linewidth=0.6, linestyle='--',
                alpha=0.5, zorder=9))
        ax.set_xlim(xlim); ax.set_ylim(ylim)  # circles must not expand view
        stroke_leg = [mpe.withStroke(linewidth=1.5, foreground='black')]
        ax.text(0.02, 0.03, f'-- 3D zone  (r = {3 * rotor_m:.0f} m)',
                transform=ax.transAxes, fontsize=4.0,
                color='white', alpha=0.8, path_effects=stroke_leg)

    fsize     = 5.5 if n_wtgs <= 25 else 4.5
    stroke    = [mpe.withStroke(linewidth=2, foreground='black')]
    line_h    = fsize * 1.3            # points per line
    gwh_y     = 5 - line_h             # y-offset for GWh (line 2)
    wake_y    = 5 - 2 * line_h         # y-offset for wake% (line 3)

    labels = _wtg_labels(wtgs, prefix='T')
    for num, (x, y) in zip(wtg_coords.keys(), zip(xs, ys)):
        net  = net_by_num.get(num, 0)
        wake = wake_by_num.get(num, 0)
        # WTG label in white
        ax.annotate(labels.get(num, f"T{num}"), (x, y),
                    xytext=(5, 5), textcoords='offset points',
                    fontsize=fsize, color='white', fontweight='bold',
                    path_effects=stroke, zorder=11)
        # GWh in light blue
        ax.annotate(f"{net/1000:.1f} GWh", (x, y),
                    xytext=(5, gwh_y), textcoords='offset points',
                    fontsize=fsize, color='#7EC8E3', fontweight='bold',
                    path_effects=stroke, zorder=11)
        # Wake % in orange
        ax.annotate(f"{wake:.1f}% wake", (x, y),
                    xytext=(5, wake_y), textcoords='offset points',
                    fontsize=fsize, color='#EB9E05', fontweight='bold',
                    path_effects=stroke, zorder=11)

    ax.axis('off')
    fig.patch.set_facecolor('black')
    fig.subplots_adjust(left=0, right=1, top=1, bottom=0)

    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=dpi, bbox_inches=None, facecolor='black')
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def _plain_map_bytes(wtg_coords: dict, wtgs: list[dict],
                     width_in: float, height_in: float, dpi: int,
                     rotor_m: float = 0, shapes: list | None = None,
                     noise_overlay: dict | None = None) -> bytes | None:
    """
    Fallback map — WTG symbols on a dark background using raw lon/lat
    (no pyproj projection).  Used when contextily/pyproj are unavailable
    or satellite tile fetch fails.
    """
    if not wtg_coords:
        return None
    try:
        lons = [v[0] for v in wtg_coords.values()]
        lats = [v[1] for v in wtg_coords.values()]
        pad_lon = max((max(lons) - min(lons)) * 0.15, 0.005)
        pad_lat = max((max(lats) - min(lats)) * 0.15, 0.005)

        fig, ax = plt.subplots(figsize=(width_in, height_in), dpi=dpi)
        ax.set_facecolor('#1e2a3a')
        ax.set_xlim(min(lons) - pad_lon, max(lons) + pad_lon)
        ax.set_ylim(min(lats) - pad_lat, max(lats) + pad_lat)
        ax.set_aspect('auto')
        return _render_wtg_map(ax, fig, wtg_coords, wtgs, lons, lats, dpi,
                               rotor_m=rotor_m, coord_is_meters=False,
                               shapes=shapes, noise_overlay=None)
    except Exception:
        return None


def satellite_map_bytes(wtg_coords: dict, wtgs: list[dict],
                        width_in: float, height_in: float,
                        dpi: int = 150, rotor_m: float = 0,
                        shapes: list | None = None,
                        noise_overlay: dict | None = None) -> bytes | None:
    """
    Satellite basemap (ESRI World Imagery) with 3-bladed WTG symbols
    coloured green→red by wake loss.
    Falls back to a plain dark-background map if tiles or projection fail.
    Returns None only when no WTG coordinates are available at all.
    """
    if not wtg_coords:
        return None

    if not HAS_CTX:
        return _plain_map_bytes(wtg_coords, wtgs, width_in, height_in, dpi,
                                rotor_m=rotor_m, shapes=shapes, noise_overlay=noise_overlay)

    try:
        to_merc = Transformer.from_crs('EPSG:4326', 'EPSG:3857', always_xy=True)
        lons = [v[0] for v in wtg_coords.values()]
        lats = [v[1] for v in wtg_coords.values()]
        xs_all, ys_all = to_merc.transform(lons, lats)

        span_x = max(xs_all) - min(xs_all) if len(xs_all) > 1 else 1
        span_y = max(ys_all) - min(ys_all) if len(ys_all) > 1 else 1
        pad_x  = max(span_x * 0.12, 2000)
        pad_y  = max(span_y * 0.12, 2000)

        fig, ax = plt.subplots(figsize=(width_in, height_in), dpi=dpi)
        ax.set_xlim(min(xs_all) - pad_x, max(xs_all) + pad_x)
        ax.set_ylim(min(ys_all) - pad_y, max(ys_all) + pad_y)
        ax.set_aspect('auto')

        try:
            cx.add_basemap(ax, crs='EPSG:3857',
                           source=cx.providers.Esri.WorldImagery,
                           attribution=False, zoom='auto')
        except Exception:
            ax.set_facecolor('#1e2a3a')

        xs_wtg, ys_wtg = to_merc.transform(lons, lats)
        return _render_wtg_map(ax, fig, wtg_coords, wtgs,
                               list(xs_wtg), list(ys_wtg), dpi,
                               rotor_m=rotor_m, coord_is_meters=True,
                               shapes=shapes, noise_overlay=noise_overlay)

    except Exception:
        # Projection pipeline failed — fall back to plain lon/lat map
        return _plain_map_bytes(wtg_coords, wtgs, width_in, height_in, dpi,
                                rotor_m=rotor_m, shapes=shapes, noise_overlay=None)


def map_image_bytes(wtg_coords: dict, wtgs: list[dict],
                    width_in: float, height_in: float,
                    rotor_m: float = 0,
                    shapes: list | None = None,
                    noise_overlay: dict | None = None) -> bytes | None:
    """Custom WTG map (satellite or plain dark). No PDF fallback ever."""
    return satellite_map_bytes(wtg_coords, wtgs, width_in, height_in,
                               rotor_m=rotor_m, shapes=shapes,
                               noise_overlay=noise_overlay)


def wake_chart_bytes(wtgs: list[dict], avg_pct: float,
                     width_in: float, height_in: float) -> bytes:
    """Per-WTG wake loss bar chart, green→red gradient. Returns PNG bytes."""
    nums   = [w['wtg_num']       for w in wtgs]
    wakes  = [w['wake_loss_pct'] for w in wtgs]
    max_w  = max(wakes) if wakes else 1
    colours = [plt.cm.RdYlGn_r(v / max_w) for v in wakes]

    fig, ax = plt.subplots(figsize=(width_in, height_in), dpi=150)
    ax.bar(nums, wakes, color=colours, edgecolor='white', linewidth=0.3, zorder=3)
    ax.axhline(avg_pct, color='#35496A', linewidth=1.2, linestyle='--',
               label=f'Avg  {avg_pct:.1f}%', zorder=4)
    ax.legend(fontsize=6.5, framealpha=0.85, loc='upper right')
    _wtg_xticks(ax, wtgs, nums)
    ax.set_xlabel('WTG', fontsize=7)
    ax.set_ylabel('Wake Loss [%]', fontsize=7)
    ax.tick_params(labelsize=6.5)
    ax.grid(axis='y', alpha=0.3, linewidth=0.4, zorder=0)
    ax.set_facecolor('#F4F6F9')
    ax.set_xlim(min(nums) - 0.8, max(nums) + 0.8)
    ax.set_ylim(0, max_w * 1.22)
    fig.patch.set_facecolor('white')
    fig.tight_layout(pad=0.4)

    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=150, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.read()


_MODE_COLOURS = ['#EB9E05', '#24457E', '#C0392B', '#5B8C5A', '#8E6BBF', '#7F8C8D']


def _chart_axes(width_in: float, height_in: float):
    fig, ax = plt.subplots(figsize=(width_in, height_in), dpi=150)
    ax.tick_params(labelsize=6.5)
    ax.grid(axis='y', alpha=0.3, linewidth=0.4, zorder=0)
    ax.set_facecolor('#F4F6F9')
    fig.patch.set_facecolor('white')
    return fig, ax


def _fig_png(fig) -> bytes:
    fig.tight_layout(pad=0.4)
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=150, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def curtailment_sector_chart_bytes(sectors: list[str], pct: list[float],
                                   width_in: float, height_in: float) -> bytes:
    """Park curtailment loss [%] per wind-direction sector."""
    fig, ax = _chart_axes(width_in, height_in)
    top = max(pct) if pct and max(pct) > 0 else 1
    colours = [plt.cm.YlOrRd(0.25 + 0.7 * v / top) for v in pct]
    ax.bar(range(len(pct)), pct, color=colours, edgecolor='white',
           linewidth=0.3, zorder=3)
    for i, v in enumerate(pct):
        ax.text(i, v + top * 0.03, f'{v:.1f}', ha='center', va='bottom',
                fontsize=5.5, color='#35496A')
    ax.set_xticks(range(len(sectors)))
    ax.set_xticklabels(sectors)
    ax.set_xlabel('Wind direction sector', fontsize=7)
    ax.set_ylabel('Curtailment loss [%]', fontsize=7)
    ax.set_ylim(0, top * 1.25)
    return _fig_png(fig)


def curtailment_wtg_chart_bytes(wtgs: list[dict], avg_pct: float,
                                width_in: float, height_in: float) -> bytes:
    """Per-WTG curtailment loss [%] bar chart."""
    ws   = sorted(wtgs, key=lambda w: w['wtg_num'])
    nums = [w['wtg_num'] for w in ws]
    vals = [w.get('curtailment_pct', 0.0) for w in ws]
    top  = max(vals) if vals and max(vals) > 0 else 1
    fig, ax = _chart_axes(width_in, height_in)
    ax.bar(nums, vals, color=[plt.cm.YlOrRd(0.25 + 0.7 * v / top) for v in vals],
           edgecolor='white', linewidth=0.3, zorder=3)
    ax.axhline(avg_pct, color='#35496A', linewidth=1.2, linestyle='--',
               label=f'Park  {avg_pct:.1f}%', zorder=4)
    ax.legend(fontsize=6.5, framealpha=0.85, loc='upper right')
    _wtg_xticks(ax, ws, nums)
    ax.set_xlabel('WTG', fontsize=7)
    ax.set_ylabel('Curtailment loss [%]', fontsize=7)
    ax.set_xlim(min(nums) - 0.8, max(nums) + 0.8)
    ax.set_ylim(0, top * 1.25)
    return _fig_png(fig)


def curtailment_hours_chart_bytes(hours: dict, modes: list[str], wtg_nums: list[int],
                                  width_in: float, height_in: float,
                                  unit: str = 'h/yr', wtgs: list[dict] | None = None) -> bytes:
    """Stacked per-WTG time spent in each reduced mode."""
    nums = sorted(wtg_nums)
    fig, ax = _chart_axes(width_in, height_in)
    bottom = np.zeros(len(nums))
    for i, mode in enumerate(modes):
        vals = np.array([hours.get(n, {}).get(mode, 0.0) for n in nums])
        ax.bar(nums, vals, bottom=bottom, label=mode, zorder=3,
               color=_MODE_COLOURS[i % len(_MODE_COLOURS)],
               edgecolor='white', linewidth=0.3)
        bottom += vals
    ax.legend(fontsize=6.5, framealpha=0.85, loc='upper left',
              ncol=min(len(modes), 6), title='Mode', title_fontsize=6.5)
    _wtg_xticks(ax, wtgs or [], nums)
    ax.set_xlabel('WTG', fontsize=7)
    ax.set_ylabel(f'Time in reduced mode [{unit}]', fontsize=7)
    ax.set_xlim(min(nums) - 0.8, max(nums) + 0.8)
    ax.set_ylim(0, (bottom.max() if bottom.size and bottom.max() > 0 else 1) * 1.55)
    ax.yaxis.set_major_formatter(
        matplotlib.ticker.FuncFormatter(lambda v, _: f'{v:,.0f}'))
    return _fig_png(fig)


_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
           'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def monthly_chart_bytes(monthly_mwh: list[float],
                        width_in: float, height_in: float) -> bytes:
    """Monthly net energy [GWh] bars with the monthly mean."""
    gwh = [v / 1000 for v in monthly_mwh]
    fig, ax = _chart_axes(width_in, height_in)
    ax.bar(range(12), gwh, color='#24457E', edgecolor='white', linewidth=0.3, zorder=3)
    avg = sum(gwh) / 12
    ax.axhline(avg, color='#EB9E05', linewidth=1.2, linestyle='--',
               label=f'Mean  {avg:.1f} GWh', zorder=4)
    for i, v in enumerate(gwh):
        ax.text(i, v + max(gwh) * 0.02, f'{v:.0f}', ha='center', va='bottom',
                fontsize=5.5, color='#35496A')
    ax.legend(fontsize=6.5, frameon=False, loc='lower right',
              bbox_to_anchor=(1.0, 0.98), borderaxespad=0)
    ax.set_xticks(range(12))
    ax.set_xticklabels(_MONTHS)
    ax.set_ylabel('Net energy [GWh]', fontsize=7)
    ax.set_ylim(0, max(gwh) * 1.15)
    return _fig_png(fig)


def diurnal_chart_bytes(diurnal_mw: list[float], total_mw: float | None,
                        width_in: float, height_in: float) -> bytes:
    """Mean output by hour of day [MW], capacity factor on the right axis."""
    hrs = list(range(24))
    fig, ax = _chart_axes(width_in, height_in)
    ax.fill_between(hrs, diurnal_mw, color='#24457E', alpha=0.15, zorder=2)
    ax.plot(hrs, diurnal_mw, color='#24457E', linewidth=1.6, marker='o',
            markersize=2.5, zorder=3)
    avg = sum(diurnal_mw) / 24
    ax.axhline(avg, color='#EB9E05', linewidth=1.2, linestyle='--',
               label=f'Mean  {avg:.0f} MW', zorder=4)
    ax.legend(fontsize=6.5, framealpha=0.85, loc='lower left')
    ax.set_xticks(range(0, 24, 3))
    ax.set_xticklabels([f'{h:02d}:00' for h in range(0, 24, 3)])
    ax.set_xlim(0, 23)
    top = max(diurnal_mw) * 1.15
    ax.set_ylim(0, top)
    ax.set_xlabel('Hour of day', fontsize=7)
    ax.set_ylabel('Mean output [MW]', fontsize=7)
    if total_mw:
        ax2 = ax.twinx()
        ax2.set_ylim(0, top / total_mw * 100)
        ax2.set_ylabel('Capacity factor [%]', fontsize=7)
        ax2.tick_params(labelsize=6.5)
    return _fig_png(fig)


def _rose_axes(width_in: float, height_in: float, n: int):
    """Round polar axes on the left of a wide figure; the right-hand strip is
    left free for a colour bar or legend."""
    fig = plt.figure(figsize=(width_in, height_in), dpi=150)
    ax_h = 0.76
    ax_w = ax_h * height_in / width_in
    ax = fig.add_axes([0.10, 0.12, ax_w, ax_h], projection='polar')
    ax.set_theta_zero_location('N')
    ax.set_theta_direction(-1)
    ax.set_xticks(np.radians(np.arange(n) * 360 / n))
    ax.tick_params(labelsize=6.5, pad=1)
    ax.grid(alpha=0.35, linewidth=0.4)
    ax.set_facecolor('#F4F6F9')
    ax.set_rlabel_position(315)      # NW: usually the quietest sector
    fig.patch.set_facecolor('white')
    return fig, ax, 0.10 + ax_w          # right edge of the rose (fig fraction)


def _rose_png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=150)
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def wind_rose_bytes(sectors: list[str], freq: list[float], ws: list[float],
                    width_in: float, height_in: float) -> bytes:
    """Sector frequency [%] bars, coloured by free mean wind speed."""
    n = len(sectors)
    fig, ax, right = _rose_axes(width_in, height_in, n)
    theta = np.radians(np.arange(n) * 360 / n)
    norm = mcolors.Normalize(vmin=min(ws), vmax=max(ws))
    ax.bar(theta, freq, width=np.radians(360 / n) * 0.9,
           color=plt.cm.viridis(norm(ws)), edgecolor='white', linewidth=0.5, zorder=3)
    ax.set_xticklabels(sectors)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f'{v:.0f}%'))
    ax.tick_params(axis='y', labelsize=5.5)
    cax = fig.add_axes([right + 0.10, 0.22, 0.025, 0.56])
    cb = fig.colorbar(plt.cm.ScalarMappable(norm=norm, cmap='viridis'), cax=cax)
    cb.set_label('Mean wind speed [m/s]', fontsize=6.5)
    cb.ax.tick_params(labelsize=6)
    return _rose_png(fig)


def energy_rose_bytes(sectors: list[str], gross: list[float], net: list[float],
                      width_in: float, height_in: float) -> bytes:
    """Share of annual net energy per sector [%]: net bars, gross outline."""
    n = len(sectors)
    fig, ax, right = _rose_axes(width_in, height_in, n)
    theta = np.radians(np.arange(n) * 360 / n)
    tot = sum(net) or 1
    width = np.radians(360 / n) * 0.9
    ax.bar(theta, [g / tot * 100 for g in gross], width=width, fill=False,
           edgecolor='#35496A', linewidth=0.8, linestyle='--', zorder=3,
           label='Gross (no loss)')
    ax.bar(theta, [v / tot * 100 for v in net], width=width, color='#EB9E05',
           edgecolor='white', linewidth=0.5, zorder=4, label='Net (after wake\n+ curtailment)')
    ax.set_xticklabels(sectors)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f'{v:.0f}%'))
    ax.tick_params(axis='y', labelsize=5.5)
    h, l = ax.get_legend_handles_labels()
    fig.legend(h, l, fontsize=6.5, loc='center left',
               bbox_to_anchor=(right + 0.06, 0.5), framealpha=0.85)
    return _rose_png(fig)


# ─────────────────────────────────────────────────────────────────────────────
# python-pptx helpers
# ─────────────────────────────────────────────────────────────────────────────

def _layout_by_name(prs: Presentation, *names: str):
    """Return the first layout whose name matches any of the given names."""
    for name in names:
        for layout in prs.slide_layouts:
            if layout.name == name:
                return layout
    return prs.slide_layouts[min(6, len(prs.slide_layouts) - 1)]


def _set_slide_title(slide, text: str, font_size: int = 11):
    """Write text into the title placeholder (idx=0)."""
    for ph in slide.placeholders:
        if ph.placeholder_format.idx == 0:
            ph.text = text
            for para in ph.text_frame.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(font_size)
            return
    # Fallback: free textbox if no title placeholder
    tb  = slide.shapes.add_textbox(Inches(LM), Inches(0.28), Inches(9.0), Inches(0.35))
    p   = tb.text_frame.paragraphs[0]
    run = p.add_run()
    run.text           = text
    run.font.size      = Pt(font_size)
    run.font.bold      = True
    run.font.color.rgb = NAVY


_A_NS = 'http://schemas.openxmlformats.org/drawingml/2006/main'


def _tc_pr(cell):
    """Return <a:tcPr>, inserting it at position 0 in <a:tc> if absent."""
    tc = cell._tc
    pr = tc.find(f'{{{_A_NS}}}tcPr')
    if pr is None:
        pr = etree.Element(f'{{{_A_NS}}}tcPr')
        tc.insert(0, pr)
    return pr


def _apply_cell_borders(cell, color=BORDER_CLR, width_pt=1.0):
    """Solid 1pt border on all 4 sides of a table cell.

    Must be called before cell.fill.solid() — OOXML schema requires <a:lnL/R/T/B>
    to precede <a:solidFill> in <a:tcPr>, otherwise PowerPoint ignores the borders.
    """
    pr  = _tc_pr(cell)
    w   = str(int(width_pt * 12700))
    col = str(color)          # RGBColor.__str__ → 'RRGGBB'
    for tag in ('lnL', 'lnR', 'lnT', 'lnB'):
        old = pr.find(f'{{{_A_NS}}}{tag}')
        if old is not None:
            pr.remove(old)
        ln = etree.SubElement(pr, f'{{{_A_NS}}}{tag}',
                              w=w, cap='flat', cmpd='sng', algn='ctr')
        sf = etree.SubElement(ln, f'{{{_A_NS}}}solidFill')
        etree.SubElement(sf, f'{{{_A_NS}}}srgbClr', val=col)
        etree.SubElement(ln, f'{{{_A_NS}}}prstDash', val='solid')
        etree.SubElement(ln, f'{{{_A_NS}}}round')
        etree.SubElement(ln, f'{{{_A_NS}}}headEnd', type='none', w='med', len='med')
        etree.SubElement(ln, f'{{{_A_NS}}}tailEnd', type='none', w='med', len='med')


def _set_cell(cell, text: str, bg=None, fg=BLACK,
              bold=False, italic=False, size=8,
              align=PP_ALIGN.CENTER):
    # Margins + borders must be written before fill: OOXML requires <a:lnL/R/T/B>
    # to appear before <a:solidFill> in <a:tcPr>.
    pr = _tc_pr(cell)
    pr.set('marL', '57150')
    pr.set('marR', '57150')
    pr.set('marT', '38100')
    pr.set('marB', '25400')
    pr.set('anchor', 'ctr')

    _apply_cell_borders(cell)

    if bg is not None:
        cell.fill.solid()
        cell.fill.fore_color.rgb = bg

    tf = cell.text_frame
    tf.word_wrap = True
    cell.text = text
    p = tf.paragraphs[0]
    p.alignment = align
    # Size the (empty-)paragraph mark too: an empty cell otherwise falls back
    # to the 18 pt default and makes its row far taller than the rest.
    p.font.size = Pt(size)
    end = p._p.find(f'{{{_A_NS}}}endParaRPr')
    if end is None:
        end = etree.SubElement(p._p, f'{{{_A_NS}}}endParaRPr')
    end.set('sz', str(int(size * 100)))
    if p.runs:
        r = p.runs[0]
        r.font.name      = FONT_NAME
        r.font.size      = Pt(size)
        r.font.bold      = bold
        r.font.italic    = italic
        r.font.color.rgb = fg


def _mini_label(slide, text: str, x, y, w, h=Inches(0.20)):
    """Small bold navy section label."""
    tb  = slide.shapes.add_textbox(x, y, w, h)
    tf  = tb.text_frame
    tf.margin_top = tf.margin_bottom = tf.margin_left = tf.margin_right = Pt(0)
    p   = tf.paragraphs[0]
    run = p.add_run()
    run.text           = text
    run.font.size      = Pt(7.5)
    run.font.bold      = True
    run.font.color.rgb = NAVY


def _hmerge_row(tbl, row_idx: int, col_start: int, col_end: int):
    """Merge table cells horizontally from col_start to col_end (0-indexed)."""
    n_span = col_end - col_start + 1
    if n_span <= 1:
        return
    first_tc = tbl.cell(row_idx, col_start)._tc
    first_tc.set('gridSpan', str(n_span))
    for ci in range(col_start + 1, col_end + 1):
        tc = tbl.cell(row_idx, ci)._tc
        tc.set('hMerge', '1')
        # Clear text content of hidden cells
        txBody = tc.find(f'{{{_A_NS}}}txBody')
        if txBody is not None:
            for p_elem in txBody.findall(f'{{{_A_NS}}}p'):
                for r_elem in list(p_elem.findall(f'{{{_A_NS}}}r')):
                    p_elem.remove(r_elem)


# ─────────────────────────────────────────────────────────────────────────────
# Cover slide
# ─────────────────────────────────────────────────────────────────────────────

COVER_TITLE_PT     = 27.0   # template's cover title size
COVER_TITLE_MIN_PT = 14.0   # hard floor when shrinking a long title. Deliberately
                            # below tier 2's 20pt: a title smaller than its own
                            # subtitle still beats one that overlaps it.

# Text-block geometry [inches], measured off the branded reference cover. The
# layout's own 'Straight Connector' rule sits at 2.297"; the three tiers stack
# above it. A single-line title sits at COVER_TITLE_TOP — extra wrapped lines
# grow *upward* from there so the last line always stops just above tier 2.
COVER_TITLE_TOP = 1.167
COVER_TIER2_TOP = 1.639
COVER_TIER3_TOP = 2.042

_NARROW_CHARS = set("iljItf.,;:'\"|!()[]{}-")
_WIDE_CHARS   = set("MWmw@%")


def _est_text_width_in(text: str, pt: float, bold: bool = False) -> float:
    """Rough rendered width of `text` in inches for Arial at `pt`.

    Coarse per-character advance estimate — python-pptx cannot measure text, and
    this only needs to be good enough to decide line counts on the cover.
    """
    em    = pt / 72.0
    total = 0.0
    for ch in text:
        if ch == ' ':
            total += 0.28 * em
        elif ch in _NARROW_CHARS:
            total += 0.33 * em
        elif ch in _WIDE_CHARS:
            total += 0.87 * em
        elif ch.isupper() or ch.isdigit():
            total += 0.70 * em
        else:
            total += 0.55 * em
    return total * (1.06 if bold else 1.0)


def _fit_title_pt(text: str, box_w_in: float, avail_h_in: float) -> tuple[float, int]:
    """Largest title size that fits the space above tier 2, with its line count.

    Prefers one line at the full template size; if the text is too long, it
    shrinks — first far enough to wrap into a line count whose total height
    still clears tier 2. Returns (size_pt, lines).
    """
    size = COVER_TITLE_PT
    while True:
        lines  = max(1, math.ceil(_est_text_width_in(text, size, True) / box_w_in))
        if lines * size * 1.25 / 72 <= avail_h_in or size <= COVER_TITLE_MIN_PT:
            return size, lines
        size -= 0.5


def add_cover_slide(prs: Presentation, title: str,
                    subtitle: str = '', subsubtitle: str = ''):
    """Add a branded cover slide — title placeholder + two textbox tiers."""
    layout = _layout_by_name(prs,
                             'Cover_Renewables_Wind',
                             'Cover_Renewables_Solar',
                             'Cover_No Image',
                             'Cover_City Image',
                             'Cover_Regional Image')
    slide = prs.slides.add_slide(layout)

    # ── Tier 1: title placeholder (idx=0) ────────────────────────────────
    # The template ships this placeholder narrow (4.8") and bottom-anchored, so
    # a title that wraps grows *upward* out of the box and collides with the
    # tiers below. Widen it to the full text column, anchor to the top, and let
    # the text flow downward from a fixed top edge.
    title_ph   = None
    title_pt   = COVER_TITLE_PT
    title_left = LM
    for ph in slide.placeholders:
        if ph.placeholder_format.idx == 0:
            # Read the inherited position BEFORE writing any geometry: a
            # placeholder with no explicit <a:xfrm> gets one the moment we set
            # top/width, and its <a:off> x defaults to 0 — slamming the title
            # against the slide edge and taking tiers 2/3 (which take their x
            # from here) with it. Capture it, then write it back explicitly.
            title_left = ph.left
            ph.width = Inches(max(ph.width / 914400, RM - title_left / 914400))
            tf = ph.text_frame
            tf.word_wrap = True
            tf.vertical_anchor = MSO_ANCHOR.TOP
            ph.text = title
            box_w = ph.width / 914400
            # Everything from the header band down to tier 2 is the title's
            # to use — the fit has to be vertical, not just one-line-or-not.
            avail_h = COVER_TIER2_TOP - (HDR_H + 0.10) - 0.02
            title_pt, lines = _fit_title_pt(title, box_w, avail_h)
            for para in tf.paragraphs:
                for run in para.runs:
                    run.font.bold = True
                    run.font.size = Pt(title_pt)

            line_h = title_pt * 1.25 / 72
            # Grow upward, never down into tier 2 — but stay clear of the
            # master's header band.
            title_top = max(COVER_TITLE_TOP - (lines - 1) * line_h, HDR_H + 0.10)
            ph.top    = Inches(title_top)
            ph.left   = title_left          # restore: setting top zeroed it
            ph.height = Inches(max(ph.height / 914400, lines * line_h))
            title_ph  = ph
            break

    # Tiers 2 and 3 are pinned to the brand geometry, not to the title box, so
    # a wrapping title can never push them down onto the template's rule.
    H = prs.slide_height.inches
    sub_x = title_left / 914400
    sub_w = title_ph.width / 914400 if title_ph is not None else RM - sub_x
    sub_y    = min(COVER_TIER2_TOP, H - 0.90)
    subsub_y = min(COVER_TIER3_TOP, H - 0.42)

    # ── Tier 2: subtitle (orange, bold) ──────────────────────────────────
    if subtitle:
        tb = slide.shapes.add_textbox(
            Inches(sub_x), Inches(sub_y), Inches(sub_w), Inches(0.44))
        tf = tb.text_frame
        tf.margin_top = tf.margin_bottom = tf.margin_left = tf.margin_right = 0
        run = tf.paragraphs[0].add_run()
        run.text           = subtitle
        run.font.name      = FONT_NAME
        run.font.size      = Pt(20)
        run.font.bold      = True
        run.font.color.rgb = ORANGE

    # ── Tier 3: sub-subtitle (orange, smaller) ────────────────────────────
    if subsubtitle:
        tb = slide.shapes.add_textbox(
            Inches(sub_x), Inches(subsub_y), Inches(sub_w), Inches(0.35))
        tf = tb.text_frame
        tf.margin_top = tf.margin_bottom = tf.margin_left = tf.margin_right = 0
        run = tf.paragraphs[0].add_run()
        run.text           = subsubtitle
        run.font.name      = FONT_NAME
        run.font.size      = Pt(14)
        run.font.color.rgb = ORANGE


# ─────────────────────────────────────────────────────────────────────────────
# Per-calculation slide
# ─────────────────────────────────────────────────────────────────────────────

def add_calc_slide(prs: Presentation, d: dict, pdf_path: str,
                   blank_layout, losses: dict, shapes: list | None = None,
                   noise_overlay: dict | None = None):
    """
    Proportional layout respecting the template header/footer zones:
      Left  ~48%  – Key Metrics table  +  Per-WTG Wake Loss chart
      Right ~50%  – Satellite map (with WTG markers) or WindPRO PDF map

    Content starts at y = HDR_H + gap to avoid the master header image.
    """
    W = prs.slide_width.inches
    H = prs.slide_height.inches

    # Content zone — safely inside header/footer
    cx0  = LM                     # left edge  = 0.41"
    cy0  = HDR_H + 0.08           # top edge   ≈ 1.02"
    cw   = RM - LM                # total width = 9.18"
    ch   = FOOT_Y - cy0           # total height ≈ 4.24"

    # Panel widths
    left_w  = cw * 0.475          # ≈ 4.36"
    gap     = cw * 0.020          # ≈ 0.18"
    right_x = cx0 + left_w + gap  # ≈ 4.97"
    right_w = RM - right_x        # ≈ 4.62"

    slide = prs.slides.add_slide(blank_layout)
    _set_slide_title(slide, f"PARK Summary  ·  {d.get('calc_name', '')}")

    # ── Right panel: satellite map (never PDF) ────────────────────────────
    img = map_image_bytes(d.get('wtg_coords', {}), d.get('wtgs', []),
                          right_w, ch, rotor_m=d.get('rotor_m') or 0,
                          shapes=shapes, noise_overlay=noise_overlay)
    if img:
        pic = slide.shapes.add_picture(
            io.BytesIO(img),
            Inches(right_x), Inches(cy0),
            width=Inches(right_w), height=Inches(ch))
        # Remove the template's default thick border from the picture shape.
        # Two sources: direct <a:ln> in spPr, and theme lnRef in <p:style>.
        _PML_NS = 'http://schemas.openxmlformats.org/presentationml/2006/main'
        spPr = pic._element.spPr
        for old_ln in list(spPr.findall(f'{{{_A_NS}}}ln')):
            spPr.remove(old_ln)
        ln = etree.SubElement(spPr, f'{{{_A_NS}}}ln', w='0')
        etree.SubElement(ln, f'{{{_A_NS}}}noFill')
        style = pic._element.find(f'{{{_PML_NS}}}style')
        if style is not None:
            lnRef = style.find(f'{{{_A_NS}}}lnRef')
            if lnRef is not None:
                lnRef.set('idx', '0')
    else:
        ph = slide.shapes.add_textbox(
            Inches(right_x), Inches(cy0), Inches(right_w), Inches(ch))
        ph.text_frame.text = 'No WTG coordinates found in PDF\n(satellite map unavailable)'

    # ── Left panel: metrics ───────────────────────────────────────────────
    lbl_h    = 0.20
    tbl_h    = ch * 0.535
    gap_mid  = 0.08
    chart_lbl_y = cy0 + lbl_h + tbl_h + gap_mid
    chart_h  = FOOT_Y - chart_lbl_y - lbl_h - 0.05

    p50 = d.get('p50_aep_mwh', 0)
    mw  = d.get('total_mw', 0)
    n   = d.get('num_wtgs', 0)
    flh = round(p50 / mw) if mw else 0
    cf  = f"{p50 / (mw * 8760) * 100:.1f}%" if mw else '-'

    min_sp = d.get('min_spacing_d')
    metrics = [
        ('Date',            d.get('calc_date', '-')),
        ('Turbines',        f"{n} × {d.get('wtg_model', '-')}"),
        ('Rotor diameter',  f"{d.get('rotor_m', '-')} m"),
        ('Closest WTG pair', f"{min_sp:.1f}D" if min_sp else '-'),
        ('Hub height',      f"{int(d.get('hub_m', 0) or 0)} m"),
        ('Total capacity',  f"{mw} MW"),
        ('Gross AEP',       f"{d.get('gross_aep_mwh', 0)/1000:.1f} GWh"),
        ('Wake loss',       f"{d.get('wake_loss_pct', 0):.1f}%"),
        *([('Curtailment loss', f"{d['curtailment_loss_pct']:.1f}%")]
          if _is_curtailed(d) else []),
        ('Park AEP',        f"{d.get('park_yield_mwh', 0)/1000:.1f} GWh"),
        ('P50 AEP',         f"{p50/1000:.1f} GWh"),
        ('Capacity factor', cf),
    ]
    highlight = {'Gross AEP', 'P50 AEP'}

    # Layout above is sized for the standard 11 rows; extra rows (e.g.
    # curtailment loss) grow the table and push the wake chart down.
    if len(metrics) > 11:
        tbl_h      *= len(metrics) / 11
        chart_lbl_y = cy0 + lbl_h + tbl_h + gap_mid
        chart_h     = FOOT_Y - chart_lbl_y - lbl_h - 0.05

    _mini_label(slide, 'Results Summary',
                Inches(cx0), Inches(cy0), Inches(left_w))

    tbl = slide.shapes.add_table(
        len(metrics), 2,
        Inches(cx0), Inches(cy0 + lbl_h),
        Inches(left_w), Inches(tbl_h)
    ).table
    half = int(Inches(left_w) * 0.50)
    tbl.columns[0].width = half
    tbl.columns[1].width = int(Inches(left_w)) - half

    for ri, (label, value) in enumerate(metrics):
        hl     = label in highlight
        lbl_fg = ORANGE if hl else WHITE
        dat_fg = ORANGE if hl else BLACK
        _set_cell(tbl.cell(ri, 0), label, bg=DARK_NAVY, fg=lbl_fg,
                  bold=hl, size=8, align=PP_ALIGN.LEFT)
        _set_cell(tbl.cell(ri, 1), value, bg=WHITE, fg=dat_fg,
                  bold=hl, size=8)
        tbl.rows[ri].height = Inches(0.164)

    # ── Left panel: wake chart ────────────────────────────────────────────
    wtgs = d.get('wtgs', [])
    if wtgs and chart_h > 0.5:
        _mini_label(slide, 'Per-WTG Wake Loss [%]',
                    Inches(cx0), Inches(chart_lbl_y), Inches(left_w))

        chart_png = wake_chart_bytes(
            wtgs,
            avg_pct=d.get('wake_loss_pct', 0),
            width_in=left_w * 0.95,
            height_in=chart_h * 0.85)
        slide.shapes.add_picture(
            io.BytesIO(chart_png),
            Inches(cx0),
            Inches(chart_lbl_y + lbl_h),
            width=Inches(left_w),
            height=Inches(chart_h))


# ─────────────────────────────────────────────────────────────────────────────
# Summary comparison table slide
# ─────────────────────────────────────────────────────────────────────────────

def add_summary_slide(prs: Presentation, datasets: list[dict],
                      blank_layout, losses: dict):
    """Final slide: comparison table, one column per calculation."""
    cx0 = LM
    cy0 = HDR_H + 0.08
    cw  = RM - LM
    ch  = FOOT_Y - cy0

    slide = prs.slides.add_slide(blank_layout)
    _set_slide_title(slide, 'PARK Calculation Summary')
    any_curtailed = any(_is_curtailed(d) for d in datasets)

    def _gwh(key):
        return lambda d: f"{d[key]/1000:.1f}" if d.get(key) else '-'
    def _pct(key):
        return lambda d: f"{d[key]:.1f}%" if d.get(key) is not None else '-'
    def _plain(key):
        return lambda d: str(d[key]) if d.get(key) is not None else '-'
    def _loss(k):
        # Use per-PDF losses stored on each dataset (set by build()); fall back
        # to the global losses dict if not present.
        def fn(d):
            v = d.get('_losses', losses).get(k)
            return 'ignored' if v is None else f'{v:.1f}%'
        return fn

    rows = [
        ('Calculation date',                  _plain('calc_date'),      'normal'),
        ('Manufacturer / WTG name',           _plain('manufacturer'),   'bold'),
        ('Rotor diameter [m]',                _plain('rotor_m'),        'normal'),
        ('Closest WTG pair [D]',
            lambda d: f"{d['min_spacing_d']:.1f}D" if d.get('min_spacing_d') else '-',
            'normal'),
        ('Rated power [MW]',                  _plain('rated_mw'),       'normal'),
        ('Nameplate [MW]',                    _plain('total_mw'),       'orange'),
        ('Hub Height [m]',
            lambda d: str(int(d['hub_m'])) if d.get('hub_m') else '-', 'bold'),
        ('Number of WTGs',                    _plain('num_wtgs'),       'bold'),
        ("Mean free wind speed [m/s]",        _plain('mean_free_ws'),   'normal'),
        ("Mean reduced wind speed [m/s]",     _plain('mean_reduced_ws'),'normal'),
        ('Gross Yield [GWh]',                 _gwh('gross_aep_mwh'),    'bold'),
        ('Wake Losses [%]',                   _pct('wake_loss_pct'),    'bold'),
        *([('Curtailment Losses [%]',
            lambda d: f"{d.get('curtailment_loss_pct') or 0:.1f}%", 'bold'),
           ('Park Yield [GWh]  (wake + curtailment)',
            _gwh('park_yield_mwh'), 'bold')]
          if any_curtailed else
          [('Park Yield [GWh]  (wake only)', _gwh('park_yield_mwh'), 'bold')]),
        ('Loss Assumptions:',                 lambda _: '',             'section'),
        ('  Temp derating loss [%]',          _loss('Temp derating loss [%]'),          'indent_dark'),
        ('  Availability loss [%]',           _loss('Availability loss [%]'),           'indent'),
        ('  Electrical loss [%]',             _loss('Electrical loss [%]'),             'indent'),
        ('  Turbine performance loss [%]',    _loss('Turbine performance loss [%]'),    'indent'),
        ('  Degradation [%]',                 _loss('Degradation [%]'),                 'indent'),
        ('P50 AEP [GWh]  (incl. losses)',     _gwh('p50_aep_mwh'),     'orange'),
        ('AEP difference vs. baseline [%]',   None,                    'bold'),
        ('Energy per turbine [GWh/yr]',
            lambda d: f"{d['p50_aep_mwh']/1000/d['num_wtgs']:.1f}"
                if d.get('p50_aep_mwh') and d.get('num_wtgs') else '-', 'bold'),
        ('Capacity factor (after losses) [%]',
            lambda d: f"{d['p50_aep_mwh']/(d['total_mw']*8760)*100:.1f}%"
                if d.get('p50_aep_mwh') and d.get('total_mw') else '-', 'normal'),
    ]

    n_cols = 1 + len(datasets)
    n_rows = 1 + len(rows)

    tbl = slide.shapes.add_table(
        n_rows, n_cols,
        Inches(cx0), Inches(cy0),
        Inches(cw), Inches(ch)
    ).table

    label_w = int(Inches(cw) * 0.36)
    data_w  = (int(Inches(cw)) - label_w) // len(datasets)
    tbl.columns[0].width = label_w
    for i in range(1, n_cols):
        tbl.columns[i].width = data_w

    # Header row — dark navy throughout
    _set_cell(tbl.cell(0, 0), '', bg=DARK_NAVY)
    for ci, d in enumerate(datasets):
        _set_cell(tbl.cell(0, ci + 1),
                  d.get('calc_name', f'Calc {ci+1}'),
                  bg=DARK_NAVY, fg=WHITE, bold=True, size=6.5)
    tbl.rows[0].height = Inches(0.164)

    base_p50 = datasets[0].get('p50_aep_mwh') if datasets else None

    for ri, (label, val_fn, style) in enumerate(rows):
        is_orange  = style == 'orange'
        is_indent  = style in ('indent', 'indent_dark')
        is_bold    = style in ('bold', 'orange', 'section')
        font_size  = 5.5 if is_indent else 6.5

        # Label column: always dark navy bg
        lbl_fg = ORANGE if is_orange else WHITE
        _set_cell(tbl.cell(ri + 1, 0), label.lstrip(),
                  bg=DARK_NAVY, fg=lbl_fg,
                  bold=is_bold and not is_indent,
                  italic=is_indent, size=font_size, align=PP_ALIGN.LEFT)

        # Data columns: always white bg; grey text for loss/indent rows
        dat_fg = ORANGE if is_orange else (GREY if is_indent else BLACK)

        # 'indent' rows (fixed losses) — same value for every calc → merge cells
        if style == 'indent' and len(datasets) > 1:
            const_val = val_fn(datasets[0]) if val_fn else '-'
            for ci in range(len(datasets)):
                _set_cell(tbl.cell(ri + 1, ci + 1),
                          const_val if ci == 0 else '',
                          bg=WHITE, fg=dat_fg,
                          bold=False, italic=True, size=font_size)
            _hmerge_row(tbl, ri + 1, 1, len(datasets))
        else:
            for ci, d in enumerate(datasets):
                if label == 'AEP difference vs. baseline [%]':
                    if ci == 0 or base_p50 is None:
                        val = '-'
                    elif d.get('p50_aep_mwh'):
                        diff = (d['p50_aep_mwh'] - base_p50) / base_p50 * 100
                        val  = f'{diff:+.1f}%'
                    else:
                        val = '-'
                else:
                    val = val_fn(d) if val_fn else '-'

                _set_cell(tbl.cell(ri + 1, ci + 1), val,
                          bg=WHITE, fg=dat_fg,
                          bold=is_bold and not is_indent,
                          italic=is_indent, size=font_size)

        tbl.rows[ri + 1].height = Inches(0.139 if is_indent else 0.164)


# ─────────────────────────────────────────────────────────────────────────────
# Appendix: curtailment summary (one slide per curtailed calculation)
# ─────────────────────────────────────────────────────────────────────────────

def _footnote(slide, text: str, note_h: float = 0.16):
    tb = slide.shapes.add_textbox(Inches(LM), Inches(FOOT_Y - note_h),
                                  Inches(RM - LM), Inches(note_h))
    tb.text_frame.word_wrap = True
    p = tb.text_frame.paragraphs[0]
    p.text = text
    p.font.size = Pt(6)
    p.font.italic = True
    p.font.name = FONT_NAME
    p.font.color.rgb = GREY


def _has_profile(d: dict) -> bool:
    p = d.get('profile') or {}
    return any(k in p for k in ('monthly_mwh', 'diurnal_mw', 'energy_net', 'wind_freq'))


def add_profile_appendix_slide(prs: Presentation, d: dict, blank_layout):
    """
    Appendix slide: monthly + diurnal generation (top), wind rose + energy
    rose (bottom).  Panels with no data in the PDF are left out.
    """
    p = d.get('profile', {})
    cx0, cy0 = LM, HDR_H + 0.08
    cw       = RM - LM
    col_w    = cw * 0.49
    col2_x   = cx0 + cw - col_w
    lbl_h, note_h, gap = 0.20, 0.16, 0.08
    row_h    = (FOOT_Y - note_h - cy0 - 2 * lbl_h - gap) / 2
    row2_y   = cy0 + lbl_h + row_h + gap

    slide = prs.slides.add_slide(blank_layout)
    _set_slide_title(slide, f"Appendix · Generation Profile  ·  {d.get('calc_name', '')}")

    def _place(png, x, y, w, h, square=False):
        if square:                       # keep roses round, centred in the cell
            side = min(w, h)
            x, w, h = x + (w - side) / 2, side, side
        slide.shapes.add_picture(io.BytesIO(png), Inches(x), Inches(y),
                                 width=Inches(w), height=Inches(h))

    if p.get('monthly_mwh'):
        _mini_label(slide, 'Monthly Net Energy [GWh]', Inches(cx0), Inches(cy0), Inches(col_w))
        _place(monthly_chart_bytes(p['monthly_mwh'], col_w * 0.95, row_h * 0.9),
               cx0, cy0 + lbl_h, col_w, row_h)
    if p.get('diurnal_mw'):
        _mini_label(slide, 'Diurnal Profile — Mean Output by Hour',
                    Inches(col2_x), Inches(cy0), Inches(col_w))
        _place(diurnal_chart_bytes(p['diurnal_mw'], d.get('total_mw'),
                                   col_w * 0.95, row_h * 0.9),
               col2_x, cy0 + lbl_h, col_w, row_h)
    if p.get('wind_freq'):
        _mini_label(slide, 'Wind Rose — Frequency [%]',
                    Inches(cx0), Inches(row2_y), Inches(col_w))
        _place(wind_rose_bytes(p['wind_sectors'], p['wind_freq'], p['wind_ws'],
                               col_w, row_h),
               cx0, row2_y + lbl_h, col_w, row_h)
    if p.get('energy_net'):
        _mini_label(slide, 'Energy Rose — Share of Annual Energy [%]',
                    Inches(col2_x), Inches(row2_y), Inches(col_w))
        _place(energy_rose_bytes(p['sectors'], p['energy_gross'], p['energy_net'],
                                 col_w, row_h),
               col2_x, row2_y + lbl_h, col_w, row_h)

    note = ('Source: WindPRO PARK Time varying AEP + Production Analysis. '
            'Net of wake/curtailment, before loss assumptions.')
    if p.get('wind_pages'):
        n = p['wind_pages']
        note += (f' Wind rose: free-stream values averaged over the {n} WTG '
                 f'wind-data page{"s" if n != 1 else ""} in the PDF.')
    _footnote(slide, note)


def add_curtailment_appendix_slide(prs: Presentation, d: dict, blank_layout):
    """
    Appendix slide for a curtailed calc:
      Left  – summary table + curtailment loss by direction
      Right – per-WTG curtailment loss + time in each reduced mode
    """
    c    = d.get('curtailment', {})
    wtgs = d.get('wtgs', [])

    cx0, cy0 = LM, HDR_H + 0.08
    cw, ch   = RM - LM, FOOT_Y - (HDR_H + 0.08)
    left_w   = cw * 0.475
    right_x  = cx0 + left_w + cw * 0.020
    right_w  = RM - right_x
    lbl_h    = 0.20
    note_h   = 0.16

    slide = prs.slides.add_slide(blank_layout)
    _set_slide_title(slide, f"Appendix · Curtailment  ·  {d.get('calc_name', '')}")

    # ── Summary table ─────────────────────────────────────────────────────
    pct   = d.get('curtailment_loss_pct') or 0.0
    mwh   = d.get('curtailment_mwh')
    types = ', '.join(c.get('by_type', {})) or '-'
    hours = c.get('hours', {})
    unit  = 'h/yr' if c.get('hours_per_step') else 'steps'
    n_curt = sum(1 for w in wtgs if w.get('curtailment_pct', 0) > 0)
    worst  = max(wtgs, key=lambda w: w.get('curtailment_pct', 0), default=None)
    sec, spct = c.get('sectors', []), c.get('sector_pct', [])
    tot_h  = [sum(v.values()) for v in hours.values()]

    rows = [
        ('Curtailment type',     types),
        ('Curtailment loss',     f"{pct:.1f}%" + (f"  ({mwh/1000:.1f} GWh/yr)" if mwh else '')),
        ('Active period',        ', '.join(c.get('time_windows', [])) or 'All hours'),
        ('Reduced modes used',   ', '.join(c.get('modes', [])) or '-'),
        ('WTGs with loss',       f"{n_curt} of {len(wtgs)}"),
        ('Highest WTG loss',     f"{worst.get('name') or 'WTG ' + str(worst['wtg_num'])}"
                                 f" · {worst['curtailment_pct']:.1f}%"
                                 if worst else '-'),
        ('Most affected sector', f"{sec[spct.index(max(spct))]} · {max(spct):.1f}%"
                                 if spct and sec else '-'),
        ('Reduced-mode time (avg / WTG)',
                                 f"{sum(tot_h)/len(wtgs):,.0f} {unit}" if tot_h and wtgs else '-'),
    ]
    row_h = 0.164
    tbl_h = row_h * len(rows)
    _mini_label(slide, 'Curtailment Summary', Inches(cx0), Inches(cy0), Inches(left_w))
    tbl = slide.shapes.add_table(len(rows), 2, Inches(cx0), Inches(cy0 + lbl_h),
                                 Inches(left_w), Inches(tbl_h)).table
    half = int(Inches(left_w) * 0.50)
    tbl.columns[0].width = half
    tbl.columns[1].width = int(Inches(left_w)) - half
    for ri, (label, value) in enumerate(rows):
        hl = label == 'Curtailment loss'
        _set_cell(tbl.cell(ri, 0), label, bg=DARK_NAVY, fg=ORANGE if hl else WHITE,
                  bold=hl, size=8, align=PP_ALIGN.LEFT)
        _set_cell(tbl.cell(ri, 1), value, bg=WHITE, fg=ORANGE if hl else BLACK,
                  bold=hl, size=8)
        tbl.rows[ri].height = Inches(row_h)

    # ── Left lower: by direction ─────────────────────────────────────────
    # Rendered table rows run ~0.20" (8 pt + cell margins), not row_h.
    sec_y = cy0 + lbl_h + len(rows) * 0.20 + 0.10
    sec_h = FOOT_Y - note_h - sec_y - lbl_h - 0.05
    if sec and spct and sec_h > 0.5:
        _mini_label(slide, 'Curtailment Loss by Direction [%]',
                    Inches(cx0), Inches(sec_y), Inches(left_w))
        png = curtailment_sector_chart_bytes(sec, spct, left_w * 0.95, sec_h * 0.9)
        slide.shapes.add_picture(io.BytesIO(png), Inches(cx0), Inches(sec_y + lbl_h),
                                 width=Inches(left_w), height=Inches(sec_h))

    # ── Right: per-WTG loss + time in reduced modes ──────────────────────
    half_h = (FOOT_Y - note_h - cy0 - 2 * lbl_h - 0.10) / 2
    if wtgs:
        _mini_label(slide, 'Per-WTG Curtailment Loss [%]',
                    Inches(right_x), Inches(cy0), Inches(right_w))
        png = curtailment_wtg_chart_bytes(wtgs, pct, right_w * 0.95, half_h * 0.9)
        slide.shapes.add_picture(io.BytesIO(png), Inches(right_x), Inches(cy0 + lbl_h),
                                 width=Inches(right_w), height=Inches(half_h))
    if hours and c.get('modes'):
        y2 = cy0 + lbl_h + half_h + 0.10
        _mini_label(slide, f'Time in Reduced Modes [{unit}]',
                    Inches(right_x), Inches(y2), Inches(right_w))
        png = curtailment_hours_chart_bytes(
            hours, c['modes'], [w['wtg_num'] for w in wtgs] or list(hours),
            right_w * 0.95, half_h * 0.9, unit=unit, wtgs=wtgs)
        slide.shapes.add_picture(io.BytesIO(png), Inches(right_x), Inches(y2 + lbl_h),
                                 width=Inches(right_w), height=Inches(half_h))

    # ── Footnote ─────────────────────────────────────────────────────────
    scale = c.get('hours_per_step')
    note = ('Source: WindPRO PARK Production Analysis and Curtailment assumptions. '
            'Losses are calculated on wake-reduced wind speed. ')
    note += (f'Reduced-mode time = rule time steps applied × {scale:.3f} '
             '(PDF scaling factor), assuming hourly time steps.'
             if scale else 'Reduced-mode time shown as raw rule time steps.')
    tb = slide.shapes.add_textbox(Inches(cx0), Inches(FOOT_Y - note_h),
                                  Inches(cw), Inches(note_h))
    tb.text_frame.word_wrap = True
    p = tb.text_frame.paragraphs[0]
    p.text = note
    p.font.size = Pt(6)
    p.font.italic = True
    p.font.name = FONT_NAME
    p.font.color.rgb = GREY


# ─────────────────────────────────────────────────────────────────────────────
# Public build() — called by both CLI and Streamlit app
# ─────────────────────────────────────────────────────────────────────────────

def build(pdf_paths: list[str],
          template_path: str | None = None,
          losses: dict | None = None,
          cover_title: str = 'XXWF Prelim Yield Estimates',
          cover_subtitle: str = 'Version Y',
          cover_subsubtitle: str = '',
          losses_per_pdf: list[dict] | None = None,
          shapes: list | None = None,
          shapes_per_calc: list[list] | None = None,
          noise_overlays: list | None = None) -> bytes:
    """
    Extract data from each PDF, build the presentation, return .pptx bytes.

    Parameters
    ----------
    pdf_paths      : ordered list of WindPRO PARK PDF paths
    template_path  : .pptx template (slide master / layouts preserved)
    losses         : default loss assumptions dict; defaults to DEFAULT_LOSSES
    cover_title    : title text for the cover slide
    cover_subtitle    : heading 2 on cover (orange)
    cover_subsubtitle : heading 3 on cover (orange, smaller)
    losses_per_pdf : optional per-PDF loss dicts (same length as pdf_paths);
                     when supplied, each PDF uses its own loss assumptions
    """
    if losses is None:
        losses = DEFAULT_LOSSES

    datasets, pdf_strs = [], []
    for i, p in enumerate(pdf_paths):
        data = extract(str(p))
        per = losses_per_pdf[i] if losses_per_pdf else losses
        apply_losses(data, per)
        data['_losses'] = per   # carried through to summary slide
        datasets.append(data)
        pdf_strs.append(str(p))

    if template_path and Path(template_path).exists():
        prs = Presentation(template_path)
        # Remove template example slides (keep slide master / layouts).
        # Must drop from _rels too, else python-pptx writes orphaned parts
        # to the ZIP causing duplicate slide XML entries.
        sldIdLst = prs.slides._sldIdLst
        for slide in list(prs.slides):
            slide_part = slide.part
            for rId, rel in prs.part._rels.items():
                if getattr(rel, '_target', None) is slide_part:
                    prs.part._rels._rels.pop(rId, None)
                    break
        for el in list(sldIdLst):
            sldIdLst.remove(el)
    else:
        prs = Presentation()
        prs.slide_width  = Inches(10)
        prs.slide_height = Inches(5.63)

    blank_layout = _layout_by_name(prs, 'Content_Blank')

    # Cover slide
    add_cover_slide(prs, cover_title, cover_subtitle, cover_subsubtitle)

    # Per-calculation slides
    for i, (data, pdf_str) in enumerate(zip(datasets, pdf_strs)):
        per_shapes  = shapes_per_calc[i]  if shapes_per_calc  else shapes
        per_noise   = noise_overlays[i]   if noise_overlays   else None
        add_calc_slide(prs, data, pdf_str, blank_layout, losses,
                       shapes=per_shapes, noise_overlay=per_noise)

    # Summary table slide (needs at least one dataset — its column widths
    # divide by the calculation count)
    if datasets:
        add_summary_slide(prs, datasets, blank_layout, losses)

    # Appendix, grouped per calculation: generation profile + roses, then
    # (curtailed calcs only) the curtailment summary
    for data in datasets:
        if _has_profile(data):
            add_profile_appendix_slide(prs, data, blank_layout)
        if _is_curtailed(data) and data.get('curtailment'):
            add_curtailment_appendix_slide(prs, data, blank_layout)

    buf = io.BytesIO()
    prs.save(buf)
    buf.seek(0)
    return buf.read()


# ─────────────────────────────────────────────────────────────────────────────
# CLI entry point
# ─────────────────────────────────────────────────────────────────────────────

def main(folder=None):
    # folder: where to look for the default template / PARK_*.pdf and where to
    # write the output deck. The tool-repo shims pass their own directory; a
    # direct invocation falls back to the current working directory.
    args = sys.argv[1:]
    folder = Path(folder) if folder is not None else Path.cwd()

    template_path = None
    if '--template' in args:
        idx = args.index('--template')
        template_path = args[idx + 1]
        args = args[:idx] + args[idx + 2:]

    if template_path is None:
        default_tpl = folder / 'template01.pptx'
        if default_tpl.exists():
            template_path = str(default_tpl)
            print(f'Using default template: {default_tpl.name}')

    pdf_paths = [str(Path(p)) for p in args] if args \
        else [str(p) for p in sorted(folder.glob('PARK_*.pdf'))]

    if not pdf_paths:
        print('No PARK_*.pdf files found. Pass PDF paths as arguments.')
        sys.exit(1)

    print(f'Processing {len(pdf_paths)} PDF(s)…')
    for p in pdf_paths:
        d = extract(p)
        apply_losses(d, DEFAULT_LOSSES)
        n_coords = len(d.get('wtg_coords', {}))
        print(f'  {Path(p).name}')
        print(f'    {len(d["wtgs"])} WTGs | '
              f'Gross {d.get("gross_aep_mwh",0)/1000:.1f} GWh | '
              f'Wake {d.get("wake_loss_pct",0):.1f}% | '
              f'P50 {d.get("p50_aep_mwh",0)/1000:.1f} GWh | '
              f'{n_coords} coords')

    from datetime import date
    today = date.today()
    subsubtitle = f"{_ordinal(today.day)} {today.strftime('%B %Y')}"
    pptx_bytes = build(pdf_paths, template_path, cover_subsubtitle=subsubtitle)

    out = folder / 'park_summary.pptx'
    out.write_bytes(pptx_bytes)
    print(f'\nSaved → {out}')


if __name__ == '__main__':
    main()
