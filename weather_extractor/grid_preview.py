"""Grid locations and metadata for a non-destructive availability preview."""

from datetime import datetime

from .aorc_processing import VARIABLE_LABELS, build_layout, open_aorc_year
from .era5_processing import Grid, GRID_MARGIN_DEG, PREFIX as ERA5_PREFIX, grid_bounds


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
}


def build_preview(settings, geometry, dataset_opener=None, projection=None):
    """Return the exact station layout used by extraction without reading weather data."""
    dataset = settings.get("dataset", "aorc")
    points = settings.get("points") or []
    if dataset == "aorc":
        opener = dataset_opener or open_aorc_year
        archive = opener(int(settings["start_year"]))
        try:
            _, stations, _ = build_layout(
                archive,
                geometry,
                settings["grid_mode"],
                settings.get("block_km"),
                points,
                prefix="aorc",
            )
        finally:
            close = getattr(archive, "close", None)
            if close:
                close()
    elif dataset == "era5land":
        if projection is None:
            raise ValueError("An Earth Engine grid projection is required for an ERA5-Land preview.")
        _, transform = projection
        grid = Grid(transform, grid_bounds(geometry, settings["grid_mode"], points), margin=GRID_MARGIN_DEG)
        _, stations, _ = build_layout(
            grid.axes(),
            geometry,
            settings["grid_mode"],
            settings.get("block_km"),
            points,
            step=grid.step,
            prefix=ERA5_PREFIX,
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
    variables = [VARIABLE_LABELS[key] for key in settings["variables"] if key in VARIABLE_LABELS]
    lines = [
        f"{dataset['name']} nominal coverage starts {dataset['first_date']} ({dataset['coverage']}).",
        f"Selected period: {first_date} to {last_year}-12-31.",
        "Selected variables: " + (", ".join(variables) if variables else "none") + ".",
        f"Preview locations: {station_count:,} extraction station(s). No weather data was downloaded.",
    ]
    selected_polygons = settings.get("subbasin_feature_ids")
    if selected_polygons is not None:
        lines.append(f"Selected polygons: {len(selected_polygons):,}.")
    lines.append("To download only some stations, select them on the map and check 'Only stations selected on the map'.")
    return "\n".join(lines)
