"""Offline checks of ARC2, RFE2, gridMET, PRISM, and the daily-file downloads."""

from datetime import date
import gzip
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import numpy as np
import pandas as pd
import shapely

from weather_extractor import africa_precipitation_processing as africa
from weather_extractor import downloads, gridmet_processing as gridmet, prism_processing as prism
from weather_extractor import tamsat_processing as tamsat
from weather_extractor.grid_preview import build_preview
from tests.test_tamsat import FakeRaster, settings as tamsat_settings


# 1/24 degree cells, as gridMET and PRISM in Earth Engine.
STEP = 1.0 / 24.0
PROJECTION = ("EPSG:4326", [STEP, 0, -125.0, 0, -STEP, 50.0])
US_AREA = shapely.box(-97.0, 32.0, -96.8, 32.2)
LUSAKA = (28.3, -15.4)


def settings(output_dir, dataset, **overrides):
    return dict(tamsat_settings(output_dir), dataset=dataset, **overrides)


def file_bytes(rain_at):
    """A NOAA CPC file, rows from 40 S to 40 N, with 25 mm in the cell of ``rain_at`` (lon, lat)."""
    values = np.zeros(africa.GRID_SHAPE, dtype=">f4")
    lon, lat = rain_at
    values[round((lat + 40.0) / 0.1), round((lon + 20.0) / 0.1)] = 25.0
    return gzip.compress(values.tobytes())


class FakeEarthEngine:
    """getRegion tables with the same value of each band in every cell and day."""

    def __init__(self, values):
        self.values = values

    def __call__(self, points, start, end, bands):
        rows = [["id", "longitude", "latitude", "time"] + list(bands)]
        for day in pd.date_range(start, end, freq="D", inclusive="left"):
            for lon, lat in points:
                rows.append(["", lon, lat, int(day.value // 1_000_000)] + [self.values[band] for band in bands])
        return rows


class AfricaTests(unittest.TestCase):
    def test_rain_stays_at_its_latitude(self):
        for dataset in ("arc2", "rfe2"):
            with patch.object(africa, "urlopen", return_value=BytesIO(file_bytes(LUSAKA))):
                values = africa.open_daily_grid(dataset, date(2024, 1, 15))
            row, col = np.unravel_index(np.argmax(values), values.shape)
            self.assertAlmostEqual(africa.GRID.latitude.values[row], LUSAKA[1], places=5)
            self.assertAlmostEqual(africa.GRID.longitude.values[col], LUSAKA[0], places=5)

    def test_run_writes_the_rain_of_the_point(self):
        points = [{"site_id": "south", "lon": LUSAKA[0], "lat": LUSAKA[1]},
                  {"site_id": "north", "lon": LUSAKA[0], "lat": -LUSAKA[1]}]
        with patch.object(africa, "urlopen", return_value=BytesIO(file_bytes(LUSAKA))):
            day_values = africa.open_daily_grid("arc2", date(2020, 1, 1))
        missing = date(2020, 3, 1)
        with tempfile.TemporaryDirectory() as folder:
            result = africa.extract_africa_precipitation(
                settings(folder, "arc2", grid_mode="points", points=points, parallel_workers=4),
                shapely.box(28.0, -16.0, 28.6, 16.0),
                dataset_opener=lambda day: None if day == missing else day_values,
            )
            south = pd.read_csv(Path(folder) / "arc2_south_daily.csv", index_col="date")["pcp_mm"]
            north = pd.read_csv(Path(folder) / "arc2_north_daily.csv")["pcp_mm"]
        self.assertEqual(south["2020-01-01"], 25.0)
        self.assertTrue(np.isnan(south["2020-03-01"]))
        self.assertEqual(north.max(), 0.0)
        self.assertTrue(any("2020-03-01" in warning for warning in result["warnings"]))


class DownloadTests(unittest.TestCase):
    def test_network_failures_are_tried_again(self):
        answers = [URLError("reset"), HTTPError("u", 503, "busy", None, None), BytesIO(b"data")]
        waits = []

        def opener(_url, timeout):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.assertEqual(downloads.fetch("u", opener, sleep=waits.append), b"data")
        self.assertEqual(waits, [2, 4])

    def test_missing_file_and_lasting_failure(self):
        def answer(code):
            def opener(_url, timeout):
                raise HTTPError("u", code, "", None, None)
            return opener

        self.assertIsNone(downloads.fetch("u", answer(404), sleep=lambda _s: None))
        with self.assertRaises(HTTPError):
            downloads.fetch("u", answer(500), sleep=lambda _s: None)


class TamsatGapTests(unittest.TestCase):
    AREA = shapely.box(-19.02, 37.99, -18.96, 38.04)

    def test_missing_and_empty_days_do_not_stop_the_run(self):
        empty = np.full((4, 4), -9999.0)

        def open_raster(day):
            if day in (date(2020, 1, 1), date(2020, 5, 5)):
                return None  # not in the archive
            return FakeRaster(empty if day == date(2020, 1, 2) else np.full((4, 4), 2.5))

        with tempfile.TemporaryDirectory() as folder:
            result = tamsat.extract_tamsat(tamsat_settings(folder), self.AREA, dataset_opener=open_raster)
            daily = pd.read_csv(Path(folder) / "tamsat_centroid_daily.csv", index_col="date")["pcp_mm"]
        self.assertEqual(daily[daily.isna()].index.tolist(), ["2020-01-01", "2020-01-02", "2020-05-05"])
        self.assertEqual(len(daily), 366)
        self.assertTrue(any("2020-01-01, 2020-05-05" in warning for warning in result["warnings"]))


class EarthEngineGridTests(unittest.TestCase):
    CASES = {
        "gridmet": (gridmet.extract_gridmet, ["pcp", "tmp", "slr", "wnd", "th"],
                    {"pr": 3.0, "tmmn": 283.15, "tmmx": 293.15, "srad": 200.0, "vs": 4.0, "th": 350.0},
                    {"pcp_mm": 3.0, "tmin_c": 10.0, "tmax_c": 20.0, "slr_mj_m2_day": 17.28, "wind_ms": 4.0,
                     "wind_direction_deg": 350.0}),
        "prism": (prism.extract_prism, ["pcp", "tmp"], {"ppt": 5.0, "tmin": -1.0, "tmax": 9.0},
                  {"pcp_mm": 5.0, "tmin_c": -1.0, "tmax_c": 9.0}),
    }

    def test_units_and_the_stations_selected_after_the_check(self):
        for dataset, (extract, variables, bands, expected) in self.CASES.items():
            with self.subTest(dataset), tempfile.TemporaryDirectory() as folder:
                chosen = settings(folder, dataset, grid_mode="original", variables=variables)
                fetcher = FakeEarthEngine(bands)
                checked = build_preview(chosen, US_AREA, projection=PROJECTION, fetcher=fetcher)["stations"]
                name = checked[3]["station"]
                self.assertTrue(name.startswith(f"{dataset}_"), name)
                result = extract(dict(chosen, station_ids=[name]), US_AREA, fetcher=fetcher, projection=PROJECTION)
                self.assertEqual(result["station_count"], 1)
                daily = pd.read_csv(Path(folder) / f"{name}_daily.csv")
                self.assertEqual(len(daily), 366)
                for column, value in expected.items():
                    self.assertAlmostEqual(daily[column].iloc[100], value, places=2, msg=column)


if __name__ == "__main__":
    unittest.main()
