"""Grid locations and metadata for a non-destructive availability preview."""

from datetime import datetime

from .aorc_processing import (
    VARIABLE_LABELS, archive_variables, build_layout, cells_with_data, keep_cells_with_data, open_aorc_year,
)
from . import chirps_processing as chirps
from . import gridmet_processing as gridmet
from . import prism_processing as prism
from . import tamsat_processing as tamsat
from . import africa_precipitation_processing as africa_precipitation
from .era5_processing import Grid, GRID_MARGIN_DEG, PREFIX as ERA5_PREFIX, grid_bounds, land_cells, sample_cells


DATASETS = {
    "aorc": {
        "name": "AORC",
        "first_date": "1979-02-01",
        "coverage": "contiguous United States and contributing areas",
    },
    "era5land": {
        "name": "ERA5-Land",
        "first_date": "1950-01-01",
        "coverage": "global land; some grid cells may have no values",
    },
    "chirps_rnl": {
        "name": "CHIRPS 3.0 RNL",
        "first_date": "1981-01-01",
        "coverage": "land between 60 S and 60 N; daily values split from 5-day totals with ERA5",
    },
    "chirps_sat": {
        "name": "CHIRPS 3.0 SAT",
        "first_date": "1981-01-01",
        "coverage": "land between 60 S and 60 N; daily values split from 5-day totals with IMERG",
    },
    "prism": {
        "name": "PRISM",
        "first_date": "1981-01-01",
        "coverage": "contiguous United States, native grid ~4.6 km",
    },
    "tamsat": {
        "name": "TAMSAT",
        "first_date": "1983-01-01",
        "coverage": "Africa",
    },
    "arc2": {
        "name": "ARC2",
        "first_date": "1983-01-01",
        "coverage": "Africa",
    },
    "rfe2": {
        "name": "RFE2",
        "first_date": "2001-01-01",
        "coverage": "Africa",
    },
    "gridmet": {
        "name": "gridMET",
        "first_date": "1979-01-01",
        "coverage": "contiguous United States",
    },
}
# Datasets read through Google Earth Engine (grid projection and getRegion tables).
EARTH_ENGINE_DATASETS = ("era5land", "chirps_rnl", "chirps_sat", "gridmet", "prism")
# Station name prefix of each one, as in its extraction: 'Only stations selected on the map' matches names.
EARTH_ENGINE_PREFIXES = {
    "era5land": ERA5_PREFIX, "chirps_rnl": chirps.PREFIX, "chirps_sat": chirps.PREFIX,
    "gridmet": gridmet.PREFIX, "prism": prism.PREFIX,
}


