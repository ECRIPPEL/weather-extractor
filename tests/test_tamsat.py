"""Offline tests for TAMSAT daily rainfall access and output."""

from datetime import date
from io import BytesIO
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
import shapely

from weather_extractor import tamsat_processing as tamsat


TRANSFORM = (-19.03125, 0.0375, 0.0, 38.04375, 0.0, -0.0375)


class FakeBand:
    def __init__(self, values):
        self.values = values

    def ReadAsArray(self, xoff, yoff, xsize, ysize):
        return self.values[yoff:yoff + ysize, xoff:xoff + xsize]

    def GetNoDataValue(self):
        return -9999.0

    def GetScale(self):
        return None

    def GetOffset(self):
        return None


class FakeRaster:
    def __init__(self, values):
        self.values = np.asarray(values, dtype=np.float32)
        self.RasterYSize, self.RasterXSize = self.values.shape
        self.closed = False

    def GetGeoTransform(self):
        return TRANSFORM

    def GetProjection(self):
        return "EPSG:4326"

    def GetRasterBand(self, _index):
        return FakeBand(self.values)

    def close(self):
        self.closed = True


def settings(output_dir, **overrides):
    values = {
        "dataset": "tamsat",
        "start_year": 2020,
        "end_year": 2020,
        "output_dir": str(output_dir),
        "timezone": "UTC",
        "timesteps": ["daily"],
        "swat_pcp_step": "daily",
        "grid_mode": "single",
        "block_km": None,
        "variables": ["pcp"],
        "parallel_workers": 1,
        "write_csv": True,
        "write_swat": False,
        "dem_path": "",
        "target_crs": "EPSG:4326",
        "points": [],
        "station_ids": None,
    }
    values.update(overrides)
    return values


