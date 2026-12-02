"""Read-only access to the canonical DEM and heuristic DSM proxy."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil, floor
from pathlib import Path
import re
from typing import Iterable

import mgrs
import numpy as np
import rasterio
from affine import Affine
from pyproj import Transformer
from rasterio.windows import Window

from .models import GeoPoint, ProjectedPoint

# zone, latitude band, 100 km square letters, 0~10 digits (pairs).
MGRS_PATTERN = re.compile(r"(\d{1,2})([C-HJ-NP-X])([A-HJ-NP-Z]{2})(\d{0,10})")
MGRS_FORMAT_ERROR = "MGRS 좌표 형식이 올바르지 않습니다. 예: 52SDG2773293518"

# 90 m DEM/DSM registration fix (east, north metres), applied to the grid
# transform only; the data files are unchanged.  Against SRTM 1" and
# Copernicus GLO-30 (27 windows, 3 regions) both rasters sit ~64 m south-east
# of the true terrain (best fit east -35~-45, north +45~+50; the DSM shows the
# same offset).  Each value belongs to its cell's upper-left grid point, so
# the exact correction is half a cell: west 45 m, north 45 m.
# Evidence: 실기동실험/지형_30m_비교/결과_요약.md §4-5, 실기동실험/보정_2차_DEM위치/.
DEM_REGISTRATION_SHIFT_M = (-45.0, 45.0)
from .roads import RoadNetwork, RoadSegments


@dataclass
class TerrainWindow:
    dem: np.ndarray
    dsm: np.ndarray
    transform: object
    nodata: float
    row_offset: int
    col_offset: int
    road_network: RoadNetwork | None = None
    _road_segments: RoadSegments | None = field(default=None, repr=False)

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """Projected (left, bottom, right, top) of the loaded window."""
        rows, cols = self.dem.shape
        left, top = self.transform * (self.col_offset, self.row_offset)
        right, bottom = self.transform * (self.col_offset + cols, self.row_offset + rows)
        return min(left, right), min(bottom, top), max(left, right), max(bottom, top)

    def roads(self) -> RoadSegments | None:
        """Road pieces of this window, loaded on first use."""
        if self.road_network is None:
            return None
        if self._road_segments is None:
            self._road_segments = self.road_network.segments(*self.bounds)
        return self._road_segments

    def sample_xy(
        self, xs: np.ndarray | list[float], ys: np.ndarray | list[float]
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        xs_arr = np.asarray(xs, dtype=float)
        ys_arr = np.asarray(ys, dtype=float)
        inv = ~self.transform
        cols_global, rows_global = inv * (xs_arr, ys_arr)
        rows = np.floor(rows_global).astype(int) - self.row_offset
        cols = np.floor(cols_global).astype(int) - self.col_offset
        inside = (
            (rows >= 0)
            & (rows < self.dem.shape[0])
            & (cols >= 0)
            & (cols < self.dem.shape[1])
        )
        dem_values = np.full(xs_arr.shape, np.nan, dtype=float)
        dsm_values = np.full(xs_arr.shape, np.nan, dtype=float)
        if np.any(inside):
            dem_values[inside] = self.dem[rows[inside], cols[inside]]
            dsm_values[inside] = self.dsm[rows[inside], cols[inside]]
        valid = inside & np.isfinite(dem_values) & np.isfinite(dsm_values)
        valid &= dem_values != self.nodata
        valid &= dsm_values != self.nodata
        dsm_values[valid] = np.maximum(dsm_values[valid], dem_values[valid])
        dem_values[~valid] = np.nan
        dsm_values[~valid] = np.nan
        return dem_values, dsm_values, valid

    def profile(
        self,
        start: ProjectedPoint,
        end: ProjectedPoint,
        spacing_m: float,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        distance = float(np.hypot(end.x - start.x, end.y - start.y))
        count = max(2, int(ceil(distance / spacing_m)) + 1)
        fractions = np.linspace(0.0, 1.0, count)
        xs = start.x + (end.x - start.x) * fractions
        ys = start.y + (end.y - start.y) * fractions
        dem, dsm, valid = self.sample_xy(xs, ys)
        return fractions * distance, dem, dsm, xs, ys


class TerrainData:
    """Owns raster handles and coordinate transformations for one process."""

    def __init__(
        self,
        dem_path: Path,
        dsm_path: Path,
        roads_path: Path | None = None,
        registration_shift_m: tuple[float, float] = DEM_REGISTRATION_SHIFT_M,
    ) -> None:
        self.dem_path = Path(dem_path)
        self.dsm_path = Path(dsm_path)
        self.roads = RoadNetwork(Path(roads_path)) if roads_path is not None else None
        self.dem = rasterio.open(self.dem_path)
        self.dsm = rasterio.open(self.dsm_path)
        if self.dem.crs != self.dsm.crs:
            raise ValueError("DEM과 DSM 좌표계가 일치하지 않습니다.")
        if self.dem.transform != self.dsm.transform or self.dem.shape != self.dsm.shape:
            raise ValueError("DEM과 DSM 격자가 일치하지 않습니다.")
        # Corrected grid used for every sample and window (see constant above).
        self.registration_shift_m = (float(registration_shift_m[0]), float(registration_shift_m[1]))
        self.transform = Affine.translation(*self.registration_shift_m) * self.dem.transform
        self.to_projected = Transformer.from_crs("EPSG:4326", self.dem.crs, always_xy=True)
        self.to_wgs84 = Transformer.from_crs(self.dem.crs, "EPSG:4326", always_xy=True)
        self.mgrs = mgrs.MGRS()

    def close(self) -> None:
        self.dem.close()
        self.dsm.close()

    def geo_to_projected(self, point: GeoPoint) -> ProjectedPoint:
        x, y = self.to_projected.transform(point.lon, point.lat)
        return ProjectedPoint(float(x), float(y))

    def projected_to_geo(self, point: ProjectedPoint) -> GeoPoint:
        lon, lat = self.to_wgs84.transform(point.x, point.y)
        return GeoPoint(float(lon), float(lat))

    def geo_to_mgrs(self, point: GeoPoint) -> str:
        value = self.mgrs.toMGRS(point.lat, point.lon, MGRSPrecision=5)
        return value.decode("ascii") if isinstance(value, bytes) else str(value)

    def mgrs_to_geo(self, value: str) -> GeoPoint:
        """MGRS to the centre of the named grid square.

        The library returns the square's south-west corner, which encodes back
        one metre short (32063 -> 32062).  Using the centre makes the
        coordinate the user typed round-trip unchanged.
        """
        normalized = "".join(str(value).upper().split())
        match = MGRS_PATTERN.fullmatch(normalized)
        if not match or len(match.group(4)) % 2:
            raise ValueError(MGRS_FORMAT_ERROR)
        try:
            zone, hemisphere, easting, northing = self.mgrs.MGRSToUTM(normalized)
        except Exception as exc:
            raise ValueError(MGRS_FORMAT_ERROR) from exc
        half = 10 ** (5 - len(match.group(4)) // 2) / 2.0
        if isinstance(hemisphere, bytes):
            hemisphere = hemisphere.decode("ascii")
        epsg = (32600 if str(hemisphere).upper().startswith("N") else 32700) + int(zone)
        transformer = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
        lon, lat = transformer.transform(easting + half, northing + half)
        return GeoPoint(float(lon), float(lat))

    def open_window(
        self, points: Iterable[ProjectedPoint], padding_m: float = 8_500.0
    ) -> TerrainWindow:
        pts = tuple(points)
        if not pts:
            raise ValueError("지형 창을 열 좌표가 없습니다.")
        xs = [p.x for p in pts]
        ys = [p.y for p in pts]
        left, right = min(xs) - padding_m, max(xs) + padding_m
        bottom, top = min(ys) - padding_m, max(ys) + padding_m
        inv = ~self.transform
        col0f, row1f = inv * (left, bottom)
        col1f, row0f = inv * (right, top)
        col0 = max(0, floor(min(col0f, col1f)))
        col1 = min(self.dem.width, ceil(max(col0f, col1f)))
        row0 = max(0, floor(min(row0f, row1f)))
        row1 = min(self.dem.height, ceil(max(row0f, row1f)))
        if col1 <= col0 or row1 <= row0:
            raise ValueError("입력 좌표가 DEM/DSM 범위 밖입니다.")
        window = Window(col0, row0, col1 - col0, row1 - row0)
        dem = self.dem.read(1, window=window)
        dsm = self.dsm.read(1, window=window)
        return TerrainWindow(
            dem=dem,
            dsm=dsm,
            transform=self.transform,
            nodata=float(self.dem.nodata if self.dem.nodata is not None else -9999.0),
            row_offset=row0,
            col_offset=col0,
            road_network=self.roads,
        )

    def public_metadata(self) -> dict[str, object]:
        width, height = self.dem.width, self.dem.height
        left, top = self.transform * (0, 0)
        right, bottom = self.transform * (width, height)
        return {
            "crs": str(self.dem.crs),
            "resolution_m": [abs(self.dem.res[0]), abs(self.dem.res[1])],
            "shape": [self.dem.width, self.dem.height],
            "nodata": self.dem.nodata,
            "bounds_projected": [min(left, right), min(bottom, top), max(left, right), max(bottom, top)],
            "registration_shift_m": list(self.registration_shift_m),
            "registration_note": "90 m DEM·DSM을 서 45 m·북 45 m(반 칸) 옮겨 사용 (SRTM·Copernicus 대조)",
            "dsm_policy": "heuristic_proxy_absolute_msl_clamped_to_dem",
            "roads": None if self.roads is None else "OSM streets (차량도로·임도·농로), 도로 가장자리 기준 거리",
        }
