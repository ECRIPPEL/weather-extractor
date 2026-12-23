"""Daily gridMET fields at stations, sampled from Google Earth Engine."""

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


COLLECTION = "IDAHO_EPSCOR/GRIDMET"
FIRST_YEAR = 1979
PREFIX = "gridmet"
SOURCE = "University of California Merced gridMET"
DAY = pd.Timedelta(days=1)
DAY_MS = 86_400_000
LAND_MASK_DAY = pd.Timestamp("2020-01-01", tz="UTC")
YEAR_WORKERS = 4

# These are the eight primary daily weather variables; wind direction is an additional band.
BANDS = {
    "pcp": ("pr",),
    "tmp": ("tmmn", "tmmx"),
    "slr": ("srad",),
    "wnd": ("vs",),
    "rmin": ("rmin",),
    "rmax": ("rmax",),
    "sph": ("sph",),
    "th": ("th",),
}
BAND_COLUMNS = {
    "pr": "pcp_mm",
    "tmmn": "tmin_c",
    "tmmx": "tmax_c",
    "srad": "slr_mj_m2_day",
    "vs": "wind_ms",
    "rmin": "rhmin_pct",
    "rmax": "rhmax_pct",
    "sph": "specific_humidity_kg_kg",
    "th": "wind_direction_deg",
}
VARIABLE_COLUMNS = {
    "pcp": ("pcp_mm",),
    "tmp": ("tmax_c", "tmin_c"),
    "slr": ("slr_mj_m2_day",),
    "wnd": ("wind_ms",),
    "rmin": ("rhmin_pct",),
    "rmax": ("rhmax_pct",),
    "sph": ("specific_humidity_kg_kg",),
    "th": ("wind_direction_deg",),
}
SWAT_VARIABLES = {"pcp": "pcp", "tmp": "tmp", "slr": "slr", "wnd": "wnd"}
GRID_DESCRIPTIONS = {
    "original": "original gridMET grid, one station per ~4.6 km cell",
    "single": "centroid of the area of interest, the gridMET cell nearest to it",
}


def earth_engine_access(ee, is_canceled=None):
    """Return grid projection and a getRegion reader for the public gridMET collection."""
    is_canceled = is_canceled or (lambda: False)
    projection = _with_retries(
        lambda: grid_projection(ee, COLLECTION, "pr"),
        is_canceled,
    )
    crs, transform = projection

    def fetcher(points, start, end, bands):
        return region_table(ee, crs, transform, points, start, end, bands, COLLECTION)

    return projection, fetcher


def bands_for(variables):
    return list(dict.fromkeys(band for key in BANDS for band in BANDS[key] if key in variables))