class TamsatTests(unittest.TestCase):
    def test_raster_url_selects_daily_v31_netcdf(self):
        self.assertEqual(
            tamsat.raster_url(date(2024, 1, 2)),
            "https://gws-access.jasmin.ac.uk/public/tamsat/rfe/data/v3.1/daily/"
            "2024/01/rfe2024_01_02.v3.1.nc",
        )

    def test_downloaded_netcdf_is_opened_as_rfe_and_removed_on_close(self):
        opened = {}

        def open_dataset(name, _mode):
            opened["name"] = name
            opened["dataset"] = FakeRaster(np.ones((4, 4), dtype=np.float32))
            return opened["dataset"]

        fake_gdal = SimpleNamespace(GA_ReadOnly=0, GetLastErrorMsg=lambda: "", Open=open_dataset)
        osgeo = ModuleType("osgeo")
        osgeo.gdal = fake_gdal
        with patch.dict(sys.modules, {"osgeo": osgeo}), \
             patch.object(tamsat, "urlopen", return_value=BytesIO(b"netcdf")):
            raster = tamsat.open_tamsat_raster(date(2024, 1, 2))
            path = raster._path
            self.assertTrue(path.exists())
            self.assertEqual(opened["name"], f'NETCDF:"{path}":rfe')
            self.assertEqual(path.read_bytes(), b"netcdf")
            raster.close()
        self.assertFalse(path.exists())
        self.assertTrue(opened["dataset"].closed)

    def test_preview_uses_native_cells_with_rainfall_data(self):
        values = np.ones((4, 4), dtype=np.float32)
        values[0, 0] = -9999
        raster = FakeRaster(values)
        area = shapely.box(-19.025, 37.985, -18.95, 38.045)
        stations = tamsat.build_preview(
            settings(Path("unused"), grid_mode="original"),
            area,
            dataset_opener=lambda _day: raster,
        )
        self.assertEqual(len(stations), 3)
        self.assertTrue(all(station["station"].startswith("tamsat_") for station in stations))
        self.assertTrue(raster.closed)

    def test_missing_gdal_crs_uses_verified_tamsat_geographic_grid(self):
        raster = FakeRaster(np.ones((4, 4), dtype=np.float32))
        raster.GetProjection = lambda: ""
        grid = tamsat.TamsatGrid(raster)
        self.assertEqual(grid.projection, "EPSG:4326")
        tamsat._check_grid(raster, grid)

    def test_missing_gdal_crs_rejects_non_geographic_grid(self):
        raster = FakeRaster(np.ones((4, 4), dtype=np.float32))
        raster.GetProjection = lambda: ""
        raster.GetGeoTransform = lambda: (1000.0, 0.0375, 0.0, 1000.0, 0.0, -0.0375)
        with self.assertRaisesRegex(ValueError, "not in longitude/latitude coordinates"):
            tamsat.TamsatGrid(raster)

    def test_custom_grid_averages_native_rainfall_cells(self):
        values = np.arange(16, dtype=np.float32).reshape(4, 4) + 1
        raster = FakeRaster(values)
        area = shapely.box(-19.03, 37.98, -18.96, 38.04)
        grid, window, stations, labels = tamsat._grid_layout(
            raster,
            area,
            settings(Path("unused"), grid_mode="block", block_km=25.0),
        )
        self.assertAlmostEqual(grid.step, tamsat.GRID_STEP)
        self.assertEqual(len(stations), 1)
        cells = tamsat._read_cells(raster, window)
        mean = tamsat.station_means(
            cells.reshape(1, -1), np.arange(len(window.lon_indices)), labels, len(stations)
        )[0, 0]
        self.assertAlmostEqual(mean, 3.5)

    def test_extract_writes_daily_precipitation_on_published_dates(self):
        with tempfile.TemporaryDirectory() as output:
            area = shapely.box(-19.02, 37.99, -18.96, 38.04)

            def open_raster(_day):
                return FakeRaster(np.full((4, 4), 2.5, dtype=np.float32))

            with patch.object(tamsat, "sample_elevations", return_value=([-99.0], [])), \
                 patch.object(
                     tamsat,
                     "write_station_locations",
                     side_effect=lambda stations, folder, *args, **kwargs: (
                         Path(folder) / "station_locations.csv",
                         Path(folder) / "tamsat_test.gpkg",
                     ),
                 ):
                result = tamsat.extract_tamsat(
                    settings(Path(output), parallel_workers=4, write_swat=True),
                    area,
                    dataset_opener=open_raster,
                )

            self.assertEqual(result["dataset"], "tamsat")
            self.assertEqual(result["station_count"], 1)
            daily = pd.read_csv(Path(output) / "tamsat_centroid_daily.csv")
            self.assertEqual(len(daily), 366)
            self.assertIn("pcp_mm", daily.columns)
            self.assertEqual(daily.loc[0, "pcp_mm"], 2.5)
            self.assertEqual(daily.loc[0, "date"], "2020-01-01")
            swat_file = Path(output) / "swatplus_weather" / "tamsat_centroid.pcp"
            self.assertTrue(swat_file.exists())
            self.assertFalse((Path(output) / "swatplus_weather" / "tamsat_centroid.tmp").exists())
            manifest = (Path(output) / "README.txt").read_text(encoding="utf-8")
            self.assertIn("native cell spacing 0.0375 degree", manifest)
            self.assertIn("NetCDF variable rfe", manifest)

    def test_worker_queue_refills_when_a_later_day_finishes_first(self):
        area = shapely.box(-19.02, 37.99, -18.96, 38.04)
        next_day_started = Event()
        slow_day_saw_refill = []
        opened = []

        def open_raster(day):
            if day == date(2020, 1, 2):
                slow_day_saw_refill.append(next_day_started.wait(timeout=2))
            elif day == date(2020, 1, 4):
                next_day_started.set()
            raster = FakeRaster(np.full((4, 4), 2.5, dtype=np.float32))
            opened.append(raster)
            return raster

        with tempfile.TemporaryDirectory() as output, \
             patch.object(tamsat, "sample_elevations", return_value=([-99.0], [])), \
             patch.object(
                 tamsat,
                 "write_station_locations",
                 side_effect=lambda _stations, folder, *args, **kwargs: (
                     Path(folder) / "station_locations.csv",
                     Path(folder) / "tamsat_test.gpkg",
                 ),
             ):
            tamsat.extract_tamsat(
                settings(Path(output), parallel_workers=2),
                area,
                dataset_opener=open_raster,
            )

        self.assertEqual(slow_day_saw_refill, [True])
        self.assertTrue(all(raster.closed for raster in opened))

    def test_requires_existing_precipitation_control(self):
        area = shapely.box(-19.02, 37.99, -18.96, 38.04)
        with self.assertRaisesRegex(ValueError, "precipitation only"):
            tamsat.build_preview(
                settings(Path("unused"), variables=["tmp"]),
                area,
                dataset_opener=lambda _day: FakeRaster(np.ones((4, 4))),
            )


if __name__ == "__main__":
    unittest.main()
