"""
Wind Turbine Noise Contour Analyser
=====================================
Estimates A-weighted noise contours for a given wind turbine layout
using the ISO 9613-2 simplified propagation model.

Inputs
------
  WTG layout        CSV  — columns X, Y (projected metres)
  Hub height        metres above local ground
  Sound power data  octave-band or 1/3-octave-band Lw (dB re 1 pW),
                    entered manually or loaded from a CSV file
  Terrain elevation local XYZ/CSV file  OR  SRTM auto-download (OpenTopoData)
  EPSG code         projected coordinate system of the WTG file

Propagation model  (ISO 9613-2 simplified method)
--------------------------------------------------
  Per octave band f:
    Lp_f  = Lw_f − Adiv − Aatm_f − Agr_f

    Adiv  = 20·log10(d_slant) + 11       [dB]  geometric divergence
    Aatm  = α_f · d_slant / 1000         [dB]  atmospheric absorption (ISO 9613-1)
    Agr   = As + Am + Ar                 [dB]  ground effect (ISO 9613-2:1996 §7.3 Table 3)
              As, Ar  frequency-specific height functions a′–d′ (125–1000 Hz),
                      constant −1.5(1−G) at 2000–8000 Hz, −1.5 at 63 Hz
              Am = −3q(1−G),  q = max(1 − 30(hs+hr)/dp, 0)
              For tall turbines (hs >> 10 m) the height terms vanish and
              q = 0 for dp < 30(hs+hr), giving Agr ≈ −3(1−G) dB

  A-weighted SPL per band:
    Lp_A_f = Lp_f + ΔA_f

  Total at receiver (energy sum over bands and over all turbines):
    Lp_A = 10·log10( Σ_turbines Σ_bands 10^(Lp_A_f/10) )

  Terrain shielding  ISO 9613-2 §8 optional — dominant ridge barrier:
                     A_bar = 10·log₁₀(3 + 20·Nf), Nf = 2δf/c, capped 20 dB
                     Disabled by default (use_shielding=False).

Outputs
-------
  wind_noise_results.png   — 4-panel figure (satellite map, terrain map,
                             distance-decay curve, octave-band spectrum)
  wind_noise_levels.csv    — full noise grid  (X, Y, Lp_A_dBA columns)

Dependencies
------------
  pip install numpy pandas scipy matplotlib requests pyproj
  pip install contextily          # satellite / Bing tile basemaps
"""

import warnings
import numpy as np
import pandas as pd
import matplotlib
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import matplotlib.patheffects as mpe
from matplotlib.gridspec import GridSpec
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.path import Path as MplPath

from scipy.interpolate import griddata
from scipy.ndimage import map_coordinates
from scipy.spatial import cKDTree

warnings.filterwarnings("ignore")

# ── optional dependencies ────────────────────────────────────────────────────
try:
    import pyproj  # noqa: F401 — availability flag for SRTM auto-download (shared.srtm)
    _HAS_PYPROJ = True
except Exception:
    _HAS_PYPROJ = False

try:
    import contextily as cx
    _HAS_CTX = True
except ImportError:
    _HAS_CTX = False


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION — edit these defaults before running
# ══════════════════════════════════════════════════════════════════════════════

# Turbine / site
DEFAULT_HUB_HEIGHT_M    = 150     # hub height above local ground (m)
DEFAULT_RECEIVER_HT_M   = 4.0    # receptor height above local ground (m) — SA Guidelines 2021
DEFAULT_GROUND_FACTOR   = 0.5    # G: 0 = hard (paved/water) … 1 = soft (grass/crops) — SA Guidelines 2021: G=0.5

# Coordinate system
DEFAULT_EPSG            = 7850  # EPSG code for projected WTG coordinates

# Noise grid
DEFAULT_GRID_RESOLUTION = 200    # grid points per side (N × N)
DEFAULT_GRID_BUFFER_M   = 4000   # buffer around turbine bounding box (m)
DEFAULT_CONTOUR_LEVELS  = [25, 30, 35, 40, 45, 50, 55, 60]  # dB(A) contour levels to draw

# SRTM terrain download (when no local XYZ file is provided)
SRTM_BUFFER_M           = 5000   # download area buffer beyond layout (m)
SRTM_GRID_N             = 40     # elevation grid points per axis


# ══════════════════════════════════════════════════════════════════════════════
# Acoustic constants
# ══════════════════════════════════════════════════════════════════════════════

OCTAVE_BANDS = [63, 125, 250, 500, 1000, 2000, 4000, 8000]  # Hz

# A-weighting corrections (dB) per octave-band centre frequency
A_WEIGHTING = {
    63: -26.2, 125: -16.1, 250: -8.6,  500: -3.2,
    1000:  0.0, 2000:  1.2, 4000:  1.0, 8000: -1.1,
}

