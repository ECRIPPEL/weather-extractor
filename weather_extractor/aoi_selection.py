"""Areas of interest from the features of tab 1: the polygon union, and names for points and polygons.

A layer may hold several polygons (several areas of interest); with 'Use only polygons
selected on the map', only the selected ones are used. Point modes of the Gridded Data tab
(coordinates of interest, polygon centroids) and the per-polygon ET series name each point
or polygon after an attribute (name, id, code...) or, without one, point_1, polygon_1...
"""

import shapely

from .usgs_catalog import site_stem


# Attributes that name a feature, in order of preference (compared without case).
NAME_FIELDS = ("name", "nome", "id", "code", "codigo", "station", "site", "subbasin", "basin")


def union_polygon_features(features, selected_ids=None):
    """Return the polygon union, optionally restricted to selected feature IDs."""
    selected_ids = set(selected_ids) if selected_ids is not None else None
    polygons = [
        geometry
        for feature_id, geometry in features
        if selected_ids is None or feature_id in selected_ids
    ]
    if not polygons:
        if selected_ids is not None:
            raise ValueError("The selected polygon features contain no usable area.")
        raise ValueError("The AOI layer contains no polygon geometry.")

    geometry = shapely.union_all(polygons)
    if geometry.is_empty:
        raise ValueError("The AOI geometry is empty.")
    if not geometry.is_valid:
        geometry = shapely.make_valid(geometry)
    if geometry.geom_type == "GeometryCollection":
        geometry = shapely.union_all(
            [part for part in geometry.geoms if part.geom_type in ("Polygon", "MultiPolygon")]
        )
    if geometry.is_empty or geometry.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("The AOI must contain polygon geometry.")
    return geometry


def name_field(field_names):
    """The attribute that names each feature, or None."""
    lower = {name.lower(): name for name in field_names}
    return next((lower[key] for key in NAME_FIELDS if key in lower), None)


def unique_names(names, prefix):
    """One distinct name per feature: its attribute value, else prefix_<number>.

    Names are compared by their file-name stem, so 'Rio A' and 'rio_a' do not share files.
    """
    result, used = [], set()
    for number, name in enumerate(names, start=1):
        text = "" if name is None else str(name).strip()
        if not site_stem(text):
            text = f"{prefix}_{number}"
        candidate, copy = text, 1
        while site_stem(candidate) in used:
            copy += 1
            candidate = f"{text}_{copy}"
        used.add(site_stem(candidate))
        result.append(candidate)
    return result


def point_records(named_geometries):
    """Station points (site_id, lon, lat) of named point geometries; each part of a multipoint counts."""
    records = []
    for name, geometry in named_geometries:
        parts = list(getattr(geometry, "geoms", [geometry]))
        for index, part in enumerate(parts, start=1):
            site_id = name if len(parts) == 1 else f"{name}_{index}"
            records.append({"site_id": site_id, "name": site_id, "lon": float(part.x), "lat": float(part.y)})
    return records


def centroid_records(named_polygons):
    """Station points (site_id, lon, lat) at the centroid of each named polygon."""
    return [
        {"site_id": name, "name": name, "lon": float(polygon.centroid.x), "lat": float(polygon.centroid.y)}
        for name, polygon in named_polygons
    ]
