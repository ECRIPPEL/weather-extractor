"""Daily ARC2 and RFE2 rainfall from NOAA CPC's public binary archives."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import gzip
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import numpy as np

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
from .chirps_processing import daily_stamps
from .downloads import fetch
from .era5_processing import station_means


ROOT_URL = "https://ftp.cpc.ncep.noaa.gov/fews/fewsdata/africa"
GRID_STEP = 0.1
GRID_WIDTH = 751
GRID_HEIGHT = 801
GRID_SHAPE = (GRID_HEIGHT, GRID_WIDTH)
GRID_SIZE = GRID_HEIGHT * GRID_WIDTH
MISSING_VALUE = -999.0
MAX_DOWNLOAD_WORKERS = 4
GRID = SimpleNamespace(
    latitude=SimpleNamespace(values=np.linspace(-40.0, 40.0, GRID_HEIGHT)),
    longitude=SimpleNamespace(values=np.linspace(-20.0, 55.0, GRID_WIDTH)),
)
PRODUCTS = {
    "arc2": {
        "name": "ARC2",
        "first_year": 1983,
        "file_prefix": "daily_clim.bin",
        "source": "NOAA CPC Africa Rainfall Climatology version 2 (ARC2)",
    },
    "rfe2": {
        "name": "RFE2",
        "first_year": 2001,
        "file_prefix": "all_products.bin",
        "source": "NOAA CPC Rainfall Estimator version 2 (RFE2)",
    },
}
GRID_DESCRIPTIONS = {
    "original": "original {name} grid, one station per 0.1 degree (~11 km) cell",
    "single": "centroid of the area of interest, the {name} cell nearest to it",
}


def raster_url(dataset, day):
    """Public NOAA CPC gzip-binary URL for a dataset day."""
    product = PRODUCTS.get(dataset)
    if product is None:
        raise ValueError(f"Unknown African rainfall dataset: {dataset}")
    return f"{ROOT_URL}/{dataset}/bin/{product['file_prefix']}.{day:%Y%m%d}.gz"


def open_daily_grid(dataset, day):
    """Download and decode one full-domain, big-endian precipitation grid."""
    compressed = fetch(raster_url(dataset, day), urlopen)
    if compressed is None:
        return None
    raw = gzip.decompress(compressed)
    values = np.frombuffer(raw, dtype=">f4")
    if values.size != GRID_SIZE:
        raise ValueError(
            f"{dataset.upper()} {day:%Y-%m-%d} has {values.size:,} cells; "
            f"expected {GRID_SIZE:,}."
        )
    # Binary rows run south-to-north, as GRID.latitude (the GeoTIFF files are north-up).
    values = values.reshape(GRID_SHAPE).astype(np.float32)
    valid = np.isfinite(values) & (values != MISSING_VALUE)
    values[~valid] = np.nan
    return values


def _read_cells(values, window):
    if values is None:
        return np.full(len(window.lon_indices), np.nan, dtype=np.float64)
    rows = np.asarray(window.lat_indices, dtype=int)
    columns = np.asarray(window.lon_indices, dtype=int)
    return np.asarray(values[rows, columns], dtype=np.float64)


def _grid_layout(geometry, settings, dataset):
    window, stations, labels = build_layout(
        GRID,
        geometry,
        settings["grid_mode"],
        settings.get("block_km"),
        settings.get("points") or [],
        step=GRID_STEP,
        prefix=dataset,
    )
    return window, stations, np.asarray(labels, dtype=int)


def _prepare(settings, geometry, dataset_opener, is_canceled, apply_station_selection):
    dataset = settings.get("dataset")
    product = PRODUCTS.get(dataset)
    if product is None:
        raise ValueError(f"Unknown African rainfall dataset: {dataset}")
    if is_canceled():
        raise InterruptedError(f"{product['name']} extraction was canceled.")

    window, stations, labels = _grid_layout(geometry, settings, dataset)
    on_grid = len(stations)
    first_date = date(int(settings["start_year"]), 1, 1)
    missing_files = []
    sample_day = None
    sample_values = None
    for offset in range((date(first_date.year + 1, 1, 1) - first_date).days):
        day = first_date + timedelta(days=offset)
        if is_canceled():
            raise InterruptedError(f"{product['name']} extraction was canceled.")
        try:
            values = dataset_opener(day)
        except Exception as exc:
            raise RuntimeError(
                f"Could not read {product['name']} precipitation for {day:%Y-%m-%d}: {exc}"
            ) from exc
        if values is None:
            missing_files.append(day)
            continue
        values = np.asarray(values)
        if values.shape != GRID_SHAPE:
            raise ValueError(
                f"{product['name']} {day:%Y-%m-%d} has grid shape {values.shape}; "
                f"expected {GRID_SHAPE}."
            )
        if not np.isfinite(values).any():
            continue
        sample_day = day
        sample_values = _read_cells(values, window)
        break

    if sample_day is None:
        raise ValueError(
            f"No valid {product['name']} rainfall grid was found in {first_date.year}."
        )
    has_data = np.isfinite(sample_values)
    window, stations, labels, left_out = keep_cells_with_data(
        window, stations, labels, has_data, product["name"]
    )
    sample_values = sample_values[has_data]
    if apply_station_selection and settings.get("station_ids") is not None:
        wanted = set(settings["station_ids"])
        keep_station = np.asarray([station["station"] in wanted for station in stations])
        sample_values = sample_values[keep_station[labels]]
        window, stations, labels = select_stations(
            window, stations, labels, settings["station_ids"]
        )
    return (
        window,
        stations,
        labels,
        left_out,
        on_grid,
        sample_day,
        sample_values,
        missing_files,
    )


def build_preview(settings, geometry, dataset_opener=None, is_canceled=None):
    """Use one valid daily grid to preview the extraction layout."""
    dataset = settings.get("dataset")
    product = PRODUCTS.get(dataset)
    if product is None:
        raise ValueError(f"Unknown African rainfall dataset: {dataset}")
    if "pcp" not in settings["variables"]:
        raise ValueError(f"{product['name']} provides precipitation only: select Precipitation.")
    opener = dataset_opener or (lambda day: open_daily_grid(dataset, day))
    _, stations, _, _, _, _, _, _ = _prepare(
        settings, geometry, opener, is_canceled or (lambda: False), False
    )
    return stations


def describe_grid(settings):
    dataset = settings["dataset"]
    name = PRODUCTS[dataset]["name"]
    mode = settings["grid_mode"]
    if mode in POINT_MODES:
        text = describe_points(settings, name)
    elif mode == "block":
        text = (
            f"{float(settings['block_km']):g} km custom grid, each station is the mean "
            f"of the {name} cells inside its block"
        )
    else:
        text = GRID_DESCRIPTIONS[mode].format(name=name)
    if settings.get("station_ids") is not None:
        text += f"; only the {len(settings['station_ids'])} station(s) selected on the map"
    return text


def extract_africa_precipitation(
    settings, aoi_geometry, progress=None, is_canceled=None, dataset_opener=None
):
    """Write daily ARC2 or RFE2 precipitation using the existing grid layouts and outputs."""
    dataset = settings.get("dataset")
    product = PRODUCTS.get(dataset)
    if product is None:
        raise ValueError(f"Unknown African rainfall dataset: {dataset}")
    start_year, end_year = int(settings["start_year"]), int(settings["end_year"])
    if start_year < product["first_year"]:
        raise ValueError(f"{product['name']} data start in {product['first_year']}.")
    if start_year > end_year:
        raise ValueError("The first year must be less than or equal to the last year.")
    if "pcp" not in settings["variables"]:
        raise ValueError(f"{product['name']} provides precipitation only: select Precipitation.")
    settings = dict(settings, variables=["pcp"], timesteps=["daily"], swat_pcp_step="daily")
    is_canceled = is_canceled or (lambda: False)
    dataset_opener = dataset_opener or (lambda day: open_daily_grid(dataset, day))

    def report(percentage, message):
        if progress:
            progress(percentage, message)

    report(1.0, f"Opening {product['name']} daily rainfall and building native-grid stations...")
    (
        window,
        stations,
        labels,
        left_out,
        on_grid,
        sample_day,
        sample_values,
        missing_files,
    ) = _prepare(settings, aoi_geometry, dataset_opener, is_canceled, True)
    station_count = len(stations)
    points = settings.get("points") or []
    elevations, uncovered = sample_elevations(stations, settings.get("dem_path", ""))
    for station, elevation in zip(stations, elevations):
        station["elev_m"] = elevation

    warnings = []
    skipped = len(points) - on_grid
    if settings["grid_mode"] in POINT_MODES and skipped:
        warnings.append(f"{skipped} point(s) lie outside the {product['name']} grid and were left out.")
    if left_out:
        warnings.append(f"{len(left_out)} station(s) have no {product['name']} data and were left out.")
    if uncovered:
        warnings.append(
            f"The elevation raster has no value at {len(uncovered)} station(s); "
            "their elevation was written as -99."
        )

    output_dir = Path(settings["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    locations_path, gpkg_path = write_station_locations(
        stations, output_dir, settings.get("target_crs"), prefix=dataset, step=GRID_STEP
    )
    writer = OutputWriter(
        stations,
        output_dir,
        settings,
        ["pcp"],
        settings.get("timezone", "Etc/GMT+6"),
        source=product["source"],
    )
    writer.start()

    years = list(range(start_year, end_year + 1))
    days_by_year = {
        year: (date(year + 1, 1, 1) - date(year, 1, 1)).days for year in years
    }
    dates_total = sum(days_by_year.values())
    dates_done = 0
    missing_station_days = 0
    missing_day_set = set(missing_files)
    cell_index = np.arange(len(window.lon_indices))

    def mean_cells(values):
        if values is None:
            return np.full(station_count, np.nan, dtype=np.float64)
        cells = (
            np.asarray(values, dtype=np.float64)
            if np.ndim(values) == 1
            else _read_cells(values, window)
        )
        return station_means(
            cells.reshape(1, -1), cell_index, labels, station_count
        )[0]

    def read_day(day):
        if is_canceled():
            raise InterruptedError(f"{product['name']} extraction was canceled.")
        try:
            values = dataset_opener(day)
        except Exception as exc:
            raise RuntimeError(
                f"Could not read {product['name']} precipitation for {day:%Y-%m-%d}: {exc}"
            ) from exc
        if values is not None:
            values = np.asarray(values)
            if values.shape != GRID_SHAPE:
                raise ValueError(
                    f"{product['name']} {day:%Y-%m-%d} has grid shape {values.shape}; "
                    f"expected {GRID_SHAPE}."
                )
        return values

    workers = max(1, min(int(settings.get("parallel_workers", 1)), MAX_DOWNLOAD_WORKERS))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for year in years:
            if is_canceled():
                raise InterruptedError(f"{product['name']} extraction was canceled.")
            day_count = days_by_year[year]
            fields = {"pcp_mm": np.full((day_count, station_count), np.nan, dtype=np.float32)}
            report(
                5.0 + 90.0 * dates_done / dates_total,
                f"Reading {product['name']} daily rainfall: {dates_done:,} of {dates_total:,} days",
            )
            for batch_start in range(0, day_count, workers):
                if is_canceled():
                    raise InterruptedError(f"{product['name']} extraction was canceled.")
                batch = [
                    date(year, 1, 1) + timedelta(days=index)
                    for index in range(batch_start, min(batch_start + workers, day_count))
                ]
                futures = {
                    index: pool.submit(read_day, day)
                    for index, day in zip(
                        range(batch_start, batch_start + len(batch)), batch
                    )
                    if day != sample_day
                }
                for index, day in zip(
                    range(batch_start, batch_start + len(batch)), batch
                ):
                    values = sample_values if day == sample_day else futures[index].result()
                    if values is None:
                        missing_day_set.add(day)
                    fields["pcp_mm"][index] = mean_cells(values)
                    dates_done += 1
                    report(
                        5.0 + 90.0 * dates_done / dates_total,
                        f"Reading {product['name']} daily rainfall: {dates_done:,} of {dates_total:,} days",
                    )
            writer.write_year(
                daily_stamps(year, settings.get("timezone", "Etc/GMT+6")),
                {},
                daily_series=fields,
            )
            missing_station_days += int(np.isnan(fields["pcp_mm"]).sum())

    removed = writer.drop_stations_without_data()
    if removed:
        stations = writer.stations
        locations_path, gpkg_path = write_station_locations(
            stations, output_dir, settings.get("target_crs"), prefix=dataset, step=GRID_STEP
        )
    if missing_station_days:
        warnings.append(
            f"{missing_station_days:,} station-day(s) have no {product['name']} precipitation value."
        )
    if missing_day_set:
        dates = sorted(day.strftime("%Y-%m-%d") for day in missing_day_set)
        shown = ", ".join(dates[:20])
        if len(dates) > 20:
            shown += f", and {len(dates) - 20:,} more"
        warnings.append(
            f"{len(dates):,} daily {product['name']} file(s) were unavailable (HTTP 404) "
            f"and were written as missing: {shown}."
        )

    report(97.0, "Writing statistics and README...")
    summary_path = writer.finish()
    manifest = output_dir / "README.txt"
    _write_readme(manifest, settings, stations, warnings, dataset)
    warnings_file = write_warnings(output_dir, warnings)
    report(100.0, "Extraction complete")
    return {
        "dataset": dataset,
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


def _write_readme(path, settings, stations, warnings, dataset):
    product = PRODUCTS[dataset]
    day_boundary = (
        "ARC2 file dates represent 24-hour accumulations from 06Z on that date through 06Z the next day."
        if dataset == "arc2"
        else "The RFE2 README defines daily files but does not specify their UTC accumulation boundary."
    )
    lines = [
        f"{product['source']} daily precipitation, {retrieved_with()}",
        f"Source archive: {ROOT_URL}/{dataset}/",
        f"Daily files: {ROOT_URL}/{dataset}/bin/{product['file_prefix']}.{{YYYYMMDD}}.gz",
        f"Data accessed: {date.today().isoformat()}",
        f"Requested dates: {settings['start_year']}-01-01 through {settings['end_year']}-12-31",
        "CSV time step: daily",
        f"Grid: {describe_grid(settings)} (native cell spacing {GRID_STEP:g} degree)",
        f"Stations: {len(stations)}",
        "Variable: daily precipitation (mm per published accumulation interval)",
        "",
        "Conventions:",
        "- Values are decoded from the public gzip-compressed, big-endian float32 binary grids; "
        "the source -999.0 sentinel is treated as missing.",
        "- The source grid contains 751 by 801 cell centers, from 20 W to 55 E and 40 S to 40 N. "
        "The binary rows are stored south-to-north.",
        f"- {day_boundary}",
        "- The published file date is retained in the daily output; the timezone setting does not shift it.",
        "- Coordinate-of-interest and polygon-centroid stations use the nearest native cell. Custom-grid "
        "stations are the mean of valid native cells inside each block; no raster resampling is applied.",
        "- Direct access downloads one compressed full-domain file per day. A small area of interest "
        "does not reduce bytes transferred. No Earth Engine account, API key, or request quota is "
        "documented; sample files were about 0.2-0.5 MB each, and the plugin uses at most four "
        "concurrent downloads. Long periods can require substantial network transfer and processing.",
        "- RFE2 may contain values above 300 mm on some days in 2005, as noted in its official README; "
        "these values are retained without clipping.",
        "- Missing SWAT+ precipitation values and elevations use -99.",
    ]
    if warnings:
        lines += ["", f"Warnings: {len(warnings)}, listed in warnings.txt."]
    lines += [
        "",
        "Data documentation and references:",
        "- NOAA CPC ARC2 README: "
        "https://ftp.cpc.ncep.noaa.gov/fews/fewsdata/africa/arc2/ARC2_readme.txt",
        "- NOAA CPC RFE2 README: "
        "https://ftp.cpc.ncep.noaa.gov/fews/fewsdata/africa/rfe2/RFE_readme.txt",
        "- Novella, N. S., & Thiaw, W. M. (2013). African Rainfall Climatology Version 2 for "
        "Famine Early Warning Systems. Journal of Applied Meteorology and Climatology, 52(3), "
        "588-606. https://doi.org/10.1175/JAMC-D-11-0238.1",
        citation_line(),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