def request_plan(cell_count, band_count, start, end):
    """Cell batches with fewer than Earth Engine's getRegion response-value limit."""
    days = max(1, int((end - start) / DAY))
    values_per_cell = days * (HEADER_COLUMNS + band_count)
    group = max(1, min(cell_count, MAX_VALUES // values_per_cell))
    return [(first, min(first + group, cell_count), start, end)
            for first in range(0, cell_count, group)]


def place(table, grid, cell_index, first_day, days, bands, first_cell, last_cell):
    """Return one daily array per band for the requested contiguous grid-cell batch."""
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


def data_cells(fetcher, grid, cell_index, points, is_canceled=None):
    """Use one gridMET day to identify cells with data for the map preview."""
    is_canceled = is_canceled or (lambda: False)
    found = np.zeros(len(points), dtype=bool)
    end = LAND_MASK_DAY + DAY
    for first, last, start, stop in request_plan(len(points), 1, LAND_MASK_DAY, end):
        if is_canceled():
            raise InterruptedError("The gridMET availability check was canceled.")
        table = _with_retries(
            lambda: fetcher(points[first:last], start, stop, ["pr"]),
            is_canceled,
        )
        sampled = place(table, grid, cell_index, LAND_MASK_DAY, 1, ["pr"], first, last)
        found[first:last] = np.isfinite(sampled["pr"][0])
    return found


def _convert_band(band, values):
    if band in {"tmmn", "tmmx"}:
        return values - 273.15
    if band == "srad":
        return values * 0.0864
    if band == "th":
        return np.deg2rad(values)
    return values


def _aggregate_chunk(values, first_cell, last_cell, cell_of_window, labels, circular):
    """Aggregate a cell batch by only the output stations present in that batch."""
    selected = (cell_of_window >= first_cell) & (cell_of_window < last_cell)
    local_cells = cell_of_window[selected] - first_cell
    station_labels = np.asarray(labels)[selected]
    station_ids = np.unique(station_labels)
    local_labels = np.searchsorted(station_ids, station_labels)
    data = values[:, local_cells]
    sums = np.zeros((values.shape[0], len(station_ids)), dtype=np.float64)
    counts = np.zeros((values.shape[0], len(station_ids)), dtype=np.int32)
    second_sums = np.zeros_like(sums) if circular else None
    for day_index in range(values.shape[0]):
        valid = np.isfinite(data[day_index])
        counts[day_index] = np.bincount(
            local_labels,
            weights=valid.astype(np.int32),
            minlength=len(station_ids),
        ).astype(np.int32)
        if circular:
            sums[day_index] = np.bincount(
                local_labels,
                weights=np.where(valid, np.sin(data[day_index]), 0.0),
                minlength=len(station_ids),
            )
            second_sums[day_index] = np.bincount(
                local_labels,
                weights=np.where(valid, np.cos(data[day_index]), 0.0),
                minlength=len(station_ids),
            )
        else:
            sums[day_index] = np.bincount(
                local_labels,
                weights=np.where(valid, data[day_index], 0.0),
                minlength=len(station_ids),
            )
    return station_ids, sums, second_sums, counts


def _year_fields(year, fetcher, grid, cell_index, points, cell_of_window, labels,
                 station_count, bands, request_jobs, worker_count, is_canceled, progress):
    days = days_in(year)
    first_day = pd.Timestamp(year=year, month=1, day=1, tz="UTC")
    sums = {band: np.zeros((days, station_count), dtype=np.float64) for band in bands}
    counts = {band: np.zeros((days, station_count), dtype=np.int32) for band in bands}
    cos_sums = {"th": np.zeros((days, station_count), dtype=np.float64)} if "th" in bands else {}

    def aggregate(job, table):
        first, last, _, _ = job
        sampled = place(table, grid, cell_index, first_day, days, bands, first, last)
        for band in bands:
            values = _convert_band(band, sampled[band])
            circular = band == "th"
            station_ids, band_sums, band_cos_sums, band_counts = _aggregate_chunk(
                values, first, last, cell_of_window, labels, circular
            )
            sums[band][:, station_ids] += band_sums
            counts[band][:, station_ids] += band_counts
            if circular:
                cos_sums[band][:, station_ids] += band_cos_sums

    completed = 0
    workers = max(1, int(worker_count))
    jobs = request_jobs
    pending = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        iterator = iter(jobs)
        for job in iterator:
            if is_canceled():
                raise InterruptedError("gridMET extraction was canceled.")
            first, last, start, stop = job
            future = pool.submit(
                lambda first=first, last=last, start=start, stop=stop: _with_retries(
                    lambda: fetcher(points[first:last], start, stop, bands),
                    is_canceled,
                )
            )
            pending[future] = job
            if len(pending) >= workers * 2:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for completed_future in done:
                    aggregate(pending.pop(completed_future), completed_future.result())
                    completed += 1
                    progress(completed)
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for completed_future in done:
                aggregate(pending.pop(completed_future), completed_future.result())
                completed += 1
                progress(completed)

    fields = {}
    for band in bands:
        column = BAND_COLUMNS[band]
        if band == "th":
            magnitude = np.hypot(sums[band], cos_sums[band])
            values = np.mod(np.rad2deg(np.arctan2(sums[band], cos_sums[band])), 360.0)
            values[np.isclose(values, 360.0, atol=1e-10)] = 0.0
            values[(counts[band] == 0) | (magnitude < 1e-12)] = np.nan
            fields[column] = values
        else:
            with np.errstate(divide="ignore", invalid="ignore"):
                values = sums[band] / counts[band]
            values[counts[band] == 0] = np.nan
            fields[column] = values
    return fields


def describe_grid(settings):
    mode = settings["grid_mode"]
    if mode in POINT_MODES:
        text = describe_points(settings, "gridMET")
    elif mode == "block":
        text = (
            f"{float(settings['block_km']):g} km custom grid, each station is the mean "
            "of the gridMET cells inside its block"
        )
    else:
        text = GRID_DESCRIPTIONS[mode]
    if settings.get("station_ids") is not None:
        text += f"; only the {len(settings['station_ids'])} station(s) selected on the map"
    return text


def extract_gridmet(settings, aoi_geometry, progress=None, is_canceled=None, ee_module=None,
                    fetcher=None, projection=None):
    """Write daily gridMET series; fetcher/projection permit offline processing tests."""
    start_year, end_year = int(settings["start_year"]), int(settings["end_year"])
    if start_year < FIRST_YEAR:
        raise ValueError("gridMET daily data start in 1979.")
    if start_year > end_year:
        raise ValueError("The start year must be less than or equal to the end year.")
    variables = [key for key in BANDS if key in settings["variables"]]
    if not variables:
        raise ValueError("Select at least one gridMET variable.")
    if settings["write_swat"] and not any(key in SWAT_VARIABLES for key in variables):
        raise ValueError("SWAT+ output needs precipitation, temperature, solar radiation, or wind speed.")
    if settings["write_csv"] and "daily" not in settings.get("timesteps", ["daily"]):
        raise ValueError("gridMET provides daily values only; select the daily time step.")
    is_canceled = is_canceled or (lambda: False)

    def report(percentage, message):
        if progress:
            progress(percentage, message)

    if fetcher is None:
        connect(ee_module, settings["project"], report)
        report(3.0, "Reading the gridMET grid from Earth Engine...")
        projection, fetcher = earth_engine_access(ee_module, is_canceled)
    _, transform = projection
    bands = bands_for(variables)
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
        raise InterruptedError("gridMET extraction was canceled.")
    found = data_cells(fetcher, grid, cell_index, points, is_canceled)
    window, stations, labels, outside = keep_cells_with_data(
        window, stations, labels, found[cell_of_window], "gridMET"
    )
    if settings.get("station_ids") is not None:
        window, stations, labels = select_stations(window, stations, labels, settings["station_ids"])
    labels = np.asarray(labels)
    _, cell_index, cell_of_window, points = sample_cells(grid, window)
    station_count = len(stations)

    elevations, uncovered = sample_elevations(stations, settings.get("dem_path", ""))
    for station, elevation in zip(stations, elevations):
        station["elev_m"] = elevation
    warnings = []
    skipped = len(points_at) - on_grid
    if settings["grid_mode"] in POINT_MODES and skipped:
        warnings.append(f"{skipped} point(s) lie outside the gridMET grid and were left out.")
    if outside:
        warnings.append(f"{len(outside)} station(s) without gridMET data were left out.")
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
    writer_variables = [SWAT_VARIABLES[key] for key in variables if key in SWAT_VARIABLES]
    daily_columns = [
        column
        for key in variables
        for column in VARIABLE_COLUMNS[key]
    ]
    output_settings = dict(settings, timesteps=["daily"], swat_pcp_step="daily")
    writer = OutputWriter(
        stations,
        output_dir,
        output_settings,
        writer_variables,
        settings.get("timezone", "Etc/GMT+6"),
        source=SOURCE,
        daily_columns=daily_columns,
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
    workers = max(1, int(settings.get("parallel_workers") or YEAR_WORKERS))
    for year in years:
        if is_canceled():
            raise InterruptedError("gridMET extraction was canceled.")

        def request_progress(completed):
            total_done = requests_done + completed
            report(
                5.0 + 90.0 * total_done / total_requests,
                f"Reading gridMET daily data: {total_done:,} of {total_requests:,} requests",
            )

        fields = _year_fields(
            year,
            fetcher,
            grid,
            cell_index,
            points,
            cell_of_window,
            labels,
            station_count,
            bands,
            jobs_by_year[year],
            workers,
            is_canceled,
            request_progress,
        )
        writer.write_year(
            daily_stamps(year, settings.get("timezone", "Etc/GMT+6")),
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
        warnings.append(f"{count:,} station-day(s) have no gridMET {column} value.")

    report(97.0, "Writing statistics and README...")
    summary_path = writer.finish()
    manifest = output_dir / "README.txt"
    _write_readme(manifest, settings, variables, bands, stations, warnings, grid)
    warnings_file = write_warnings(output_dir, warnings)
    report(100.0, "Extraction complete")
    return {
        "dataset": "gridmet",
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


def _write_readme(path, settings, variables, bands, stations, warnings, grid):
    labels = {
        "pcp": "precipitation (pr)",
        "tmp": "minimum and maximum temperature (tmmn, tmmx)",
        "slr": "downward shortwave radiation (srad)",
        "wnd": "wind speed (vs)",
        "rmin": "minimum relative humidity (rmin)",
        "rmax": "maximum relative humidity (rmax)",
        "sph": "specific humidity (sph)",
        "th": "wind direction (th)",
    }
    lines = [
        f"Daily gridMET gridded meteorological data, {retrieved_with()}",
        f"Source: Earth Engine collection {COLLECTION}",
        f"Data accessed: {date.today().isoformat()}",
        f"Requested dates: {settings['start_year']}-01-01 through {settings['end_year']}-12-31",
        "CSV time steps: daily",
        f"Grid: {describe_grid(settings)} (cell size {grid.step:g} degree)",
        f"Stations: {len(stations)}",
        "Variables: " + ", ".join(labels[key] for key in variables),
        f"Earth Engine bands: {', '.join(bands)}",
        "",
        "Conventions:",
        "- gridMET daily dates are preserved; the timezone setting does not shift the source calendar date.",
        "- Units: precipitation mm/day; tmmn/tmmx Kelvin converted to degrees Celsius; srad W/m2 converted "
        "to MJ/m2/day; vs m/s; rmin/rmax percent; sph kg/kg; th degrees.",
        "- Custom-grid stations average the source cells in their block. Wind direction is averaged "
        "circularly, so directions around 0/360 degrees are handled correctly.",
        "- Wind-direction mean and standard deviation in weather_statistics.csv use circular statistics; "
        "minimum and maximum are the numeric degree values.",
        "- The daily gridMET product nominally uses midnight-to-midnight Mountain Standard Time.",
        "- Earth Engine returns only the selected cells, dates, and bands. Requests are divided to remain "
        "below its getRegion response-size limit; Google Earth Engine project quotas still apply.",
        "- Values within the last 60 days are preliminary and subject to change.",
        "- SWAT+ files are written for selected precipitation, temperature, solar radiation, and wind speed only.",
    ]
    if warnings:
        lines += ["", f"Warnings: {len(warnings)}, listed in warnings.txt."]
    lines += [
        "",
        "Abatzoglou, J. T. (2013). Development of gridded surface meteorological data for ecological "
        "applications and modelling. International Journal of Climatology, 33, 121–131. "
        "https://doi.org/10.1002/joc.3413",
        "gridMET, Climatology Lab, University of California Merced, https://www.climatologylab.org/gridmet.html",
        citation_line(),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
