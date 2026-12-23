"""PRISM daily precipitation and temperature sampled from Google Earth Engine."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date
from pathlib import Path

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
from .chirps_processing import daily_stamps, days_in
from .era5_processing import (
    HEADER_COLUMNS,
    MAX_VALUES,
    Grid,
    _ms,
    grid_bounds,
    grid_projection,
    region_table,
    sample_cells,
)
from .et_processing import _with_retries, connect


COLLECTION = "OREGONSTATE/PRISM/ANd"
FIRST_YEAR = 1981
PREFIX = "prism"
SOURCE = "PRISM Group, Oregon State University"
DAY = pd.Timedelta(days=1)
DAY_MS = 86_400_000
LAND_MASK_DAY = pd.Timestamp("2020-01-01", tz="UTC")
BANDS = {"pcp": ("ppt",), "tmp": ("tmin", "tmax")}
BAND_COLUMNS = {"ppt": "pcp_mm", "tmin": "tmin_c", "tmax": "tmax_c"}
GRID_DESCRIPTIONS = {
    "original": "original PRISM Earth Engine grid, one station per ~4.6 km cell",
    "single": "centroid of the area of interest, the PRISM cell nearest to it",
}


def earth_engine_access(ee, is_canceled=None):
    """Return the PRISM projection and a getRegion reader for its public collection."""
    is_canceled = is_canceled or (lambda: False)
    projection = _with_retries(
        lambda: grid_projection(ee, COLLECTION, "ppt"),
        is_canceled,
    )
    crs, transform = projection

    def fetcher(points, start, end, bands):
        return region_table(ee, crs, transform, points, start, end, bands, COLLECTION)

    return projection, fetcher


def bands_for(variables):
    return list(dict.fromkeys(band for key in BANDS for band in BANDS[key] if key in variables))


def request_plan(cell_count, band_count, start, end):
    """Cell batches that keep Earth Engine getRegion responses below its value limit."""
    days = max(1, int((end - start) / DAY))
    values_per_cell = days * (HEADER_COLUMNS + band_count)
    group = max(1, min(cell_count, MAX_VALUES // values_per_cell))
    return [
        (first, min(first + group, cell_count), start, end)
        for first in range(0, cell_count, group)
    ]


def place(table, grid, cell_index, first_day, days, bands, first_cell, last_cell):
    """Return one daily array per requested band for a contiguous cell batch."""
    values = {
        band: np.full((days, last_cell - first_cell), np.nan, dtype=np.float64)
        for band in bands
    }
    if not table or len(table) < 2:
        return values
    frame = pd.DataFrame(table[1:], columns=table[0])
    rows, columns = grid.cells(frame["longitude"], frame["latitude"])
    cells = np.asarray([cell_index.get(key, -1) for key in zip(rows, columns)], dtype=int)
    local_cells = cells - first_cell
    days_at = (
        (pd.to_numeric(frame["time"]).to_numpy(dtype="int64") - _ms(first_day)) // DAY_MS
    ).astype(int)
    keep = (
        (cells >= first_cell)
        & (cells < last_cell)
        & (days_at >= 0)
        & (days_at < days)
    )
    for band in bands:
        data = pd.to_numeric(frame[band], errors="coerce").to_numpy(dtype=float)
        valid = keep & np.isfinite(data)
        values[band][days_at[valid], local_cells[valid]] = data[valid]
    return values


def data_cells(fetcher, grid, cell_index, points, is_canceled=None, mask_band="ppt"):
    """Use one stable daily image to identify PRISM cells with data for a preview."""
    is_canceled = is_canceled or (lambda: False)
    found = np.zeros(len(points), dtype=bool)
    if not points:
        return found
    end = LAND_MASK_DAY + DAY
    for first, last, start, stop in request_plan(len(points), 1, LAND_MASK_DAY, end):
        if is_canceled():
            raise InterruptedError("The PRISM availability check was canceled.")
        table = _with_retries(
            lambda: fetcher(points[first:last], start, stop, [mask_band]),
            is_canceled,
        )
        sampled = place(table, grid, cell_index, LAND_MASK_DAY, 1, [mask_band], first, last)
        found[first:last] = np.isfinite(sampled[mask_band][0])
    return found


def describe_grid(settings):
    mode = settings["grid_mode"]
    if mode in POINT_MODES:
        text = describe_points(settings, "PRISM")
    elif mode == "block":
        text = (
            f"{float(settings['block_km']):g} km custom grid, each station is the mean "
            "of the PRISM cells inside its block"
        )
    else:
        text = GRID_DESCRIPTIONS[mode]
    if settings.get("station_ids") is not None:
        text += f"; only the {len(settings['station_ids'])} station(s) selected on the map"
    return text


def _aggregate_chunk(values, first_cell, last_cell, cell_of_window, labels, station_count):
    selected = (cell_of_window >= first_cell) & (cell_of_window < last_cell)
    local_cells = cell_of_window[selected] - first_cell
    station_labels = np.asarray(labels)[selected]
    data = values[:, local_cells]
    sums = np.zeros((values.shape[0], station_count), dtype=np.float64)
    counts = np.zeros((values.shape[0], station_count), dtype=np.int32)
    for day_index in range(values.shape[0]):
        valid = np.isfinite(data[day_index])
        counts[day_index] = np.bincount(
            station_labels,
            weights=valid.astype(np.int32),
            minlength=station_count,
        ).astype(np.int32)
        sums[day_index] = np.bincount(
            station_labels,
            weights=np.where(valid, data[day_index], 0.0),
            minlength=station_count,
        )
    return sums, counts


def _year_fields(year, fetcher, grid, cell_index, points, cell_of_window, labels,
                 station_count, bands, request_jobs, worker_count, is_canceled, progress):
    days = days_in(year)
    first_day = pd.Timestamp(year=year, month=1, day=1, tz="UTC")
    sums = {band: np.zeros((days, station_count), dtype=np.float64) for band in bands}
    counts = {band: np.zeros((days, station_count), dtype=np.int32) for band in bands}

    def aggregate(job, table):
        first, last, _, _ = job
        sampled = place(table, grid, cell_index, first_day, days, bands, first, last)
        for band in bands:
            band_sums, band_counts = _aggregate_chunk(
                sampled[band], first, last, cell_of_window, labels, station_count
            )
            sums[band] += band_sums
            counts[band] += band_counts

    def fetch(job):
        first, last, start, stop = job
        return _with_retries(
            lambda: fetcher(points[first:last], start, stop, bands),
            is_canceled,
        )

    completed = 0
    workers = max(1, int(worker_count))
    pending = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for job in request_jobs:
            if is_canceled():
                raise InterruptedError("PRISM extraction was canceled.")
            pending[pool.submit(fetch, job)] = job
            if len(pending) >= workers * 2:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    aggregate(pending.pop(future), future.result())
                    completed += 1
                    progress(completed)
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                aggregate(pending.pop(future), future.result())
                completed += 1
                progress(completed)

    fields = {}
    for band in bands:
        values = np.full((days, station_count), np.nan, dtype=np.float64)
        valid = counts[band] > 0
        values[valid] = sums[band][valid] / counts[band][valid]
        fields[BAND_COLUMNS[band]] = values
    return fields


def extract_prism(settings, aoi_geometry, progress=None, is_canceled=None, ee_module=None,
                  fetcher=None, projection=None):
    """Write daily PRISM precipitation and/or Tmin/Tmax from Earth Engine."""
    start_year, end_year = int(settings["start_year"]), int(settings["end_year"])
    if start_year < FIRST_YEAR:
        raise ValueError("PRISM daily data start in 1981.")
    if start_year > end_year:
        raise ValueError("The start year must be less than or equal to the end year.")
    variables = [variable for variable in ("pcp", "tmp") if variable in settings["variables"]]
    if not variables:
        raise ValueError("Select precipitation, temperature, or both for PRISM.")
    bands = bands_for(variables)
    is_canceled = is_canceled or (lambda: False)
    timezone = settings.get("timezone", "Etc/GMT+6")

    def report(percentage, message):
        if progress:
            progress(percentage, message)

    if fetcher is None:
        connect(ee_module, settings["project"], report)
        report(4.0, "Reading the PRISM grid from Earth Engine...")
        projection, fetcher = earth_engine_access(ee_module, is_canceled)
    if projection is None:
        raise ValueError("A PRISM Earth Engine projection is required.")

    _, transform = projection
    points_at = settings.get("points") or []
    grid = Grid(transform, grid_bounds(aoi_geometry, settings["grid_mode"], points_at))
    window, stations, labels = build_layout(
        grid.axes(),
        aoi_geometry,
        settings["grid_mode"],
        settings.get("block_km"),
        points_at,
        step=grid.step,
        prefix=PREFIX,
    )
    on_grid = len(stations)
    _, cell_index, cell_of_window, points = sample_cells(grid, window)
    if is_canceled():
        raise InterruptedError("PRISM extraction was canceled.")
    report(4.5, "Finding PRISM cells with data...")
    found = data_cells(fetcher, grid, cell_index, points, is_canceled, bands[0])
    window, stations, labels, outside = keep_cells_with_data(
        window, stations, labels, found[cell_of_window], "PRISM"
    )
    if settings.get("station_ids") is not None:
        window, stations, labels = select_stations(window, stations, labels, settings["station_ids"])
    if not stations:
        raise ValueError("No PRISM cells with data were found in the selected area.")
    labels = np.asarray(labels)
    _, cell_index, cell_of_window, points = sample_cells(grid, window)

    elevations, uncovered = sample_elevations(stations, settings.get("dem_path", ""))
    for station, elevation in zip(stations, elevations):
        station["elev_m"] = elevation
    warnings = []
    skipped = len(points_at) - on_grid
    if settings["grid_mode"] in POINT_MODES and skipped:
        warnings.append(f"{skipped} point(s) lie outside the PRISM grid and were left out.")
    if outside:
        warnings.append(f"{len(outside)} station(s) without PRISM data were left out.")
    if uncovered:
        warnings.append(
            f"The elevation raster has no value at {len(uncovered)} station(s); "
            "their elevation was written as -99."
        )

    output_dir = Path(settings["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    locations_path, gpkg_path = write_station_locations(
        stations, output_dir, settings.get("target_crs"), prefix=PREFIX, step=grid.step
    )
    output_settings = dict(settings, variables=variables, timesteps=["daily"], swat_pcp_step="daily")
    writer = OutputWriter(
        stations,
        output_dir,
        output_settings,
        variables,
        timezone,
        source=f"PRISM daily ({COLLECTION})",
    )
    writer.start()

    years = list(range(start_year, end_year + 1))
    jobs_by_year = {}
    for year in years:
        start = pd.Timestamp(year=year, month=1, day=1, tz="UTC")
        end = pd.Timestamp(year=year + 1, month=1, day=1, tz="UTC")
        jobs_by_year[year] = request_plan(len(points), len(bands), start, end)
    total_requests = sum(len(jobs) for jobs in jobs_by_year.values())
    requests_done = 0
    missing = {}
    workers = max(1, int(settings.get("parallel_workers") or 4))

    for year in years:
        if is_canceled():
            raise InterruptedError("PRISM extraction was canceled.")

        def request_progress(completed):
            total_done = requests_done + completed
            report(
                5.0 + 90.0 * total_done / total_requests,
                f"Reading PRISM from Earth Engine: {total_done:,} of {total_requests:,} requests",
            )

        fields = _year_fields(
            year,
            fetcher,
            grid,
            cell_index,
            points,
            cell_of_window,
            labels,
            len(stations),
            bands,
            jobs_by_year[year],
            workers,
            is_canceled,
            request_progress,
        )
        writer.write_year(
            daily_stamps(year, timezone),
            {},
            daily_series=fields,
        )
        for column, values in fields.items():
            if np.isnan(values).any():
                missing[column] = missing.get(column, 0) + int(np.isnan(values).sum())
        requests_done += len(jobs_by_year[year])

    removed = writer.drop_stations_without_data()
    if removed:
        stations = writer.stations
        locations_path, gpkg_path = write_station_locations(
            stations, output_dir, settings.get("target_crs"), prefix=PREFIX, step=grid.step
        )
    for column, count in missing.items():
        label = {
            "pcp_mm": "precipitation",
            "tmin_c": "minimum temperature",
            "tmax_c": "maximum temperature",
        }[column]
        warnings.append(f"{count:,} station-day(s) have no PRISM {label} value.")

    report(97.0, "Writing statistics and README...")
    summary_path = writer.finish()
    manifest = output_dir / "README.txt"
    _write_readme(manifest, settings, stations, warnings, grid)
    warnings_file = write_warnings(output_dir, warnings)
    report(100.0, "Extraction complete")
    return {
        "dataset": "prism",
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


def _write_readme(path, settings, stations, warnings, grid):
    variables = ", ".join(
        "precipitation" if key == "pcp" else "minimum and maximum temperature"
        for key in settings["variables"]
    )
    lines = [
        f"PRISM daily gridded climate data, {retrieved_with()}",
        f"Source: Earth Engine collection {COLLECTION}",
        f"Data accessed: {date.today().isoformat()}",
        f"Requested dates: {settings['start_year']}-01-01 through {settings['end_year']}-12-31",
        "CSV time steps: daily",
        f"Grid: {describe_grid(settings)} (cell spacing {grid.step:g} degree)",
        f"Stations: {len(stations)}",
        f"Variables: {variables}",
        "Earth Engine bands: " + ", ".join(bands_for(settings["variables"])),
        "",
        "Conventions:",
        "- PRISM precipitation is in millimeters; minimum and maximum temperatures are in degrees Celsius.",
        "- Earth Engine timestamps PRISM daily images at noon UTC; values are kept on their published calendar "
        "dates and are not shifted by the timezone setting.",
        "- Coordinate-of-interest and polygon-centroid stations use the nearest native PRISM cell.",
        "- Custom-grid stations are the mean of their native PRISM cells; no raster resampling is applied.",
        "- The Earth Engine collection has a nominal pixel size of 4,638.3 m. Requests return only the selected "
        "cells, dates, and bands; requests are divided to remain below the getRegion response-size limit. "
        "Earth Engine project quotas still apply.",
        "- PRISM data are remodeled during a rolling six-month window; recent values may be revised.",
        "- Missing SWAT+ values and elevations use -99. SWAT+ files contain precipitation and temperature only.",
    ]
    if warnings:
        lines += ["", f"Warnings: {len(warnings)}, listed in warnings.txt."]
    lines += [
        "",
        "PRISM Group, Oregon State University, https://prism.oregonstate.edu.",
        "Cite PRISM according to the PRISM Group guidance and the dataset citations.",
        citation_line(),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
