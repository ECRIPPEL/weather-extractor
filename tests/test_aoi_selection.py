"""Areas of interest from tab 1: polygon union, selected polygons, and names of points and polygons."""

import unittest

import shapely

from weather_extractor.aoi_selection import (
    centroid_records,
    name_field,
    point_records,
    union_polygon_features,
    unique_names,
)


class AOISelectionTests(unittest.TestCase):
    def setUp(self):
        self.features = [
            (10, shapely.box(-100, 30, -99, 31)),
            (20, shapely.box(-98, 30, -97, 31)),
        ]

    def test_default_union_keeps_every_polygon_feature(self):
        geometry = union_polygon_features(self.features)
        self.assertEqual(geometry.geom_type, "MultiPolygon")
        self.assertEqual(geometry.bounds, (-100.0, 30.0, -97.0, 31.0))

    def test_selection_includes_only_chosen_polygons(self):
        geometry = union_polygon_features(self.features, {20})
        self.assertEqual(geometry.geom_type, "Polygon")
        self.assertEqual(geometry.bounds, (-98.0, 30.0, -97.0, 31.0))

    def test_stale_selection_is_reported(self):
        with self.assertRaisesRegex(ValueError, "selected polygon features"):
            union_polygon_features(self.features, {99})


class NameTests(unittest.TestCase):
    def test_name_field_prefers_name_then_id(self):
        self.assertEqual(name_field(["fid", "Area", "NOME", "ID"]), "NOME")
        self.assertEqual(name_field(["fid", "Id"]), "Id")
        self.assertIsNone(name_field(["fid", "area_km2"]))

    def test_unique_names_fill_blanks_and_repeats(self):
        names = unique_names(["Rio A", None, "rio_a", "", "---", "Rio A"], "polygon")
        self.assertEqual(names, ["Rio A", "polygon_2", "rio_a_2", "polygon_4", "polygon_5", "Rio A_3"])

    def test_points_and_centroids(self):
        points = point_records([("P1", shapely.Point(-53.8, -29.7)),
                                ("pair", shapely.MultiPoint([(-53.0, -29.0), (-52.0, -28.0)]))])
        self.assertEqual([p["site_id"] for p in points], ["P1", "pair_1", "pair_2"])
        self.assertEqual((points[0]["lon"], points[0]["lat"]), (-53.8, -29.7))
        centroids = centroid_records([("basin", shapely.box(-54, -30, -52, -28))])
        self.assertEqual((centroids[0]["site_id"], centroids[0]["lon"], centroids[0]["lat"]), ("basin", -53.0, -29.0))


if __name__ == "__main__":
    unittest.main()
