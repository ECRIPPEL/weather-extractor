"""Grid availability preview uses extraction station locations without reading weather data."""

from types import SimpleNamespace
import unittest

import numpy as np
import shapely

from weather_extractor.grid_preview import availability_summary, build_preview


STEP = 1.0 / 120.0
PROJECTION = ("EPSG:4326", [0.1, 0, -180.05, 0, -0.1, 90.05])


class FakeVariable:
    """One hour of an archive variable; the columns in ``sea`` have no value."""

    encoding = {}

    def __init__(self, sea):
        self.sea = sea

    def isel(self, time, latitude, longitude):
        rows, cols = range(3)[latitude], range(3)[longitude]
        values = np.ones((1, len(rows), len(cols)))
        for index, col in enumerate(cols):
            if col in self.sea:
                values[:, :, index] = np.nan
        return SimpleNamespace(values=values)


class FakeArchive:
    def __init__(self, sea=()):
        self.latitude = SimpleNamespace(values=np.array([30.0, 30.0 + STEP, 30.0 + 2 * STEP]))
        self.longitude = SimpleNamespace(values=np.array([-97.0, -97.0 + STEP, -97.0 + 2 * STEP]))
        self.closed = False
        self.sea = sea

    def __getitem__(self, name):
        return FakeVariable(self.sea)

    def close(self):
        self.closed = True


def settings(**overrides):
    values = {
        "dataset": "aorc",
        "start_year": 1979,
        "end_year": 2025,
        "grid_mode": "original",
        "block_km": 10,
        "points": [],
        "variables": ["pcp", "tmp"],
    }
    values.update(overrides)
    return values


class GridPreviewTests(unittest.TestCase):
    def test_aorc_multipart_area_previews_exact_grid_cells_and_closes_metadata(self):
        archive = FakeArchive()
        area = shapely.MultiPolygon(
            [
                shapely.box(-97.001, 29.999, -96.999, 30.001),
                shapely.box(-97.0 + 2 * STEP - 0.001, 30.0 + 2 * STEP - 0.001,
                            -97.0 + 2 * STEP + 0.001, 30.0 + 2 * STEP + 0.001),
            ]
        )
        result = build_preview(settings(), area, dataset_opener=lambda _year: archive)
        locations = [(station["lon"], station["lat"]) for station in result["stations"]]
        self.assertEqual(locations, [(-97.0, 30.0), (-97.0 + 2 * STEP, 30.0 + 2 * STEP)])
        self.assertTrue(archive.closed)

    def test_aorc_block_and_point_modes_use_the_extraction_layout(self):
        archive = FakeArchive()
        area = shapely.box(-97.001, 29.999, -96.98, 30.02)
        block = build_preview(
            settings(grid_mode="block", block_km=10),
            area,
            dataset_opener=lambda _year: archive,
        )
        self.assertTrue(block["stations"])
        self.assertTrue(all(station["cells"] > 0 for station in block["stations"]))

        point = {"site_id": "Gauge 001", "lon": -97.0, "lat": 30.0}
        for mode in ("points", "centroids"):
            result = build_preview(
                settings(grid_mode=mode, points=[point]),
                area,
                dataset_opener=lambda _year: archive,
            )
            self.assertEqual(len(result["stations"]), 1)
            self.assertEqual(result["stations"][0]["station"], "aorc_gauge_001")

    def test_stations_without_data_are_not_shown(self):
        area = shapely.box(-97.0 - STEP / 2, 30.0 - STEP / 2, -97.0 + 2.5 * STEP, 30.0 + 2.5 * STEP)  # 3 x 3 cells
        result = build_preview(settings(), area, dataset_opener=lambda _year: FakeArchive(sea=(2,)))
        self.assertEqual(len(result["stations"]), 6, "the third column is over the sea")
        self.assertTrue(result["headline"].startswith("Found 6 AORC station(s)"))

    def test_era5_single_station_uses_the_selected_grid_cell(self):
        result = build_preview(
            settings(dataset="era5land", start_year=1950, grid_mode="single"),
            shapely.box(-53.84, -29.74, -53.76, -29.66),
            projection=PROJECTION,
        )
        station = result["stations"][0]
        self.assertAlmostEqual(station["lon"], -53.8)
        self.assertAlmostEqual(station["lat"], -29.7)
        self.assertIn("1950-01-01", result["summary"])

    def test_selected_polygons_and_headline(self):
        area = shapely.box(-97.001, 29.999, -96.999, 30.001)
        result = build_preview(
            settings(grid_mode="single", subbasin_feature_ids=[10]),
            area,
            dataset_opener=lambda _year: FakeArchive(),
        )
        self.assertEqual(len(result["stations"]), 1)
        self.assertIn("Selected polygons: 1.", result["summary"])
        self.assertIn("Only stations selected on the map", result["summary"])
        self.assertTrue(result["headline"].startswith("Found 1 AORC station(s) for 1979-2025"))

    def test_summary_discloses_source_coverage_selection_and_non_download(self):
        summary = availability_summary(
            settings(dataset="aorc", start_year=1979, variables=["pcp", "unknown"]), 12
        )
        self.assertIn("1979-02-01", summary)
        self.assertIn("Selected period: 1979-02-01 to 2025-12-31", summary)
        self.assertIn("Selected variables: precipitation.", summary)
        self.assertIn("12 extraction station(s)", summary)
        self.assertIn("No weather data was downloaded", summary)


if __name__ == "__main__":
    unittest.main()