# Atmospheric absorption α (dB/km) at 10 °C, 80 % RH — ISO 9613-1 (SA Guidelines 2021)
ALPHA_ATM = {
    63: 0.1, 125: 0.4,  250: 1.0,   500: 2.0,
    1000: 3.6, 2000: 8.8, 4000: 29.0, 8000: 104.6,
}

# 1/3-octave → parent octave band
# Note: int(12.5)=12 and int(31.5)=31, so float inputs from spreadsheets resolve correctly
THIRD_OCT_TO_OCT = {
    # Sub-44.5 Hz bands are below ISO 9613-2's range; rolled into the 63 Hz octave.
    # int() handles both 31.5 Hz (→31) and 32 Hz nominal variants.
    10: 63,  12: 63,  16: 63,  20: 63,  25: 63,  31: 63,  32: 63,  40: 63,
     50: 63,   63: 63,   80: 63,
    100: 125,  125: 125, 160: 125,
    200: 250,  250: 250, 315: 250,
    400: 500,  500: 500, 630: 500,
    800: 1000, 1000: 1000, 1250: 1000,
    1600: 2000, 2000: 2000, 2500: 2000,
    3150: 4000, 4000: 4000, 5000: 4000,
    6300: 8000, 8000: 8000, 10000: 8000,
}

# A-weighting corrections (dB) at 1/3-octave centre frequencies (IEC 61672-1)
# Integer keys match int(freq) convention used in THIRD_OCT_TO_OCT (12→12.5 Hz, 31→31.5 Hz)
A_WEIGHTING_THIRD_OCT = {
    10: -70.4, 12: -63.4, 16: -56.7, 20: -50.5, 25: -44.7, 31: -39.4, 32: -39.1, 40: -34.6,
    50: -30.2,  63: -26.2,  80: -22.5, 100: -19.1, 125: -16.1, 160: -13.4,
    200: -10.9, 250:  -8.6, 315:  -6.6, 400:  -4.8, 500:  -3.2, 630:  -1.9,
    800:  -0.8, 1000:  0.0, 1250:  0.6, 1600:   1.0, 2000:  1.2, 2500:  1.3,
    3150:  1.2, 4000:  1.0, 5000:  0.5, 6300:  -0.1, 8000: -1.1, 10000: -2.5,
}

# Default 1/3-octave reduction vs. octave band for manual entry
_THIRD_OCT_DEFAULT_OFFSET = -4.8   # ≈ 10·log10(1/3)

# GE 164-6.0 octave-band SWL defaults (derived from GE 164_6.0_sound_power_levels.xlsx)
_DEFAULT_LW = {
    63: 88.1, 125: 93.6, 250: 98.1,  500: 100.7,
    1000: 102.3, 2000: 100.1, 4000: 92.6, 8000: 76.8,
}

# Noise contour fill colours (green → yellow → orange → red → purple)
_NOISE_COLOURS = [
    "#27ae60", "#a9d65d", "#f9ca24", "#f0932b", "#eb4d4b", "#8e44ad", "#2d3436",
]


# ══════════════════════════════════════════════════════════════════════════════
# Band conversion utilities
# ══════════════════════════════════════════════════════════════════════════════

def third_oct_to_octave(third_oct: dict, a_weighted: bool = False) -> dict:
    """Energy-sum 1/3-octave levels into octave bands.

    Returns unweighted Lw per octave band, ready for the ISO 9613-2
    propagation model (which applies A-weighting itself).

    a_weighted=True: inputs are Lwa (A-weighted) per band. The sum is taken
    over **A-weighted** energy and the parent octave's band-centre weighting is
    then removed, so the octave band carries the same A-weighted energy as the
    1/3-octave data it came from.

    Why not un-A-weight each band first and sum that (the pre-2026-08-27
    method)? Because A-weighting varies enormously across the 63 Hz octave's
    children — −70.4 dB at 10 Hz vs −22.5 dB at 80 Hz. Un-weighting a 10 Hz
    entry of 59.9 dB(A) yields 130.3 dB unweighted, which swamps the octave;
    propagation then re-weights the whole band at 63 Hz's −26.2 dB and hands
    ~44 dB of that weighting back. On a Nordex N175 sheet (data from 10 Hz)
    that over-stated the 63 Hz octave by 16.6 dB and receptor levels by up to
    9.6 dB(A) at 3 km. Summing A-weighted energy is invariant to this: the
    overall Lw,A of the result equals a direct energy sum of the source Lwa.

    Sub-44.5 Hz bands are still folded into 63 Hz rather than propagated
    separately — ISO 9613-2 defines no absorption or ground coefficients below
    63 Hz — but they now contribute only their true (negligible) A-weighted
    energy.
    """
    energy = {f: 0.0 for f in OCTAVE_BANDS}
    for freq, val in third_oct.items():
        parent = THIRD_OCT_TO_OCT.get(int(freq))
        if parent is not None and float(val) > 0.0:
            # 0/blank = no data for that band; treating a 0.0 Lwa entry as real
            # would inject phantom infrasound energy
            energy[parent] += 10.0 ** (float(val) / 10.0)
    if a_weighted:
        # Sum was over A-weighted energy — strip the parent's band-centre
        # weighting so the caller still receives unweighted Lw.
        return {f: 10.0 * np.log10(max(e, 1e-30)) - A_WEIGHTING[f]
                for f, e in energy.items()}
    return {f: 10.0 * np.log10(max(e, 1e-30)) for f, e in energy.items()}


