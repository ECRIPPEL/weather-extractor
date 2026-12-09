"""Offline checks of the CHIRPS 3.0 extraction with a fake Earth Engine."""

from pathlib import Path
import tempfile
import unittest

import pandas as pd
import shapely

from weather_extractor import about, chirps_processing as chirps
from weather_extractor.aorc_processing import station_values
from weather_extractor.grid_preview import build_preview


# CHIRPS in Earth Engine: 0.05 degree cells from 180 W and 60 N.
PROJECTION = ("EPSG:4326", [0.05, 0, -180.0, 0, -0.05, 60.0])
AOI = shapely.box(-53.79, -29.69, -53.76, -29.66)  # centred on the cell centre (-53.775, -29.675)
SEA_WEST = -53.55  # cells east of this are "sea" (no values)


class FakeEarthEngine:
    """getRegion tables of daily images dated 00:00 UTC, with known values."""

    def __init__(self, precipitation=None, published_until=None):
        self.requests = []
        self.precipitation = precipitation  # {date: mm}, else 2 mm every day
        self.published_until = published_until  # no images after this day

    def __call__(self, points, start, end, bands):
        self.requests.append((len(points), start, end, list(bands)))
        rows = [["id", "longitude", "latitude", "time"] + list(bands)]
        for day in pd.date_range(start, end, freq="D", inclusive="left"):
            if self.published_until is not None and day > self.published_until:
                break
            for lon, lat in points:
                rows.append([day.strftime("%Y%m%d"), lon, lat, int(day.value // 1_000_000), self.value(day, lon, lat)])
        return rows

    def value(self, day, lon, lat):
        if lon > SEA_WEST or abs(lat) > 60:
            return None
        if self.precipitation is None:
            return 2.0
        return self.precipitation.get(day.strftime("%Y-%m-%d"), 0.0)


def settings(output_dir, **overrides):
    values = {
        "dataset": "chirps_rnl", "start_year": 2021, "end_year": 2021, "output_dir": str(output_dir),
        "timezone": "UTC", "timesteps": ["daily"], "swat_pcp_step": "daily", "grid_mode": "single",
        "block_km": None, "variables": ["pcp"], "parallel_workers": 3, "write_csv": True, "write_swat": True,
        "dem_path": "", "target_crs": "EPSG:4326",
    }
    values.update(overrides)
    return values


def data_requests(fetcher):
    """Requests of a whole year; the land check asks one day."""
    return [request for request in fetcher.requests if request[2] - request[1] > chirps.DAY]


class ChirpsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_chirps(self, area=AOI, fetcher=None, **overrides):
        fetcher = fetcher or FakeEarthEngine()
        result = chirps.extract_chirps(settings(self.output, **overrides), area, fetcher=fetcher, projection=PROJECTION)
        return result, fetcher

    def test_daily_precipitation_files_and_readme(self):
        # Hourly boxes of the other datasets do not apply: CHIRPS is daily only.
        result, fetcher = self.run_chirps(timesteps=["daily", "hourly"], swat_pcp_step="hourly",
                                          variables=["pcp", "tmp"])
        self.assertEqual(result["station_count"], 1)
        self.assertEqual(result["dataset"], "chirps_rnl")
        self.assertEqual(len(data_requests(fetcher)), 1, "one station, one request for the year")
        daily = pd.read_csv(self.output / "chirps_centroid_daily.csv")
        self.assertEqual(len(daily), 365)
        self.assertEqual(list(daily.columns[:4]), ["date", "year", "jday", "pcp_mm"])
        self.assertAlmostEqual(daily["lon"].iloc[0], -53.775, places=6)
        self.assertAlmostEqual(daily["lat"].iloc[0], -29.675, places=6)
        self.assertTrue((daily["pcp_mm"] == 2.0).all())
        self.assertFalse(list(self.output.glob("*_hourly.csv")))
        swat = self.output / "swatplus_weather"
        self.assertEqual(sorted(p.name for p in swat.glob("chirps_centroid.*")), ["chirps_centroid.pcp"])
        pcp = (swat / "chirps_centroid.pcp").read_text().splitlines()
        self.assertEqual(pcp[2].split()[:2], ["1", "0"], "one year, daily time step")
        self.assertEqual(len(pcp), 3 + 365)
        self.assertIn("CHIRPS 3.0 RNL", (swat / "pcp.cli").read_text())
        readme = (self.output / "README.txt").read_text(encoding="utf-8")
        self.assertIn("UCSB-CHC/CHIRPS/V3/DAILY_RNL", readme)
        self.assertIn("ECMWF ERA5", readme)
        self.assertIn("10.15780/G2JQ0P", readme)
        lines = readme.splitlines()
        self.assertTrue(lines[0].endswith(f"retrieved with Weather Extractor {about.version()}"))
        self.assertEqual(lines[-1], f"Cite as: {about.CITATION}")

    def test_coordinates_have_five_decimals(self):
        station = {"station": "s", "lat": -29.123456789, "lon": -53.987654321, "elev_m": 152.345}
        self.assertEqual(station_values(station, ["station", "lat", "lon", "elev_m"]),
                         {"station": "s", "lat": -29.12346, "lon": -53.98765, "elev_m": 152.3})

    def test_sat_product(self):
        result, _ = self.run_chirps(dataset="chirps_sat")
        self.assertEqual(result["dataset"], "chirps_sat")
        readme = (self.output / "README.txt").read_text(encoding="utf-8")
        self.assertIn("UCSB-CHC/CHIRPS/V3/DAILY_SAT", readme)
        self.assertIn("IMERG", readme)

    def test_days_keep_their_date_in_any_timezone(self):
        fake = FakeEarthEngine(precipitation={"2021-01-02": 7.0, "2021-12-31": 3.0})
        for timezone in ("Etc/GMT+6", "Etc/GMT-10", "America/Sao_Paulo"):
            self.run_chirps(fetcher=fake, timezone=timezone)
            daily = pd.read_csv(self.output / "chirps_centroid_daily.csv")
            self.assertEqual(len(daily), 365, timezone)
            self.assertEqual(daily.loc[daily["pcp_mm"] > 0, "date"].tolist(), ["2021-01-02", "2021-12-31"], timezone)

    def test_leap_year_and_several_years(self):
        self.run_chirps(start_year=2019, end_year=2020)
        daily = pd.read_csv(self.output / "chirps_centroid_daily.csv")
        self.assertEqual(len(daily), 365 + 366)
        self.assertEqual(daily["date"].iloc[-1], "2020-12-31")

    def test_cells_over_the_sea_are_left_out(self):
        coast = shapely.box(-53.65, -29.70, -53.45, -29.65)  # 4 columns: two on land, two over the sea
        result, fetcher = self.run_chirps(area=coast, grid_mode="original")
        self.assertEqual(result["station_count"], 2)
        self.assertEqual(sum(count for count, *_ in data_requests(fetcher)), 2, "the sea cells are not asked")
        self.assertIn("2 station(s) have no CHIRPS 3.0 RNL data", result["warnings"][0])
        self.assertEqual(pd.read_csv(self.output / "station_locations.csv")["station"].tolist(),
                         ["chirps_001", "chirps_002"])

    def test_area_without_data(self):
        with self.assertRaisesRegex(ValueError, "no CHIRPS 3.0 RNL data"):
            self.run_chirps(area=shapely.box(-53.40, -29.70, -53.30, -29.60))
        with self.assertRaisesRegex(ValueError, "no CHIRPS 3.0 SAT data"):
            self.run_chirps(area=shapely.box(-60.0, 64.0, -59.9, 64.1), dataset="chirps_sat")  # beyond 60 N
        self.assertFalse(list(self.output.glob("chirps_*")), "nothing downloaded")

    def test_days_not_published_yet_are_blank(self):
        fake = FakeEarthEngine(published_until=pd.Timestamp("2021-10-31", tz="UTC"))
        result, _ = self.run_chirps(fetcher=fake)
        daily = pd.read_csv(self.output / "chirps_centroid_daily.csv")
        self.assertEqual(int(daily["pcp_mm"].isna().sum()), 61, "November and December")
        self.assertTrue(any("61 station-day(s)" in warning for warning in result["warnings"]))
        rows = (self.output / "swatplus_weather" / "chirps_centroid.pcp").read_text().splitlines()
        self.assertEqual(rows[-1].split()[-1], "-99.000")

    def test_precipitation_must_be_selected(self):
        with self.assertRaisesRegex(ValueError, "precipitation only"):
            self.run_chirps(variables=["tmp"])

    def test_request_plan_stays_under_the_limit(self):
        start, end = pd.Timestamp("2020-01-01", tz="UTC"), pd.Timestamp("2021-01-01", tz="UTC")
        self.assertEqual(chirps.request_plan(1, start, end), [(0, 1, start, end)])
        plan = chirps.request_plan(5000, start, end)
        for first, last, _, _ in plan:
            self.assertLessEqual((last - first) * 366 * (chirps.HEADER_COLUMNS + 1), chirps.MAX_VALUES)
        self.assertEqual(sum(last - first for first, last, _, _ in plan), 5000)

    def test_check_available_data_leaves_the_sea_out(self):
        coast = shapely.box(-53.65, -29.70, -53.45, -29.65)
        preview_settings = {"dataset": "chirps_sat", "start_year": 2020, "end_year": 2024, "grid_mode": "original",
                            "block_km": 10, "points": [], "variables": ["pcp"]}
        result = build_preview(preview_settings, coast, projection=PROJECTION, fetcher=FakeEarthEngine())
        self.assertEqual([station["station"] for station in result["stations"]], ["chirps_001", "chirps_002"])
        self.assertTrue(result["headline"].startswith("Found 2 CHIRPS 3.0 SAT station(s) for 2020-2024"))
        self.assertIn("1981-01-01", result["summary"])


if __name__ == "__main__":
    unittest.main()
