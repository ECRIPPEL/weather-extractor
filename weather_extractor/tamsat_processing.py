"""TAMSAT v3.1 daily rainfall from the public NetCDF archive."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, timedelta
import math
import os
from pathlib import Path
import tempfile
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


ROOT_URL = "https://gws-access.jasmin.ac.uk/public/tamsat/rfe/data/v3.1/daily"
FIRST_YEAR = 1983
GRID_STEP = 0.0375
MAX_DOWNLOAD_WORKERS = 4
PREFIX = "tamsat"
SOURCE = "TAMSAT Rainfall Estimates v3.1"
VARIABLE = "rfe"
GRID_DESCRIPTIONS = {
    "original": "original TAMSAT grid, one station per 0.0375 degree (~4 km) cell",
    "single": "centroid of the area of interest, the TAMSAT cell nearest to it",
}


class _TemporaryRaster:
    """GDAL NetCDF dataset whose downloaded source file is removed when closed."""

    def __init__(self, dataset, path):
        self._dataset = dataset
        self._path = Path(path)

    def __getattr__(self, name):
        return getattr(self._dataset, name)

    def Close(self):
        self.close()

    def close(self):
        dataset, self._dataset = self._dataset, None
        try:
            close = getattr(dataset, "Close", None) or getattr(dataset, "close", None)
            if close:
                close()
        finally:
            try:
                self._path.unlink()
            except FileNotFoundError:
                pass


class TamsatGrid:
    """Regular TAMSAT longitude/latitude grid and native pixel indices."""

    def __init__(self, dataset):
        transform = dataset.GetGeoTransform()
        if (
            not math.isclose(transform[2], 0.0)
            or not math.isclose(transform[4], 0.0)
            or transform[1] <= 0
            or transform[5] >= 0
            or not math.isclose(abs(transform[1]), abs(transform[5]))
        ):
            raise ValueError("The TAMSAT raster has an unsupported grid transform.")
        self.width = int(dataset.RasterXSize)
        self.height = int(dataset.RasterYSize)
        self.geotransform = tuple(transform)
        self.projection = dataset.GetProjection()
        if not self.projection:
            right = transform[0] + self.width * transform[1]
            bottom = transform[3] + self.height * transform[5]
            if (
                -180.0 <= transform[0] < right <= 180.0
                and -90.0 <= bottom < transform[3] <= 90.0
            ):
                self.projection = "EPSG:4326"
            else:
                raise ValueError(
                    "The TAMSAT raster has no CRS and its grid is not in longitude/latitude coordinates."
                )
        self.step = abs(float(transform[1]))
        if not math.isclose(self.step, GRID_STEP, rel_tol=0.0, abs_tol=1e-8):
            raise ValueError("The TAMSAT raster does not have the expected 0.0375 degree resolution.")
        self.axes = SimpleNamespace(
            latitude=SimpleNamespace(
                values=transform[3] + (np.arange(self.height) + 0.5) * transform[5]
            ),
            longitude=SimpleNamespace(
                values=transform[0] + (np.arange(self.width) + 0.5) * transform[1]
            ),
        )


def raster_url(day):
    """Public TAMSAT v3.1 daily NetCDF URL."""
    return (
        f"{ROOT_URL}/{day.year}/{day:%m}/"
        f"rfe{day:%Y_%m_%d}.v3.1.nc"
    )


def open_tamsat_raster(day):
    """Download and open one daily TAMSAT rainfall field through GDAL; None when the archive has no file."""
    from osgeo import gdal

    url = raster_url(day)
    content = fetch(url, urlopen)
    if content is None:
        return None
    descriptor, path = tempfile.mkstemp(prefix="weather-extractor-tamsat-", suffix=".nc")
    os.close(descriptor)
    try:
        Path(path).write_bytes(content)
        dataset = gdal.Open(f'NETCDF:"{path}":{VARIABLE}', gdal.GA_ReadOnly)
        if dataset is None:
            detail = gdal.GetLastErrorMsg()
            raise OSError(
                f"GDAL could not open TAMSAT rainfall for {day:%Y-%m-%d}: "
                f"{detail or url}"
            )
        return _TemporaryRaster(dataset, path)
    except Exception:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass
        raise


def _read_cells(dataset, window):
    rows = np.asarray(window.lat_indices, dtype=int)
    columns = np.asarray(window.lon_indices, dtype=int)
    row_start, row_stop = int(rows.min()), int(rows.max()) + 1
    column_start, column_stop = int(columns.min()), int(columns.max()) + 1
    band = dataset.GetRasterBand(1)
    block = band.ReadAsArray(
        column_start,
        row_start,
        column_stop - column_start,
        row_stop - row_start,
    )
    if block is None:
        raise OSError("GDAL could not read the selected TAMSAT rainfall cells.")
    values = np.asarray(block[rows - row_start, columns - column_start], dtype=np.float64)
    valid = np.isfinite(values)
    nodata = band.GetNoDataValue()
    if nodata is not None:
        valid &= values != nodata
    scale = band.GetScale()
    offset = band.GetOffset()
    values = values * (1.0 if scale is None else scale) + (0.0 if offset is None else offset)
    values[~valid] = np.nan
    return values


def _check_grid(dataset, grid):
    candidate = TamsatGrid(dataset)
    if (
        candidate.width != grid.width
        or candidate.height != grid.height
        or not np.allclose(candidate.geotransform, grid.geotransform)
        or candidate.projection != grid.projection
    ):
        raise ValueError("TAMSAT daily rasters do not share the same native grid.")


def _close_dataset(dataset):
    close = getattr(dataset, "Close", None) or getattr(dataset, "close", None)
    if close:
        close()


def _grid_layout(dataset, geometry, settings):
    grid = TamsatGrid(dataset)
    window, stations, labels = build_layout(
        grid.axes,
        geometry,
        settings["grid_mode"],
        settings.get("block_km"),
        settings.get("points") or [],
        step=grid.step,
        prefix=PREFIX,
    )
    return grid, window, stations, np.asarray(labels, dtype=int)


def _has_rainfall(dataset):
    """Whether the day has any value: rfe is empty on the days TAMSAT could not estimate."""
    window = SimpleNamespace(lat_indices=np.repeat(np.arange(dataset.RasterYSize), dataset.RasterXSize),
                             lon_indices=np.tile(np.arange(dataset.RasterXSize), dataset.RasterYSize))
    return bool(np.isfinite(_read_cells(dataset, window)).any())


def _prepare(settings, geometry, dataset_opener, is_canceled, apply_station_selection):
    """Stations of the run, from the first day of the first year with rainfall values."""
    year = int(settings["start_year"])
    first_values = None
    for offset in range((date(year + 1, 1, 1) - date(year, 1, 1)).days):
        if is_canceled():
            raise InterruptedError("TAMSAT extraction was canceled.")
        first_day = date(year, 1, 1) + timedelta(days=offset)
        try:
            dataset = dataset_opener(first_day)
        except Exception as exc:
            raise RuntimeError(f"Could not read TAMSAT rainfall for {first_day:%Y-%m-%d}: {exc}") from exc
        if dataset is None:
            continue
        try:
            grid, window, stations, labels = _grid_layout(dataset, geometry, settings)
            first_values = _read_cells(dataset, window)
            # An empty area can be the sea, or a day without any value: only then try the next day.
            if np.isfinite(first_values).any() or _has_rainfall(dataset):
                break
        finally:
            _close_dataset(dataset)
        first_values = None
    if first_values is None:
        raise ValueError(f"No TAMSAT rainfall file with values was found in {year}.")
    if is_canceled():
        raise InterruptedError("TAMSAT extraction was canceled.")

    on_grid = len(stations)
    has_data = np.isfinite(first_values)
    window, stations, labels, left_out = keep_cells_with_data(
        window, stations, labels, has_data, "TAMSAT"
    )
    first_values = first_values[has_data]
    if apply_station_selection and settings.get("station_ids") is not None:
        wanted = set(settings["station_ids"])
        keep_station = np.asarray([station["station"] in wanted for station in stations])
        first_values = first_values[keep_station[labels]]
        window, stations, labels = select_stations(window, stations, labels, settings["station_ids"])
    return grid, window, stations, labels, left_out, on_grid, first_day, first_values


def build_preview(settings, geometry, dataset_opener=None, is_canceled=None):
    """Use one TAMSAT day to preview the exact extraction layout and valid cells."""
    if "pcp" not in settings["variables"]:
        raise ValueError("TAMSAT provides precipitation only: select Precipitation.")
    is_canceled = is_canceled or (lambda: False)
    _, _, stations, _, _, _, _, _ = _prepare(
        dict(settings, variables=["pcp"]),
        geometry,
        dataset_opener or open_tamsat_raster,
        is_canceled,
        False,
    )
    return stations


def describe_grid(settings):
    mode = settings["grid_mode"]
    if mode in POINT_MODES:
        text = describe_points(settings, "TAMSAT")
    elif mode == "block":
        text = (
            f"{float(settings['block_km']):g} km custom grid, each station is the mean "
            "of the TAMSAT cells inside its block"
        )
    else:
        text = GRID_DESCRIPTIONS[mode]
    if settings.get("station_ids") is not None:
        text += f"; only the {len(settings['station_ids'])} station(s) selected on the map"
    return text


def extract_tamsat(settings, aoi_geometry, progress=None, is_canceled=None, dataset_opener=None):
    """Write TAMSAT v3.1 daily rainfall, preserving its native grid and calendar days."""
    start_year, end_year = int(settings["start_year"]), int(settings["end_year"])
    if start_year < FIRST_YEAR:
        raise ValueError("TAMSAT daily rainfall data start in 1983.")
    if start_year > end_year:
        raise ValueError("The first year must be less than or equal to the last year.")
    if "pcp" not in settings["variables"]:
        raise ValueError("TAMSAT provides precipitation only: select Precipitation.")
    settings = dict(settings, variables=["pcp"], timesteps=["daily"], swat_pcp_step="daily")
    is_canceled = is_canceled or (lambda: False)
    dataset_opener = dataset_opener or open_tamsat_raster

    def report(percentage, message):
        if progress:
            progress(percentage, message)

    report(1.0, "Opening the first TAMSAT daily NetCDF and building native-grid stations...")
    grid, window, stations, labels, left_out, on_grid, first_day, first_values = _prepare(
        settings, aoi_geometry, dataset_opener, is_canceled, True
    )
    station_count = len(stations)
    points = settings.get("points") or []
    elevations, uncovered = sample_elevations(stations, settings.get("dem_path", ""))
    for station, elevation in zip(stations, elevations):
        station["elev_m"] = elevation

    warnings = []
    skipped = len(points) - on_grid
    if settings["grid_mode"] in POINT_MODES and skipped:
        warnings.append(f"{skipped} point(s) lie outside the TAMSAT grid and were left out.")
    if left_out:
        warnings.append(f"{len(left_out)} station(s) have no TAMSAT data and were left out.")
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
    writer = OutputWriter(
        stations,
        output_dir,
        settings,
        ["pcp"],
        settings.get("timezone", "Etc/GMT+6"),
        source=SOURCE,
    )
    writer.start()

    years = list(range(start_year, end_year + 1))
    days_by_year = {
        year: (date(year + 1, 1, 1) - date(year, 1, 1)).days for year in years
    }
    dates_total = sum(days_by_year.values())
    dates_done = 0
    missing = 0
    missing_files = []
    cell_index = np.arange(len(window.lon_indices))

    def mean_cells(values):
        return station_means(values.reshape(1, -1), cell_index, labels, station_count)[0]

    def read_day(day):
        if is_canceled():
            raise InterruptedError("TAMSAT extraction was canceled.")
        if day == first_day:  # read to place the stations
            return mean_cells(first_values)
        try:
            dataset = dataset_opener(day)
        except Exception as exc:
            raise RuntimeError(
                f"Could not read TAMSAT rainfall for {day:%Y-%m-%d}: {exc}"
            ) from exc
        if dataset is None:
            missing_files.append(day)
            return np.full(station_count, np.nan)
        try:
            _check_grid(dataset, grid)
            return mean_cells(_read_cells(dataset, window))
        finally:
            _close_dataset(dataset)

    workers = max(1, min(int(settings.get("parallel_workers", 1)), MAX_DOWNLOAD_WORKERS))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for year in years:
            if is_canceled():
                raise InterruptedError("TAMSAT extraction was canceled.")
            day_count = days_by_year[year]
            fields = {"pcp_mm": np.full((day_count, station_count), np.nan, dtype=np.float32)}
            report(
                5.0 + 90.0 * dates_done / dates_total,
                f"Reading TAMSAT daily rainfall: {dates_done:,} of {dates_total:,} days",
            )
            next_index = 0
            pending = {}
            while next_index < day_count and len(pending) < workers:
                if is_canceled():
                    raise InterruptedError("TAMSAT extraction was canceled.")
                day = date(year, 1, 1) + timedelta(days=next_index)
                pending[pool.submit(read_day, day)] = next_index
                next_index += 1
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    fields["pcp_mm"][index] = future.result()
                    dates_done += 1
                    report(
                        5.0 + 90.0 * dates_done / dates_total,
                        f"Reading TAMSAT daily rainfall: {dates_done:,} of {dates_total:,} days",
                    )
                    if next_index < day_count:
                        if is_canceled():
                            raise InterruptedError("TAMSAT extraction was canceled.")
                        day = date(year, 1, 1) + timedelta(days=next_index)
                        pending[pool.submit(read_day, day)] = next_index
                        next_index += 1
            writer.write_year(daily_stamps(year, settings.get("timezone", "Etc/GMT+6")), {},
                              daily_series=fields)
            missing += int(np.isnan(fields["pcp_mm"]).sum())

    removed = writer.drop_stations_without_data()
    if removed:
        stations = writer.stations
        locations_path, gpkg_path = write_station_locations(
            stations, output_dir, settings.get("target_crs"), prefix=PREFIX, step=grid.step
        )
    if missing:
        warnings.append(f"{missing:,} station-day(s) have no TAMSAT precipitation value.")
    if missing_files:
        dates = sorted(f"{day:%Y-%m-%d}" for day in missing_files)
        more = f", and {len(dates) - 20:,} more" if len(dates) > 20 else ""
        warnings.append(
            f"{len(dates):,} daily TAMSAT file(s) are not in the archive (HTTP 404) and were written as "
            f"missing: {', '.join(dates[:20])}{more}."
        )

    report(97.0, "Writing statistics and README...")
    summary_path = writer.finish()
    manifest = output_dir / "README.txt"
    _write_readme(manifest, settings, stations, warnings, grid)
    warnings_file = write_warnings(output_dir, warnings)
    report(100.0, "Extraction complete")
    return {
        "dataset": "tamsat",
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
    lines = [
        f"TAMSAT v3.1 daily gridded rainfall, {retrieved_with()}",
        "Source: TAMSAT Research Group, University of Reading "
        "(https://gws-access.jasmin.ac.uk/public/tamsat/rfe/data/v3.1/)",
        f"Daily files: {ROOT_URL}/{{year}}/{{month}}/rfe{{YYYY_MM_DD}}.v3.1.nc",
        f"Data accessed: {date.today().isoformat()}",
        f"Requested dates: {settings['start_year']}-01-01 through {settings['end_year']}-12-31",
        "CSV time step: daily",
        f"Grid: {describe_grid(settings)} (native cell spacing {grid.step:g} degree)",
        f"Stations: {len(stations)}",
        "Variable: precipitation (TAMSAT NetCDF variable rfe; mm/day)",
        "",
        "Conventions:",
        "- Values are read from the published daily TAMSAT v3.1 rfe variable; rfe_filled is not used. "
        "The NetCDF longitude/latitude axes define EPSG:4326 when GDAL does not expose a CRS.",
        "- Daily values retain their published calendar dates; the timezone setting does not shift them.",
        "- Coordinate-of-interest and polygon-centroid stations use the nearest native TAMSAT cell.",
        "- Custom-grid stations are the mean of valid native TAMSAT cells inside each block; "
        "no raster resampling is applied.",
        "- Direct access downloads one public, full-domain NetCDF file per day. A small area of interest "
        "does not reduce the file size. No Google Earth Engine project, API key, or account is required. "
        "The archive documents no request quota; the plugin uses at most four concurrent downloads, "
        "and long periods can still require substantial network transfer and processing.",
        "- TAMSAT rainfall covers Africa from 1983 onward. Use is subject to the TAMSAT Data Policy.",
        "- Missing SWAT+ precipitation values and elevations use -99.",
    ]
    if warnings:
        lines += ["", f"Warnings: {len(warnings)}, listed in warnings.txt."]
    lines += [
        "",
        "TAMSAT data policy and required references:",
        "- Maidment, R. I., et al. (2017). A new, long-term daily satellite-based rainfall dataset "
        "for operational monitoring in Africa. Scientific Data, 4, 170063. "
        "https://doi.org/10.1038/sdata.2017.63",
        "- Tarnavsky, E., et al. (2014). Extension of the TAMSAT Satellite-based Rainfall Monitoring "
        "over Africa and from 1983 to present. Journal of Applied Meteorology and Climate. "
        "https://doi.org/10.1175/JAMC-D-14-0016.1",
        "- Maidment, R. I., et al. (2014). The 30 year TAMSAT African Rainfall Climatology and "
        "Time series (TARCAT) data set. Journal of Geophysical Research. "
        "https://doi.org/10.1002/2014JD021927",
        citation_line(),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