def overall_lwa(Lw_bands: dict) -> float:
    """Overall A-weighted sound power level from octave-band dict."""
    lwa_energy = sum(
        10.0 ** ((Lw_bands[f] + A_WEIGHTING[f]) / 10.0)
        for f in OCTAVE_BANDS if f in Lw_bands)
    return 10.0 * np.log10(max(lwa_energy, 1e-30))


def apply_lw_uncertainty(Lw_bands: dict, margin_db: float) -> dict:
    """Add a flat uncertainty margin to every populated sound power band.

    The OEM/guideline uncertainty convention: a flat allowance on the source
    spectrum. ISO 9613-2 is linear in Lw, so +N dB here is exactly +N dB at
    every receptor — no re-weighting or energy summing is needed. Mirrors the
    "add an octave to LWA" workbook (per-band Lwa + margin, then re-summed).

    Bands equal to 0.0 are **no-data** (see `third_oct_to_octave`) and are left
    untouched — offsetting one would turn a blank band into a real one.

    Apply this **once**, where the source modes (preset / CSV / manual)
    converge; applying it per-mode would double-count or silently miss a mode.
    """
    if not margin_db or not Lw_bands:
        return dict(Lw_bands)
    return {f: (v + margin_db if v else v) for f, v in Lw_bands.items()}


# ══════════════════════════════════════════════════════════════════════════════
# ISO 9613-2 ground effect — vectorised
# ══════════════════════════════════════════════════════════════════════════════

def _ground_effect_all_bands(dp: np.ndarray, hs: np.ndarray,
                               hr: float, G: float) -> dict:
    """
    ISO 9613-2:1996 §7.3 ground effect — Table 3 formulas.

    Uses the standard frequency-specific height functions a′–d′ and the
    distance-dependent q factor for Am.  For tall wind turbines (hs >> 10 m)
    the exponential height terms vanish and q = 0 while dp < 30(hs+hr),
    so As ≈ Ar ≈ −1.5(1−G) and Am = 0, giving Agr ≈ −3(1−G) dB.

    Parameters
    ----------
    dp  : (N,) horizontal source-to-receiver distance (m)
    hs  : (N,) source height above local ground (m)
    hr  : receiver height above local ground (m)
    G   : ground factor  0 = hard (paved/water)  →  1 = soft (grass/crops)

    Returns
    -------
    dict {freq_hz: Agr_array (N,)}  — negative = ground enhancement (higher noise)
    """
    dp = np.maximum(dp, 1.0)

    # Middle-region q factor — zero while source/receiver regions overlap
    q = np.maximum(1.0 - 30.0 * (hs + hr) / dp, 0.0)

    # Table 3 height functions (h in metres, dp in metres).
    # Exponentials vanish for h >> 10 m so tall-turbine As/Ar → −1.5(1−G).
    def a_prime(h):
        return (1.5
                + 3.0 * np.exp(-0.12 * (h - 5.0)) * (1.0 - np.exp(-dp / 50.0))
                + 5.7 * np.exp(-0.09 * h ** 2)    * (1.0 - np.exp(-2.8e-6 * dp ** 2)))

    def b_prime(h):
        return 1.5 + 8.6  * np.exp(-0.09 * h ** 2) * (1.0 - np.exp(-dp / 50.0))

    def c_prime(h):
        return 1.5 + 14.0 * np.exp(-0.46 * h ** 2) * (1.0 - np.exp(-dp / 50.0))

    def d_prime(h):
        return 1.5 + 5.0  * np.exp(-0.5  * h ** 2) * (1.0 - np.exp(-dp / 50.0))

    ones = np.ones_like(dp)
    result = {}
    for f in OCTAVE_BANDS:
        if f == 63:
            # No G-dependence at 63 Hz per Table 3
            As = -1.5 * ones
            Ar = -1.5 * ones
            Am = -3.0 * q
        elif f == 125:
            As = -1.5 + G * a_prime(hs)
            Ar = (-1.5 + G * a_prime(hr)) * ones
            Am = -3.0 * q * (1.0 - G)
        elif f == 250:
            As = -1.5 + G * b_prime(hs)
            Ar = (-1.5 + G * b_prime(hr)) * ones
            Am = -3.0 * q * (1.0 - G)
        elif f == 500:
            As = -1.5 + G * c_prime(hs)
            Ar = (-1.5 + G * c_prime(hr)) * ones
            Am = -3.0 * q * (1.0 - G)
        elif f == 1000:
            As = -1.5 + G * d_prime(hs)
            Ar = (-1.5 + G * d_prime(hr)) * ones
            Am = -3.0 * q * (1.0 - G)
        else:  # 2000, 4000, 8000 Hz
            As = -1.5 * (1.0 - G) * ones
            Ar = -1.5 * (1.0 - G) * ones
            Am = -3.0 * q * (1.0 - G)
        result[f] = As + Am + Ar
    return result


