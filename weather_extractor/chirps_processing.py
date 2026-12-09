"""CHIRPS 3.0 daily precipitation (UCSB Climate Hazards Center) at stations, through Google Earth Engine.

CHIRPS 3.0 is computed as 5-day (pentad) totals over land between 60 S and 60 N; the daily
products split each total among its days with the daily rain of ERA5 (RNL) or of the IMERG
satellite product (SAT). Earth Engine samples the cells of the stations day by day, on the same
station layouts as AORC and ERA5-Land, and the values are written as daily CSV tables and SWAT+
precipitation files.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import threading

import numpy as np
import pandas as pd

from .about import citation_line, retrieved_with
from .aorc_processing import (
    OutputWriter,
    POINT_MODES,
    build_layout,
    describe_points,
    keep_cells_with_data,
    run_label,
    sample_elevations,
    select_stations,
    write_station_locations,
    write_warnings,
)
from .era5_processing import (
    HEADER_COLUMNS,
    MAX_VALUES,
    Grid,
    _ms,
    grid_bounds,
    grid_projection,
    region_table,
    sample_cells,
    station_means,
)
from .et_processing import _with_retries, connect


# Dataset key of tab 2: Earth Engine collection, name, and the product that splits the totals.
PRODUCTS = {
    "chirps_rnl": {
        "collection": "UCSB-CHC/CHIRPS/V3/DAILY_RNL",
        "name": "CHIRPS 3.0 RNL",
        "split": "the daily precipitation of the ECMWF ERA5 reanalysis",
    },
    "chirps_sat": {
        "collection": "UCSB-CHC/CHIRPS/V3/DAILY_SAT",
        "name": "CHIRPS 3.0 SAT",
        "split": "the daily precipitation of NASA IMERG Late V07 (satellite)",
    },
}
BAND = "precipitation"
FIRST_YEAR = 1981
PREFIX = "chirps"
SOURCE = "UCSB-CHC CHIRPS 3.0"
DAY = pd.Timedelta(days=1)
DAY_MS = 86_400_000
# Land and sea cells: CHIRPS has values over land only; one day tells them apart.
LAND_MASK_DAY = pd.Timestamp("2020-01-01", tz="UTC")
YEAR_WORKERS = 4
GRID_DESCRIPTIONS = {
    "original": "original CHIRPS grid, one station per 0.05 degree (~5.5 km) cell",
    "single": "centroid of the area of interest, the CHIRPS cell nearest to it",
}


def product(settings):
    return PRODUCTS[settings.get("dataset", "chirps_rnl")]


def earth_engine_access(ee, dataset, is_canceled=None):
    """(projection, fetcher) of a CHIRPS product: the grid of its images and a getRegion reader."""
    collection = PRODUCTS[dataset]["collection"]
    crs, transform = _with_retries(lambda: grid_projection(ee, collection, BAND), is_canceled or (lambda: False))

    def fetcher(points, start, end, bands):
        return region_table(ee, crs, transform, points, start, end, bands, collection)

    return (crs, transform), fetcher


def request_plan(cell_count, start, end):
    """(first cell, last cell, start, end) requests of whole periods that stay under MAX_VALUES."""
    days = max(1, int((end - start) / DAY))
    group = max(1, min(cell_count, MAX_VALUES // (HEADER_COLUMNS + 1) // days))
    return [(first, min(first + group, cell_count), start, end) for first in range(0, cell_count, group)]


def place(table, grid, cell_index, first_day, days):
    """Precipitation array (days, cells) from a getRegion table; each image is one day."""
    header, rows = table[0], table[1:]
    values = np.full((days, len(cell_index)), np.nan)
    if not rows:
        return values
    frame = pd.DataFrame(rows, columns=header)
    grid_rows, grid_cols = grid.cells(frame["longitude"], frame["latitude"])
    cells = np.array([cell_index.get(key, -1) for key in zip(grid_rows, grid_cols)])
    day = ((pd.to_numeric(frame["time"]).to_numpy(dtype="int64") - _ms(first_day)) // DAY_MS).astype(int)
    data = pd.to_numeric(frame[BAND], errors="coerce").to_numpy(dtype=float)
    keep = (cells >= 0) & (day >= 0) & (day < days) & np.isfinite(data)
    values[day[keep], cells[keep]] = np.clip(data[keep], 0.0, None)
    return values


def data_cells(fetcher, grid, cell_index, points, is_canceled=None):
    """Cells of ``points`` with CHIRPS data (land between 60 S and 60 N): one day of one date."""
    is_canceled = is_canceled or (lambda: False)
    found = np.zeros(len(points), dtype=bool)
    end = LAND_MASK_DAY + DAY
    for first, last, start, stop in request_plan(len(points), LAND_MASK_DAY, end):
        table = _with_retries(lambda: fetcher(points[first:last], start, stop, [BAND]), is_canceled)
        found |= np.isfinite(place(table, grid, cell_index, LAND_MASK_DAY, 1)[0])
    return found


def days_in(year):
    return 366 if pd.Timestamp(year, 12, 31).dayofyear == 366 else 365


def daily_stamps(year, timezone):
    """One time per day of ``year`` (local noon, in UTC), so the writer keeps each CHIRPS day as
    one calendar day whatever the timezone."""
    days = pd.date_range(f"{year}-01-01 12:00", f"{year}-12-31 12:00", freq="D")
    return days.tz_localize(timezone).tz_convert("UTC")


def describe_grid(settings):
    mode = settings["grid_mode"]
    if mode in POINT_MODES:
        text = describe_points(settings, "CHIRPS")
    elif mode == "block":
        text = f"{float(settings['block_km']):g} km custom grid, each station is the mean of the CHIRPS cells inside its block"
    else:
        text = GRID_DESCRIPTIONS[mode]
    if settings.get("station_ids") is not None:
        text += f"; only the {len(settings['station_ids'])} station(s) selected on the map"
    return text


def extract_chirps(settings, aoi_geometry, progress=None, is_canceled=None, ee_module=None,
                   fetcher=None, projection=None):
    """Write CHIRPS 3.0 daily precipitation series. ``fetcher(points, start, end, bands)`` returns
    a getRegion table and ``projection`` is (crs, transform); both replace Earth Engine in tests."""
    start_year, end_year = int(settings["start_year"]), int(settings["end_year"])
    if start_year > end_year:
        raise ValueError("The start year must be less than or equal to the end year.")
    if "pcp" not in settings["variables"]:
        raise ValueError("CHIRPS has precipitation only: select Precipitation.")
    name = product(settings)["name"]
    # Daily precipitation only, whatever the boxes of the other datasets say.
    settings = dict(settings, variables=["pcp"], timesteps=["daily"], swat_pcp_step="daily")
    output_dir = Path(settings["output_dir"])
    is_canceled = is_canceled or (lambda: False)
    timezone = settings.get("timezone", "Etc/GMT+6")
    years = list(range(start_year, end_year + 1))

    def report(percentage, message):
        if progress:
            progress(percentage, message)

    if fetcher is None:
        ee = ee_module
        connect(ee, settings["project"], report)
        report(4.0, f"Reading the {name} grid from Earth Engine...")
        (crs, transform), fetcher = earth_engine_access(ee, settings["dataset"], is_canceled)
    else:
        crs, transform = projection

    stations_at = settings.get("points") or []
    grid = Grid(transform, grid_bounds(aoi_geometry, settings["grid_mode"], stations_at))
    window, stations, labels = build_layout(
        grid.axes(), aoi_geometry, settings["grid_mode"], settings.get("block_km"), stations_at,
        step=grid.step, prefix=PREFIX,
    )
    on_grid = len(stations)
    # As 'Check available data': cells without data (sea, beyond 60 degrees) are left out first.
    report(4.5, f"Finding the {name} cells over land...")
    _, cell_index, cell_of_window, points = sample_cells(grid, window)
    found = data_cells(fetcher, grid, cell_index, points, is_canceled)
    window, stations, labels, left_out = keep_cells_with_data(window, stations, labels, found[cell_of_window], name)
    if settings.get("station_ids") is not None:
        window, stations, labels = select_stations(window, stations, labels, settings["station_ids"])
    labels = np.asarray(labels)
    _, cell_index, cell_of_window, points = sample_cells(grid, window)

    elevations, uncovered = sample_elevations(stations, settings.get("dem_path", ""))
    for station, elevation in zip(stations, elevations):
        station["elev_m"] = elevation
    warnings = []
    skipped = len(stations_at) - on_grid
    if settings["grid_mode"] in POINT_MODES and skipped:
        warnings.append(f"{skipped} point(s) lie outside the CHIRPS grid and were left out.")
    if left_out:
        warnings.append(
            f"{len(left_out)} station(s) have no {name} data (over the sea or beyond 60 degrees of "
            "latitude) and were left out."
        )
    if uncovered:
        warnings.append(f"The elevation raster has no value at {len(uncovered)} station(s); their elevation was written as -99.")

    output_dir.mkdir(parents=True, exist_ok=True)
    locations_path, gpkg_path = write_station_locations(
        stations, output_dir, settings.get("target_crs"), prefix=PREFIX, step=grid.step
    )
    writer = OutputWriter(stations, output_dir, settings, ["pcp"], timezone, source=f"UCSB-CHC {name}")
    writer.start()

    # Each year is asked whole: its days, 00:00 UTC of 1 January to 00:00 UTC of the next.
    spans = {year: (pd.Timestamp(year, 1, 1, tz="UTC"), pd.Timestamp(year + 1, 1, 1, tz="UTC")) for year in years}
    jobs = [(year, first, last, start, end)
            for year in years
            for first, last, start, end in request_plan(len(points), *spans[year])]
    lock, done = threading.Lock(), [0]
    message = f"Reading {name} from Earth Engine: {{}} of {{}} requests"
    report(5.0, message.format(0, len(jobs)))

    def run(job):
        _, first, last, start, end = job
        table = _with_retries(lambda: fetcher(points[first:last], start, end, [BAND]), is_canceled)
        with lock:
            done[0] += 1
            count = done[0]
        report(5.0 + 90.0 * count / len(jobs), message.format(count, len(jobs)))
        return job, table

    missing_days = 0
    workers = max(1, int(settings.get("parallel_workers") or YEAR_WORKERS))
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        current, values = None, None
        for (year, *_), table in list(pool.map(run, jobs)) + [((None,) * 5, None)]:
            if year != current and current is not None:
                missing_days += _write_year(writer, current, values, cell_of_window, labels, len(stations), timezone)
            if year is None:
                break
            if year != current:
                current = year
                values = np.full((days_in(year), len(points)), np.nan)
            placed = place(table, grid, cell_index, spans[year][0], values.shape[0])
            filled = np.isfinite(placed)
            values[filled] = placed[filled]
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    # Safety net: stations that got no value at all leave every output.
    removed = writer.drop_stations_without_data()
    if removed:
        stations = writer.stations
        total_days = sum(days_in(year) for year in years)
        missing_days -= len(removed) * total_days
        locations_path, gpkg_path = write_station_locations(
            stations, output_dir, settings.get("target_crs"), prefix=PREFIX, step=grid.step
        )
        warnings.append(
            f"{len(removed)} station(s) had no {name} values and were removed from the files and the station layers."
        )
    if missing_days:
        warnings.append(
            f"{missing_days} station-day(s) have no {name} value (days not published yet); they are "
            "blank in the CSV files and -99 in the SWAT+ files."
        )

    report(97.0, "Writing statistics and README...")
    summary_path = writer.finish()
    manifest = output_dir / "README.txt"
    _write_readme(manifest, settings, stations, warnings, grid)
    warnings_file = write_warnings(output_dir, warnings)
    report(100.0, "Extraction complete")
    return {
        "dataset": settings["dataset"],
        "station_count": len(stations),
        "removed": removed,
        "summary": summary_path,
        "locations": locations_path,
        "gpkg": gpkg_path,
        "label": run_label(output_dir),
        "manifest": manifest,
        "output_dir": output_dir,
        "warnings": warnings,
        "warnings_file": warnings_file,
    }


def _write_year(writer, year, values, cell_of_window, labels, station_count, timezone):
    """Append one year of daily station values; returns the number of station-days without a value."""
    series = {"pcp_mm": station_means(values, cell_of_window, labels, station_count)}
    writer.write_year(daily_stamps(year, timezone), series)
    return int(np.isnan(series["pcp_mm"]).sum())


def _write_readme(path, settings, stations, warnings, grid):
    chosen = product(settings)
    lines = [
        f"{chosen['name']} daily precipitation (UCSB Climate Hazards Center), {retrieved_with()}",
        f"Source: Google Earth Engine collection {chosen['collection']}",
        f"Data accessed: {date.today().isoformat()}",
        f"Requested dates: {settings['start_year']}-01-01 through {settings['end_year']}-12-31",
        f"CSV time steps: {'daily' if settings['write_csv'] else 'none (no CSV files)'}",
        f"Grid: {describe_grid(settings)} (cell size {grid.step:g} degree)",
        f"Stations: {len(stations)}",
        "Variables: precipitation",
        "",
        "Conventions:",
        "- CHIRPS 3.0 is computed as 5-day (pentad) totals; the daily values split each total among "
        f"its days with {chosen['split']}. Daily extremes should be used with caution; 5-day and "
        "monthly totals are the most reliable.",
        "- Each value is the total of a calendar day as published (mm/day); the timezone setting does "
        "not shift CHIRPS days.",
        "- CHIRPS covers land between 60 S and 60 N: cells over the sea have no values.",
        "- Block and single stations use the mean of the values of their cells.",
        "- Missing SWAT+ values and elevations use -99. SWAT+ files hold precipitation only (.pcp).",
    ]
    if warnings:
        lines += ["", f"Warnings: {len(warnings)}, listed in warnings.txt."]
    lines += [
        "",
        "Cite as: Climate Hazards Center Infrared Precipitation with Stations version 3. CHIRPS3 Data "
        "Repository (2025). https://doi.org/10.15780/G2JQ0P",
        "CHIRPS is in the public domain. These are derived values, not original CHIRPS data.",
        citation_line(),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
