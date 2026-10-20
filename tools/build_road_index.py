"""Build the offline road index used by the "도로 인근 우선안" plan.

Run with the QGIS bundled Python (GDAL bindings with the PMTiles driver)::

    tools\\qgis_python.cmd tools\\build_road_index.py data\\south-korea.pmtiles data\\south_korea_roads_epsg5179.npz

Source: the OSM Shortbread ``streets`` and ``land`` layers of the offline
basemap at zoom 14.  Output arrays (all EPSG:5179):

- ``vx``/``vy``: int32 vertex coordinates in decimetres
- ``line_start``: int64 vertex offsets, ``len = line_count + 1``
- ``line_kind``: uint8 index into ``kinds``
- ``line_class``: uint8 road class (1 차량도로, 2 임도, 3 농로)
- ``cell_size_m``/``cell_origin``/``cell_shape``/``cell_start``: lines are sorted
  by the grid cell of their first vertex so a bounding-box query only touches
  neighbouring cells.

Tunnels, rail and non-vehicle ways (path, footway, cycleway, steps, ...) are
excluded.  ``track`` ways are classified as 임도 when most of their vertices lie
in OSM forest/wood polygons and as 농로 otherwise.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()

KINDS = (
    "motorway",
    "trunk",
    "primary",
    "secondary",
    "tertiary",
    "unclassified",
    "residential",
    "living_street",
    "service",
    "track",
)
VEHICLE_KINDS = set(KINDS) - {"track"}
CLASS_VEHICLE, CLASS_FOREST_TRACK, CLASS_FARM_TRACK = 1, 2, 3
FOREST_PIXEL_M = 60.0  # in EPSG:3857 units (about 48 m on the ground in Korea)
CELL_SIZE_M = 5_000.0


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def open_basemap(path: str) -> gdal.Dataset:
    return gdal.OpenEx(path, gdal.OF_VECTOR, open_options=["ZOOM_LEVEL=14", "CLIP=YES"])


def rasterize_forest(path: str) -> tuple[np.ndarray, tuple[float, float, float]]:
    """Rasterize forest/wood polygons in the native EPSG:3857 tile space."""
    src = open_basemap(path)
    left, right, bottom, top = src.GetLayerByName("land").GetExtent()
    width = int(np.ceil((right - left) / FOREST_PIXEL_M))
    height = int(np.ceil((top - bottom) / FOREST_PIXEL_M))
    log(f"forest raster {width}x{height}")
    target = gdal.GetDriverByName("MEM").Create("", width, height, 1, gdal.GDT_Byte)
    target.SetGeoTransform((left, FOREST_PIXEL_M, 0.0, top, 0.0, -FOREST_PIXEL_M))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    target.SetProjection(srs.ExportToWkt())
    gdal.Rasterize(
        target,
        src,
        layers=["land"],
        where="json LIKE '%\"kind\":\"forest\"%' OR json LIKE '%\"kind\":\"wood\"%'",
        burnValues=[1],
    )
    forest = target.GetRasterBand(1).ReadAsArray().astype(bool)
    log(f"forest cells {int(forest.sum()):,} / {forest.size:,}")
    return forest, (left, top, FOREST_PIXEL_M)


def forest_fraction(
    xs: np.ndarray, ys: np.ndarray, forest: np.ndarray, origin: tuple[float, float, float]
) -> float:
    left, top, size = origin
    cols = np.clip(((xs - left) / size).astype(int), 0, forest.shape[1] - 1)
    rows = np.clip(((top - ys) / size).astype(int), 0, forest.shape[0] - 1)
    return float(np.mean(forest[rows, cols]))


def iter_parts(geometry: ogr.Geometry):
    name = geometry.GetGeometryName()
    if name == "LINESTRING":
        yield geometry
    elif name == "MULTILINESTRING":
        for index in range(geometry.GetGeometryCount()):
            yield geometry.GetGeometryRef(index)


def main(basemap: str, output: str) -> None:
    forest, forest_origin = rasterize_forest(basemap)
    src = open_basemap(basemap)
    layer = src.GetLayerByName("streets")
    total = layer.GetFeatureCount()
    log(f"streets features {total:,}")
    kind_index = {kind: index for index, kind in enumerate(KINDS)}
    xs_parts: list[np.ndarray] = []
    ys_parts: list[np.ndarray] = []
    kinds: list[int] = []
    classes: list[int] = []
    skipped = 0
    for number, feature in enumerate(layer, 1):
        if number % 250_000 == 0:
            log(f"  {number:,}/{total:,} kept {len(kinds):,}")
        attributes = json.loads(feature.GetField("json") or "{}")
        kind = attributes.get("kind")
        if kind not in kind_index or attributes.get("tunnel") or attributes.get("rail"):
            skipped += 1
            continue
        geometry = feature.GetGeometryRef()
        if geometry is None:
            continue
        for part in iter_parts(geometry):
            points = np.asarray(part.GetPoints(), dtype=float)
            if len(points) < 2:
                continue
            if kind == "track":
                fraction = forest_fraction(points[:, 0], points[:, 1], forest, forest_origin)
                road_class = CLASS_FOREST_TRACK if fraction >= 0.5 else CLASS_FARM_TRACK
            else:
                road_class = CLASS_VEHICLE
            xs_parts.append(points[:, 0])
            ys_parts.append(points[:, 1])
            kinds.append(kind_index[kind])
            classes.append(road_class)
    log(f"kept lines {len(kinds):,}, skipped features {skipped:,}")

    lengths = np.fromiter((len(part) for part in xs_parts), dtype=np.int64, count=len(xs_parts))
    merc_x = np.concatenate(xs_parts)
    merc_y = np.concatenate(ys_parts)
    del xs_parts, ys_parts
    source = osr.SpatialReference()
    source.ImportFromEPSG(3857)
    target = osr.SpatialReference()
    target.ImportFromEPSG(5179)
    source.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    target.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transform = osr.CoordinateTransformation(source, target)
    log(f"reprojecting {len(merc_x):,} vertices")
    projected = np.empty((len(merc_x), 2), dtype=float)
    chunk = 2_000_000
    for start in range(0, len(merc_x), chunk):
        stop = min(len(merc_x), start + chunk)
        result = transform.TransformPoints(
            np.column_stack((merc_x[start:stop], merc_y[start:stop]))
        )
        projected[start:stop] = np.asarray(result, dtype=float)[:, :2]
    vx = np.round(projected[:, 0] * 10.0).astype(np.int32)
    vy = np.round(projected[:, 1] * 10.0).astype(np.int32)
    line_start = np.concatenate(([0], np.cumsum(lengths)))
    line_kind = np.asarray(kinds, dtype=np.uint8)
    line_class = np.asarray(classes, dtype=np.uint8)

    # Sort lines by the grid cell of their first vertex.
    first_x = vx[line_start[:-1]] / 10.0
    first_y = vy[line_start[:-1]] / 10.0
    origin_x = float(np.floor(first_x.min() / CELL_SIZE_M) * CELL_SIZE_M)
    origin_y = float(np.floor(first_y.min() / CELL_SIZE_M) * CELL_SIZE_M)
    cell_col = ((first_x - origin_x) // CELL_SIZE_M).astype(np.int64)
    cell_row = ((first_y - origin_y) // CELL_SIZE_M).astype(np.int64)
    shape = (int(cell_row.max()) + 1, int(cell_col.max()) + 1)
    cell_id = cell_row * shape[1] + cell_col
    order = np.argsort(cell_id, kind="stable")
    sorted_lengths = lengths[order]
    vertex_order = np.concatenate(
        [np.arange(line_start[index], line_start[index + 1]) for index in order]
    )
    vx = vx[vertex_order]
    vy = vy[vertex_order]
    line_start = np.concatenate(([0], np.cumsum(sorted_lengths)))
    line_kind = line_kind[order]
    line_class = line_class[order]
    cell_start = np.searchsorted(
        cell_id[order], np.arange(shape[0] * shape[1] + 1), side="left"
    ).astype(np.int64)

    # Longest line extent: callers pad their query box by this much because a
    # line is indexed only by its first vertex.
    seg_x = vx / 10.0
    seg_y = vy / 10.0
    max_extent = 0.0
    starts, stops = line_start[:-1], line_start[1:]
    for chunk_start in range(0, len(starts), 200_000):
        chunk_stops = stops[chunk_start : chunk_start + 200_000]
        chunk_starts = starts[chunk_start : chunk_start + 200_000]
        firsts_x = np.repeat(seg_x[chunk_starts], chunk_stops - chunk_starts)
        firsts_y = np.repeat(seg_y[chunk_starts], chunk_stops - chunk_starts)
        span = slice(int(chunk_starts[0]), int(chunk_stops[-1]))
        reach = np.hypot(seg_x[span] - firsts_x, seg_y[span] - firsts_y)
        max_extent = max(max_extent, float(reach.max()))
    log(f"max line extent from first vertex {max_extent:.0f} m")

    counts = np.bincount(line_class, minlength=4)
    log(
        "lines by class: 차량도로 {:,}, 임도 {:,}, 농로 {:,}".format(
            int(counts[1]), int(counts[2]), int(counts[3])
        )
    )
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        output,
        vx=vx,
        vy=vy,
        line_start=line_start,
        line_kind=line_kind,
        line_class=line_class,
        kinds=np.asarray(KINDS),
        cell_size_m=np.float64(CELL_SIZE_M),
        cell_origin=np.asarray([origin_x, origin_y], dtype=float),
        cell_shape=np.asarray(shape, dtype=np.int64),
        cell_start=cell_start,
        max_line_extent_m=np.float64(max_extent),
        crs=np.asarray("EPSG:5179"),
        source=np.asarray("OSM Shortbread streets/land z14 from south-korea.pmtiles"),
    )
    log(f"wrote {output} ({Path(output).stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: build_road_index.py <south-korea.pmtiles> <output.npz>")
    main(sys.argv[1], sys.argv[2])