# ══════════════════════════════════════════════════════════════════════════════
# ISO 9613-2 §8 terrain shielding — vectorised
# ══════════════════════════════════════════════════════════════════════════════

def _shielding_attenuation(tx: float, ty: float, zs: float,
                            rx_flat: np.ndarray, ry_flat: np.ndarray,
                            zr: np.ndarray, d_slant: np.ndarray,
                            elev_grid: np.ndarray,
                            x0: float, y0: float,
                            dx_grid: float, dy_grid: float,
                            n_samples: int = 30) -> dict:
    """
    ISO 9613-2 §8 barrier attenuation for terrain shielding, all receivers at once.

    Samples terrain at n_samples points along each source→receiver path,
    finds the highest terrain point above the line of sight (the dominant
    barrier), computes the Fresnel path-length difference δ, and returns
    A_bar per octave band.  Returns zero where terrain does not break LOS.

    Parameters
    ----------
    tx, ty    : source (turbine) XY position
    zs        : source height (turbine elevation + hub height, m AMSL)
    rx_flat   : (N,) receiver X positions
    ry_flat   : (N,) receiver Y positions
    zr        : (N,) receiver heights (terrain elev + hr, m AMSL)
    d_slant   : (N,) 3-D source→receiver distance (m)
    elev_grid : (M, M) terrain elevation on the noise mesh
    x0, y0    : origin of elev_grid (xx[0,0], yy[0,0])
    dx_grid   : column spacing of elev_grid (m)
    dy_grid   : row spacing of elev_grid (m)

    Returns
    -------
    dict {freq_hz: A_bar (N,)} — barrier attenuation per octave band (dB)
    """
    N_pts = len(rx_flat)

    # Convert XY positions to fractional row/col indices in elev_grid
    row_r = (ry_flat - y0) / dy_grid  # (N,)
    col_r = (rx_flat - x0) / dx_grid  # (N,)
    row_s = (ty - y0) / dy_grid       # scalar
    col_s = (tx - x0) / dx_grid       # scalar

    # Intermediate sample fractions (exclude endpoints — those are source/receiver)
    t_vals = np.linspace(0.05, 0.95, n_samples)  # (K,)

    # Fractional indices for all sample points × all receivers  →  (K, N)
    rows = row_s + t_vals[:, None] * (row_r[None, :] - row_s)
    cols = col_s + t_vals[:, None] * (col_r[None, :] - col_s)

    # Bilinear interpolation on the elevation grid (clamped at edges)
    terrain = map_coordinates(
        elev_grid, [rows.ravel(), cols.ravel()],
        order=1, mode="nearest",
    ).reshape(n_samples, N_pts)  # (K, N) — terrain elev at each sample

    # Straight line-of-sight elevation at each sample fraction
    los = zs + t_vals[:, None] * (zr[None, :] - zs)  # (K, N)

    # Terrain height above line of sight (positive = terrain breaks LOS)
    excess = terrain - los  # (K, N)
    max_excess = excess.max(axis=0)         # (N,)
    k_bar      = excess.argmax(axis=0)      # (N,) — dominant barrier index

    barrier_mask = max_excess > 0.0         # True where terrain blocks LOS

    # Barrier position in plan and elevation
    t_bar = t_vals[k_bar]                            # (N,) — fraction along path
    z_bar = terrain[k_bar, np.arange(N_pts)]         # (N,) — barrier top elevation

    xb = tx + t_bar * (rx_flat - tx)
    yb = ty + t_bar * (ry_flat - ty)

    # 3-D path lengths source→barrier and barrier→receiver
    d_sb = np.sqrt((xb - tx) ** 2 + (yb - ty) ** 2 + (z_bar - zs) ** 2)
    d_br = np.sqrt((rx_flat - xb) ** 2 + (ry_flat - yb) ** 2 + (zr - z_bar) ** 2)

    # Path-length difference δ (non-negative by the triangle inequality)
    delta = np.maximum(d_sb + d_br - d_slant, 0.0)

    # ISO 9613-2 §8.2: A_bar = 10·log10(3 + 20·Nf), max 20 dB per single edge
    result = {}
    for f in OCTAVE_BANDS:
        Nf = 2.0 * delta * float(f) / 340.0
        A_bar = np.where(
            barrier_mask,
            np.minimum(10.0 * np.log10(np.maximum(3.0 + 20.0 * Nf, 1e-10)), 20.0),
            0.0,
        )
        result[f] = A_bar
    return result


# ══════════════════════════════════════════════════════════════════════════════
# Noise grid computation
# ══════════════════════════════════════════════════════════════════════════════

