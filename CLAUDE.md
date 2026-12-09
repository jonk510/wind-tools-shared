# wind-tools-shared

Shared library backing all the wind/solar Streamlit tools. Installed by each
tool via a pinned `git+https://…wind-tools-shared.git@<commit>` in its
`requirements.txt`. **Current pin: `9d4a073`** — both windpro tools
(WP_park_summary, WP_park_noise_summary) repinned 2026-12-09 (named WTGs keep
WindPRO names, numbered WTGs renumbered N→S; curtailed PARK
PDF support + appendix: generation profile/roses + curtailment slides + new DEFAULT_LOSSES 3.0/2.0/1.5/1.5
+ per-page memory release in `extract()`; don't hold pdfplumber
pages open — several 50-page PDFs blew Streamlit Cloud's ~1 GB limit). wind_noise_analyser is on `8a18e38` (needs `report_style`),
era5_gwa_wind_tool on `ec673fc` (report_style), and the other remote tools
remain on `6227f2f`/`ac91265` — repin lazily when next touched.

## Modules
- `style.py` — `apply_theme()`, `page_header()`, `plotly_dark_layout()` (the
  dark terminal-green brand; single source of the on-screen Streamlit CSS).
- `report_style.py` — **single source of the PDF *report* look** (print sibling
  of `style.py`): deep-pine + emerald palette tokens (`PINE`, `GREEN`, …), page
  geometry (`A4_PORTRAIT`/`A4_LANDSCAPE`, `MARGIN_L`/`CONTENT_W`), `RCPARAMS`, and
  orientation-agnostic layout primitives (`page_chrome`, `section_band`,
  `h1`/`h2`, `para`, `bullet`, `equation`, `render_table`, `chart_style`). Each
  report-producing tool composes its pages from these and passes in its own text
  (disclaimer, section titles). Change a colour / rule / font here and every
  tool's next-built PDF follows. Used by `era5_gwa_wind_tool/report_gen.py`,
  `wind_noise_analyser/report_gen.py`, and `solar_analysis_output/app.py`
  (`_build_pdf`).
- `srtm.py` — `fetch_srtm_elevation`, `fetch_point_elevation` (OpenTopoData;
  bounded caches + per-batch retry).
- `timezone_lookup.py` — `get_timezone(lat, lon)` (TimezoneFinder wrapper).
- `csv_loader.py` — `load_csv` (BOM strip + delimiter auto-detect).
- `csv_export.py` — `csv_bytes` / `write_csv` / `CSV_ENCODING`: the **only**
  way any tool should render a user-facing CSV. Encodes `utf-8-sig` so Excel
  decodes UTF-8 on double-click; plain `.encode()` (or passing a `str` to
  `st.download_button`) makes Excel fall back to the ANSI codepage and turns
  `°C` into `Â°C`, `—` into `â€”`, `R²` into `RÂ²`.
- `geo_loaders.py` — shapefile / KMZ point loaders.
- `epsg_selector.py` — Streamlit EPSG picker with MGA presets.
- `wtg_presets.py` — power curves + WTG acoustic spectra (from `data/*.xlsx`).
- `acoustics.py` — ISO 9613-2 noise engine (octave-band SPL, ground effect,
  optional §8 terrain shielding, 4-panel plot). Single source for the noise
  tool + windpro_park_noise_summary (each keeps a thin re-export shim named
  `wind_noise_analyser.py`). `fetch_srtm_elevation` lives in `srtm.py`, not here.
- `windpro_park.py` — WindPRO PARK-summary engine (PDF extraction, matplotlib
  maps/charts, python-pptx `build()`, CLI `main(folder=...)`). Superset with
  noise-overlay code import-guarded via `HAS_NOISE` (imports `acoustics`+`srtm`),
  so the noise-less results_summary tool imports it without acoustics deps. Both
  windpro tools keep a thin `park_summary.py` shim. Per-WTG rows go through
  `_parse_wtg_row()`, which handles numbered (`1Yes …`) and named (`WT01 Yes …`,
  name kept in `w['name']`; labels via `_wtg_labels`/`_wtg_xticks`) WTGs, the "other losses" layout and the curtailed layout (extra
  `Curtailment loss [%]` column). Add any new PDF layout there + a
  `tests/self_check.py` case.
- `fulcrum/` — Fulcrum3D SODAR/FlightDECK loader subpackage.
- `tests/self_check.py` — offline checks for the pure-logic helpers.

## Test
- `python tests/self_check.py` (run from repo root — the parent dir must be on
  the path since this repo *is* the `shared` package).

## Packaging gotchas (critical)
- Modules live at the **repo root** (flat), mapped via
  `[tool.setuptools] packages=["shared","shared.fulcrum"]` +
  `[tool.setuptools.package-dir] shared="."`. Build backend MUST be
  `setuptools.build_meta`.
- **Any new subpackage** must be added to `packages` explicitly, or pip won't
  install it. Verify: `pip install --no-deps --target /tmp/x .` then check subdir.
- `data/*.xlsx` ships via `[tool.setuptools.package-data]`.

## Deploy workflow (changing shared)
1. Commit + push shared. 2. Repin each dependent's `requirements.txt` to the new
commit. 3. Commit + push each dependent (Streamlit Cloud re-clones HEAD of the
pinned URL). Current pins are listed at the top of this file. Rewrite each pin
line wholesale (never `sed` the old sha) and run the dependent's self-check
against the installed pin before pushing.

## Modules with root-level .py (packaging note)
New single-file modules (e.g. `acoustics.py`, `windpro_park.py`) at the repo
root are auto-included in the `shared` package via `package-dir shared="."` — no
`packages` edit needed (that list is only for sub*packages* like `fulcrum`).
Adding acoustics pulled `scipy`+`matplotlib` into shared's install deps.