def build_preview(
    settings, geometry, dataset_opener=None, projection=None, fetcher=None, is_canceled=None
):
    """Return the exact station layout used by extraction, without reading weather series.

    Stations without data (cells over the sea or outside coverage) are left out, as in the
    extraction. Earth Engine datasets check one image from their collection.
    """
    dataset = settings.get("dataset", "aorc")
    points = settings.get("points") or []
    if dataset == "aorc":
        opener = dataset_opener or open_aorc_year
        archive = opener(int(settings["start_year"]))
        try:
            window, stations, labels = build_layout(
                archive,
                geometry,
                settings["grid_mode"],
                settings.get("block_km"),
                points,
                prefix="aorc",
            )
            has_data = cells_with_data(archive, window, archive_variables(settings["variables"])[0])
        finally:
            close = getattr(archive, "close", None)
            if close:
                close()
        _, stations, _, _ = keep_cells_with_data(window, stations, labels, has_data, "AORC")
    elif dataset in EARTH_ENGINE_DATASETS:
        name = DATASETS[dataset]["name"]
        if projection is None:
            raise ValueError(f"An Earth Engine grid projection is required for a {name} preview.")
        _, transform = projection
        grid = Grid(transform, grid_bounds(geometry, settings["grid_mode"], points), margin=GRID_MARGIN_DEG)
        window, stations, labels = build_layout(
            grid.axes(),
            geometry,
            settings["grid_mode"],
            settings.get("block_km"),
            points,
            step=grid.step,
            prefix=EARTH_ENGINE_PREFIXES[dataset],
        )
        if fetcher is not None:
            _, cell_index, cell_of_window, cells = sample_cells(grid, window)
            if dataset == "era5land":
                found = land_cells(fetcher, grid, cell_index, cells, is_canceled)
            elif dataset == "gridmet":
                found = gridmet.data_cells(fetcher, grid, cell_index, cells, is_canceled)
            elif dataset == "prism":
                found = prism.data_cells(
                    fetcher,
                    grid,
                    cell_index,
                    cells,
                    is_canceled,
                    prism.bands_for(settings["variables"])[0],
                )
            else:
                found = chirps.data_cells(fetcher, grid, cell_index, cells, is_canceled)
            _, stations, _, _ = keep_cells_with_data(window, stations, labels, found[cell_of_window], name)
    elif dataset == "tamsat":
        stations = tamsat.build_preview(
            settings, geometry, dataset_opener=dataset_opener, is_canceled=is_canceled
        )
    elif dataset in ("arc2", "rfe2"):
        stations = africa_precipitation.build_preview(
            settings, geometry, dataset_opener=dataset_opener, is_canceled=is_canceled
        )
    else:
        raise ValueError(f"Unknown gridded dataset: {dataset}")

    return {
        "dataset": dataset,
        "stations": stations,
        "headline": headline(settings, len(stations)),
        "summary": availability_summary(settings, len(stations)),
    }


def headline(settings, station_count):
    """One line for the tab, as the status of 'Check available data'; details go to its tooltip."""
    name = DATASETS[settings.get("dataset", "aorc")]["name"]
    years = f"{settings['start_year']}-{settings['end_year']}"
    return f"Found {station_count:,} {name} station(s) for {years} (checked {datetime.now():%H:%M}). Hover for details."


def availability_summary(settings, station_count):
    """Describe the selected period and variables without implying a data download."""
    dataset = DATASETS[settings.get("dataset", "aorc")]
    first_year = int(settings["start_year"])
    last_year = int(settings["end_year"])
    first_date = dataset["first_date"] if first_year == int(dataset["first_date"][:4]) else f"{first_year}-01-01"
    if settings.get("dataset") == "gridmet":
        gridmet_labels = {
            "pcp": "precipitation (pr)",
            "tmp": "Tmin/Tmax (tmmn/tmmx)",
            "slr": "downward shortwave radiation (srad)",
            "wnd": "wind speed (vs)",
            "rmin": "minimum relative humidity",
            "rmax": "maximum relative humidity",
            "sph": "specific humidity",
            "th": "wind direction",
        }
        variables = [gridmet_labels[key] for key in settings["variables"] if key in gridmet_labels]
    else:
        variables = [VARIABLE_LABELS[key] for key in settings["variables"] if key in VARIABLE_LABELS]
    if settings.get("dataset") in ("prism", "gridmet"):
        preview_detail = "One daily Earth Engine image was sampled to check grid cells; no time series was downloaded."
    elif settings.get("dataset") == "tamsat":
        preview_detail = "One daily NetCDF file was sampled to check native cells; no time series was downloaded."
    elif settings.get("dataset") in ("arc2", "rfe2"):
        preview_detail = "One daily binary grid was sampled to check native cells; no time series was downloaded."
    else:
        preview_detail = "No weather data was downloaded."
    lines = [
        f"{dataset['name']} nominal coverage starts {dataset['first_date']} ({dataset['coverage']}).",
        f"Selected period: {first_date} to {last_year}-12-31.",
        "Selected variables: " + (", ".join(variables) if variables else "none") + ".",
        f"Preview locations: {station_count:,} extraction station(s). {preview_detail}",
    ]
    selected_polygons = settings.get("subbasin_feature_ids")
    if selected_polygons is not None:
        lines.append(f"Selected polygons: {len(selected_polygons):,}.")
    lines.append("To download only some stations, select them on the map and check 'Only stations selected on the map'.")
    return "\n".join(lines)