def compute_noise_grid(wtg_xy: np.ndarray,
                        wtg_elevs: np.ndarray,
                        Lw_bands: dict,
                        hub_height: float,
                        xx: np.ndarray,
                        yy: np.ndarray,
                        elev_grid: np.ndarray,
                        hr: float = 1.5,
                        G: float = 0.5,
                        use_shielding: bool = False) -> np.ndarray:
    """
    A-weighted noise grid (energy sum from all turbines) — ISO 9613-2.

    Parameters
    ----------
    wtg_xy        : (N_wtg, 2)  turbine projected XY coordinates
    wtg_elevs     : (N_wtg,)    terrain elevation at each turbine
    Lw_bands      : {freq_hz: Lw_dB}  octave-band SWL (same for all turbines)
    hub_height    : hub height above local ground (m)
    xx, yy        : (M, M) output mesh grids (projected CRS)
    elev_grid     : (M, M) terrain elevation at grid points (m)
    hr            : receiver height above ground (m)
    G             : ground factor  0 = hard  …  1 = soft
    use_shielding : apply ISO 9613-2 §8 terrain barrier attenuation

    Returns
    -------
    noise_grid : (M, M) A-weighted SPL in dB(A)
    """
    shape        = xx.shape
    grid_pts     = np.column_stack([xx.ravel(), yy.ravel()])
    g_elev_flat  = elev_grid.ravel()
    energy_total = np.zeros(len(grid_pts))

    # Precompute grid metadata needed for terrain profile sampling
    if use_shielding:
        _x0  = float(xx[0, 0])
        _y0  = float(yy[0, 0])
        _dx  = float(xx[0, 1] - xx[0, 0]) if xx.shape[1] > 1 else 1.0
        _dy  = float(yy[1, 0] - yy[0, 0]) if yy.shape[0] > 1 else 1.0

    for i, (pos, w_elev) in enumerate(zip(wtg_xy, wtg_elevs)):
        diffs = grid_pts - pos
        dp    = np.sqrt(diffs[:, 0] ** 2 + diffs[:, 1] ** 2)
        dp    = np.maximum(dp, 1.0)

        # Effective hub height above receiver-level terrain
        delta_z = float(w_elev) - g_elev_flat      # positive when turbine is uphill
        hs_eff  = np.maximum(hub_height + delta_z, 1.0)

        # Slant distance source → receiver
        d_slant = np.sqrt(dp ** 2 + np.maximum(hs_eff - hr, 0.0) ** 2)
        d_slant = np.maximum(d_slant, 1.0)

        Agr = _ground_effect_all_bands(dp, hs_eff, hr, G)

        # Terrain shielding — ISO 9613-2 §8 barrier attenuation
        if use_shielding:
            zs_src  = float(w_elev) + hub_height
            zr_recv = g_elev_flat + hr
            A_bar   = _shielding_attenuation(
                float(pos[0]), float(pos[1]), zs_src,
                grid_pts[:, 0], grid_pts[:, 1], zr_recv, d_slant,
                elev_grid, _x0, _y0, _dx, _dy)

        band_energy = np.zeros(len(grid_pts))
        for f in OCTAVE_BANDS:
            Lw = Lw_bands.get(f)
            if Lw is None:
                continue
            Adiv   = 20.0 * np.log10(d_slant) + 11.0
            Aatm   = ALPHA_ATM[f] * d_slant / 1000.0
            Atotal = Adiv + Aatm + Agr[f]
            if use_shielding:
                Atotal = Atotal + A_bar[f]
            Lp_A   = Lw - Atotal + A_WEIGHTING[f]
            band_energy += 10.0 ** (Lp_A / 10.0)

        energy_total += band_energy

    noise_flat = 10.0 * np.log10(np.maximum(energy_total, 1e-30))
    return noise_flat.reshape(shape)


# ══════════════════════════════════════════════════════════════════════════════
# Terrain elevation — download or interpolate
# ══════════════════════════════════════════════════════════════════════════════

def _build_elev_interp(xyz: pd.DataFrame):
    """Return a callable that interpolates elevation at arbitrary (N,2) XY points."""
    pts  = xyz[["X", "Y"]].values.astype(float)
    vals = xyz["Z"].values.astype(float)
    tree = cKDTree(pts)

    def _interp(xy: np.ndarray) -> np.ndarray:
        xy   = np.atleast_2d(xy).astype(float)
        elev = griddata(pts, vals, xy, method="linear")
        mask = np.isnan(elev)
        if mask.any():
            _, idx = tree.query(xy[mask])
            elev[mask] = vals[idx]
        return elev

    return _interp


# ══════════════════════════════════════════════════════════════════════════════
# Plotting helpers
# ══════════════════════════════════════════════════════════════════════════════

def _terrain_overlay(ax, xx, yy, elev_grid, n_levels=15, alpha=0.35):
    """Filled terrain + contour lines overlay."""
    valid = ~np.isnan(elev_grid)
    if not valid.any():
        return
    lo = np.nanpercentile(elev_grid, 2)
    hi = np.nanpercentile(elev_grid, 98)
    if hi <= lo:
        return
    levels = np.linspace(lo, hi, n_levels)
    ax.contourf(xx, yy, elev_grid, levels=levels, cmap="terrain", alpha=alpha)
    ax.contour(xx, yy, elev_grid, levels=levels,
               colors="grey", linewidths=0.3, alpha=0.50)


def _format_map_axis(ax):
    ax.set_aspect("equal", adjustable="box")
    ax.ticklabel_format(style="sci", scilimits=(0, 0), axis="both")
    ax.set_xlabel("Easting (m)", fontsize=22)
    ax.set_ylabel("Northing (m)", fontsize=22)
    ax.tick_params(labelsize=20)


def _noise_cmap_norm(levels):
    n      = len(levels) - 1
    colors = (_NOISE_COLOURS * ((n // len(_NOISE_COLOURS)) + 1))[:n]
    cmap   = mcolors.ListedColormap(colors)
    norm   = mcolors.BoundaryNorm(levels, len(colors))
    return cmap, norm


def _add_noise_contours(ax, xx, yy, noise_grid, levels, alpha_fill=0.55):
    """Draw filled + labelled noise contours.  Returns contourf handle."""
    cmap, norm = _noise_cmap_norm(levels)
    cf = ax.contourf(xx, yy, noise_grid, levels=levels,
                     cmap=cmap, norm=norm, alpha=alpha_fill, extend="both")
    cl = ax.contour(xx, yy, noise_grid, levels=levels,
                    colors="black", linewidths=0.8, alpha=0.9)
    ax.clabel(cl, fmt="%g dB(A)", fontsize=18, inline=True)
    return cf


def _make_wtg_marker():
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


def _scatter_turbines(ax, wtg_xy, label=True):
    ax.scatter(wtg_xy[:, 0], wtg_xy[:, 1],
               marker=_WTG_MARKER, s=400, c="white", edgecolors="black",
               linewidths=1.2, zorder=10)
    if label:
        for i, pos in enumerate(wtg_xy):
            ax.annotate(
                f"T{i + 1}", pos, xytext=(5, 4),
                textcoords="offset points", fontsize=18,
                color="white", fontweight="bold",
                path_effects=[mpe.withStroke(linewidth=2, foreground="black")])


def _scatter_receptors(ax, receptor_xy, receptor_levels, receptor_names=None):
    crit_35 = 35.0
    crit_40 = 40.0
    for i, (pos, lvl) in enumerate(zip(receptor_xy, receptor_levels)):
        colour = "#e74c3c" if lvl > crit_40 else ("#f39c12" if lvl > crit_35 else "#2ecc71")
        ax.scatter(pos[0], pos[1], marker="D", s=80, c=colour,
                   edgecolors="black", linewidths=1.0, zorder=11)
        name = receptor_names[i] if receptor_names else f"R{i + 1}"
        label = f"{name}\n{lvl:.1f} dB(A)"
        ax.annotate(
            label, pos, xytext=(6, 4), textcoords="offset points",
            fontsize=18, fontweight="bold", color="white",
            path_effects=[mpe.withStroke(linewidth=2, foreground="black")])


def _add_satellite(ax, epsg_code, bing_key=None) -> bool:
    """Try to add a satellite basemap.  Returns True if successful."""
    if not _HAS_CTX:
        return False
    try:
        if bing_key:
            source = cx.providers.Bing.Aerial(apikey=bing_key)
        else:
            source = cx.providers.Esri.WorldImagery
        cx.add_basemap(ax, crs=f"EPSG:{epsg_code}",
                       source=source, attribution=False, zoom="auto")
        return True
    except Exception as exc:
        print(f"  Warning: satellite basemap unavailable — {exc}")
        return False


# ══════════════════════════════════════════════════════════════════════════════
# Main plot
# ══════════════════════════════════════════════════════════════════════════════

def plot_results(wtg_xy: np.ndarray,
                 noise_grid: np.ndarray,
                 xx: np.ndarray, yy: np.ndarray,
                 elev_grid: np.ndarray,
                 Lw_bands: dict,
                 hub_height: float,
                 contour_levels: list,
                 epsg_code: int,
                 use_satellite: bool = True,
                 bing_key: str = None,
                 alpha_fill: float = 0.55,
                 save_path: str = None,
                 receptor_xy: np.ndarray = None,
                 receptor_levels: np.ndarray = None,
                 receptor_names: list = None):
    """
    Four-panel figure:
      Top-left  : satellite (or terrain) + noise contours  — main planning map
      Top-right : smooth noise-level heatmap               — technical view
      Bot-left  : noise level vs. distance from centroid
      Bot-right : input octave-band Lw spectrum + A-weighted levels
    """
    fig = plt.figure(figsize=(44, 36))
    fig.suptitle(
        f"Wind Turbine Noise Contour Analysis  ·  "
        f"Hub height {hub_height:.0f} m  ·  ISO 9613-2 simplified model",
        fontsize=30, fontweight="bold", y=0.99)

    gs = GridSpec(2, 3, figure=fig,
                  height_ratios=[3, 1], width_ratios=[1, 1, 1],
                  hspace=0.30, wspace=0.28,
                  left=0.04, right=0.97, top=0.96, bottom=0.05)

    ax_sat   = fig.add_subplot(gs[0, :])   # full-width top
    ax_ter   = fig.add_subplot(gs[1, 0])
    ax_decay = fig.add_subplot(gs[1, 1])
    ax_spec  = fig.add_subplot(gs[1, 2])

    cmap, norm = _noise_cmap_norm(contour_levels)
    xmin, xmax = float(xx.min()), float(xx.max())
    ymin, ymax = float(yy.min()), float(yy.max())

    # ── Panel 1 : satellite + noise contours ─────────────────────────────────
    ax_sat.set_xlim(xmin, xmax)
    ax_sat.set_ylim(ymin, ymax)

    sat_ok = False
    if use_satellite:
        sat_ok = _add_satellite(ax_sat, epsg_code, bing_key)
        ax_sat.set_xlim(xmin, xmax)
        ax_sat.set_ylim(ymin, ymax)

    if not sat_ok:
        _terrain_overlay(ax_sat, xx, yy, elev_grid, alpha=0.50)
    else:
        _terrain_overlay(ax_sat, xx, yy, elev_grid, alpha=0.20)

    _add_noise_contours(ax_sat, xx, yy, noise_grid, contour_levels,
                        alpha_fill=alpha_fill)
    _scatter_turbines(ax_sat, wtg_xy)

    legend_handles = [Line2D([0], [0], marker=_WTG_MARKER, color="w",
                             markerfacecolor="white", markeredgecolor="black",
                             markersize=14, label="Wind turbine")]
    if receptor_xy is not None and receptor_levels is not None:
        _scatter_receptors(ax_sat, receptor_xy, receptor_levels, receptor_names)
        legend_handles.append(
            Line2D([0], [0], marker="D", color="w",
                   markerfacecolor="yellow", markeredgecolor="black",
                   markersize=8, label="Sensitive receptor"))

    ax_sat.set_title(
        "Noise Contour Map" + (" — Satellite" if sat_ok else " — Terrain"),
        fontsize=26, fontweight="bold")
    _format_map_axis(ax_sat)
    ax_sat.legend(handles=legend_handles, loc="upper left", fontsize=20, framealpha=0.85)

    # Colourbar for Panel 1
    sm = plt.cm.ScalarMappable(cmap=cmap, norm=norm)
    sm.set_array([])
    cb1 = fig.colorbar(sm, ax=ax_sat, shrink=0.80, pad=0.02, aspect=28)
    cb1.set_label("A-weighted SPL  dB(A)", fontsize=20)
    cb1.ax.tick_params(labelsize=18)
    cb1.set_ticks(contour_levels)

    # ── Panel 2 : smooth noise heatmap ───────────────────────────────────────
    ax_ter.pcolormesh(xx, yy, noise_grid, cmap=cmap, norm=norm,
                      shading="auto", alpha=0.90)
    _terrain_overlay(ax_ter, xx, yy, elev_grid, alpha=0.25)
    _scatter_turbines(ax_ter, wtg_xy)
    if receptor_xy is not None and receptor_levels is not None:
        _scatter_receptors(ax_ter, receptor_xy, receptor_levels, receptor_names)
    ax_ter.set_title("Noise Level Heatmap — Terrain", fontsize=14, fontweight="bold")
    _format_map_axis(ax_ter)
    cb2 = fig.colorbar(sm, ax=ax_ter, shrink=0.80, pad=0.02, aspect=28)
    cb2.set_label("A-weighted SPL  dB(A)", fontsize=11)
    cb2.ax.tick_params(labelsize=10)
    cb2.set_ticks(contour_levels)

    # ── Panel 3 : distance-decay ──────────────────────────────────────────────
    centroid   = wtg_xy.mean(axis=0)
    noise_flat = noise_grid.ravel()
    grid_pts   = np.column_stack([xx.ravel(), yy.ravel()])
    r_from_cen = np.sqrt(((grid_pts - centroid) ** 2).sum(axis=1))
    r_max      = float(r_from_cen.max())

    bin_edges = np.linspace(0, r_max, 60)
    bin_r, bin_max = [], []
    for j in range(len(bin_edges) - 1):
        mask = (r_from_cen >= bin_edges[j]) & (r_from_cen < bin_edges[j + 1])
        if mask.sum() > 0:
            bin_r.append(0.5 * (bin_edges[j] + bin_edges[j + 1]))
            bin_max.append(float(noise_flat[mask].max()))

    ax_decay.plot(bin_r, bin_max, "b-", lw=2.0, label="Max dB(A)")
    for lv in contour_levels:
        ax_decay.axhline(lv, color="grey", lw=0.7, linestyle="--", alpha=0.7)
        ax_decay.text(r_max * 0.97, lv + 0.4, f"{lv:g}", fontsize=11,
                      ha="right", va="bottom", color="grey")

    # Mark approximate contour radii
    for lv in contour_levels:
        mask_lv = noise_flat >= lv
        if mask_lv.any():
            r_lv = float(r_from_cen[mask_lv].max())
            ax_decay.axvline(r_lv, color="grey", lw=0.5, linestyle=":", alpha=0.6)

    ax_decay.set_xlabel("Distance from layout centroid (m)", fontsize=13)
    ax_decay.set_ylabel("Max A-weighted SPL  dB(A)", fontsize=13)
    ax_decay.set_title("Noise vs. Distance from Layout Centroid",
                        fontsize=14, fontweight="bold")
    ax_decay.set_xlim(0, r_max)
    y_lo = max(min(contour_levels) - 5, 15)
    y_hi = max(float(noise_flat[np.isfinite(noise_flat)].max()) + 3, 60)
    ax_decay.set_ylim(y_lo, y_hi)
    ax_decay.grid(True, alpha=0.3)
    ax_decay.tick_params(labelsize=12)

    # Contour distance table as text
    table_lines = [f"{'Level':>8}  {'Max radius':>12}"]
    table_lines.append("─" * 23)
    for lv in contour_levels:
        mask_lv = noise_flat >= lv
        r_lv    = float(r_from_cen[mask_lv].max()) if mask_lv.any() else 0.0
        table_lines.append(f"{lv:>5g} dB(A)  {r_lv:>7.0f} m")
    ax_decay.text(
        0.98, 0.97, "\n".join(table_lines),
        transform=ax_decay.transAxes, fontsize=11, ha="right", va="top",
        fontfamily="monospace",
        bbox=dict(boxstyle="round,pad=0.4", facecolor="#f0f0f0",
                  edgecolor="#aaaaaa", linewidth=0.8, alpha=0.92))

    # ── Panel 4 : octave-band spectrum ────────────────────────────────────────
    freqs    = [str(f) for f in OCTAVE_BANDS]
    lw_vals  = [Lw_bands.get(f, 0.0) for f in OCTAVE_BANDS]
    lwa_vals = [Lw_bands.get(f, 0.0) + A_WEIGHTING[f] for f in OCTAVE_BANDS]

    x_pos = np.arange(len(OCTAVE_BANDS))
    bar_w = 0.38
    bars1 = ax_spec.bar(x_pos - bar_w / 2, lw_vals,  bar_w, label="Lw (dB)",
                         color="#3498db", edgecolor="black", linewidth=0.5)
    bars2 = ax_spec.bar(x_pos + bar_w / 2, lwa_vals, bar_w, label="Lw,A (dB(A))",
                         color="#e67e22", edgecolor="black", linewidth=0.5)

    for bar, val in zip(bars1, lw_vals):
        if val > 0:
            ax_spec.text(bar.get_x() + bar.get_width() / 2, val + 0.4,
                          f"{val:.0f}", ha="center", va="bottom", fontsize=11)
    for bar, val in zip(bars2, lwa_vals):
        if val > -60:
            ax_spec.text(bar.get_x() + bar.get_width() / 2,
                          max(val, ax_spec.get_ylim()[0] if ax_spec.get_ylim()[1] else 0) + 0.4,
                          f"{val:.0f}", ha="center", va="bottom", fontsize=11)

    lw_total  = 10.0 * np.log10(sum(10.0 ** (v / 10.0) for v in lw_vals if v > 0))
    lwa_total = overall_lwa(Lw_bands)

    ax_spec.set_xticks(x_pos)
    ax_spec.set_xticklabels([f"{f}\nHz" for f in OCTAVE_BANDS], fontsize=12)
    ax_spec.set_ylabel("Level (dB / dB(A))", fontsize=13)
    ax_spec.set_title("Input Sound Power Spectrum", fontsize=14, fontweight="bold")
    ax_spec.legend(fontsize=12, loc="upper right")
    ax_spec.grid(axis="y", alpha=0.3)
    ax_spec.tick_params(labelsize=12)

    note = (f"Overall Lw = {lw_total:.1f} dB re 1 pW  "
            f"  |  Overall Lw,A = {lwa_total:.1f} dB(A)  "
            f"  |  Hub height = {hub_height:.0f} m  "
            f"  |  Turbines = {len(wtg_xy)}")
    fig.text(0.5, 0.008, note, ha="center", va="bottom", fontsize=14,
             fontweight="bold",
             bbox=dict(boxstyle="round,pad=0.4", facecolor="#fffbe6",
                       edgecolor="#c8a800", linewidth=1.2, alpha=0.92))

    if save_path:
        fig.savefig(save_path, dpi=150, bbox_inches="tight")
        print(f"  Figure saved → {save_path}")

    return fig
