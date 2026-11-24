"""Offline OSM road index for road-side relay placement.

The index is produced by ``tools/build_road_index.py`` from the basemap
``streets`` layer.  Distances are measured from the estimated road *edge*
(centreline distance minus a per-kind half width) so that "도로 5 m 이내"
means a roadside position rather than the middle of the carriageway.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np


CLASS_VEHICLE = 1
CLASS_FOREST_TRACK = 2
CLASS_FARM_TRACK = 3
CLASS_NAMES = {
    CLASS_VEHICLE: "차량도로",
    CLASS_FOREST_TRACK: "임도",
    CLASS_FARM_TRACK: "농로",
}
KIND_NAMES = {
    "motorway": "고속도로",
    "trunk": "국도(간선)",
    "primary": "주간선도로",
    "secondary": "보조간선도로",
    "tertiary": "집산도로",
    "unclassified": "일반도로",
    "residential": "이면도로",
    "living_street": "생활도로",
    "service": "서비스도로",
    "track": "비포장·임도/농로",
}
# Estimated half carriageway width (m) per OSM kind.
HALF_WIDTH_M = {
    "motorway": 11.0,
    "trunk": 9.0,
    "primary": 7.0,
    "secondary": 6.0,
    "tertiary": 5.0,
    "unclassified": 3.0,
    "residential": 3.0,
    "living_street": 2.5,
    "service": 2.5,
    "track": 1.5,
}
# Relay placement distance tiers from the road edge, searched in this order.
ROAD_TIERS_M = (5.0, 10.0, 20.0, 30.0)
# Roadside offsets used to generate candidates inside each tier.
TIER_OFFSETS_M = (2.5, 7.5, 15.0, 25.0)
# Pieces longer than this are split so bucket searches stay exact.
_PIECE_MAX_M = 50.0
_FINE_CELL_M = 200.0
_COARSE_CELL_M = 1_000.0
NO_ROAD_DISTANCE_M = 9_999.0


def road_tier(edge_distance_m: np.ndarray) -> np.ndarray:
    """Return 1..4 for the 5/10/20/30 m tiers and 0 when farther than 30 m."""
    distances = np.asarray(edge_distance_m, dtype=float)
    tiers = np.zeros(distances.shape, dtype=np.int8)
    for index, limit in reversed(list(enumerate(ROAD_TIERS_M, 1))):
        tiers[distances <= limit] = index
    return tiers


@dataclass
class RoadInfo:
    edge_distance_m: np.ndarray
    centre_distance_m: np.ndarray
    road_class: np.ndarray  # 0 when no road was found within the search limit
    kind: np.ndarray  # object array of OSM kinds ('' when none)

    @property
    def tier(self) -> np.ndarray:
        tiers = road_tier(self.edge_distance_m)
        tiers[self.road_class == 0] = 0
        return tiers

    def describe(self, index: int) -> dict[str, object]:
        road_class = int(self.road_class[index])
        if road_class == 0:
            return {
                "edge_distance_m": None,
                "tier_m": None,
                "class": None,
                "class_name": "1 km 내 도로 없음",
                "kind": None,
                "kind_name": None,
            }
        tier = int(self.tier[index])
        kind = str(self.kind[index])
        return {
            "edge_distance_m": round(float(self.edge_distance_m[index]), 1),
            "tier_m": ROAD_TIERS_M[tier - 1] if tier else None,
            "class": road_class,
            "class_name": CLASS_NAMES[road_class],
            "kind": kind,
            "kind_name": KIND_NAMES.get(kind, kind),
        }


class RoadSegments:
    """Road pieces inside one analysis window with bucket indices."""

    def __init__(
        self,
        ax: np.ndarray,
        ay: np.ndarray,
        bx: np.ndarray,
        by: np.ndarray,
        road_class: np.ndarray,
        kind: np.ndarray,
    ) -> None:
        # Split long segments into short pieces.
        lengths = np.hypot(bx - ax, by - ay)
        parts = np.maximum(1, np.ceil(lengths / _PIECE_MAX_M).astype(int))
        repeat = np.repeat(np.arange(len(ax)), parts)
        offsets = np.arange(len(repeat)) - np.repeat(np.cumsum(parts) - parts, parts)
        t0 = offsets / parts[repeat]
        t1 = (offsets + 1) / parts[repeat]
        dx = (bx - ax)[repeat]
        dy = (by - ay)[repeat]
        self.ax = ax[repeat] + dx * t0
        self.ay = ay[repeat] + dy * t0
        self.bx = ax[repeat] + dx * t1
        self.by = ay[repeat] + dy * t1
        self.road_class = road_class[repeat].astype(np.int8)
        self.kind = kind[repeat]
        self.half_width = np.asarray(
            [HALF_WIDTH_M.get(str(item), 3.0) for item in self.kind], dtype=float
        ) if len(self.kind) else np.zeros(0, dtype=float)
        self._buckets = {
            size: self._bucket(size) for size in (_FINE_CELL_M, _COARSE_CELL_M)
        }

    def __len__(self) -> int:
        return len(self.ax)

    def _bucket(self, size: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        mx = (self.ax + self.bx) * 0.5
        my = (self.ay + self.by) * 0.5
        keys = _cell_keys(np.floor(mx / size), np.floor(my / size))
        order = np.argsort(keys, kind="stable")
        sorted_keys = keys[order]
        unique, starts = np.unique(sorted_keys, return_index=True)
        # A window with no roads (deep mountains) has no buckets at all.
        ends = np.append(starts[1:], len(sorted_keys)) if len(starts) else starts
        return unique, np.stack((starts, ends), axis=1).reshape(-1, 2), order

    def _pieces_near(self, size: float, cx: int, cy: int) -> np.ndarray:
        unique, ranges, order = self._buckets[size]
        found = []
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                key = _cell_keys(np.asarray(cx + ox), np.asarray(cy + oy))
                position = np.searchsorted(unique, key)
                if position < len(unique) and unique[position] == key:
                    start, end = ranges[position]
                    found.append(order[start:end])
        if not found:
            return np.zeros(0, dtype=int)
        return np.concatenate(found)

    def nearest(
        self, xs: np.ndarray | list[float], ys: np.ndarray | list[float]
    ) -> RoadInfo:
        """Nearest road edge for each point.

        Exact within 150 m (fine buckets); within about 1 km the coarse pass
        is exact as well.  Points with no road inside 1 km get class 0.
        """
        xs = np.asarray(xs, dtype=float).reshape(-1)
        ys = np.asarray(ys, dtype=float).reshape(-1)
        edge = np.full(len(xs), NO_ROAD_DISTANCE_M)
        centre = np.full(len(xs), NO_ROAD_DISTANCE_M)
        best = np.full(len(xs), -1, dtype=int)
        if len(self) and len(xs):
            remaining = np.arange(len(xs))
            for size, exact_limit in ((_FINE_CELL_M, _FINE_CELL_M - _PIECE_MAX_M), (_COARSE_CELL_M, _COARSE_CELL_M)):
                if len(remaining) == 0:
                    break
                cells_x = np.floor(xs[remaining] / size).astype(np.int64)
                cells_y = np.floor(ys[remaining] / size).astype(np.int64)
                keys = _cell_keys(cells_x, cells_y)
                order = np.argsort(keys, kind="stable")
                unique, starts = np.unique(keys[order], return_index=True)
                ends = np.append(starts[1:], len(order))
                for start, end in zip(starts, ends):
                    members = remaining[order[start:end]]
                    pieces = self._pieces_near(size, int(cells_x[order[start]]), int(cells_y[order[start]]))
                    if len(pieces) == 0:
                        continue
                    distances = _point_segment_matrix(
                        xs[members], ys[members],
                        self.ax[pieces], self.ay[pieces], self.bx[pieces], self.by[pieces],
                    )
                    edge_matrix = np.maximum(0.0, distances - self.half_width[pieces][None, :])
                    pick = np.argmin(edge_matrix, axis=1)
                    rows = np.arange(len(members))
                    edge[members] = edge_matrix[rows, pick]
                    centre[members] = distances[rows, pick]
                    best[members] = pieces[pick]
                still = centre[remaining] > exact_limit
                remaining = remaining[still]
                # Unresolved points of the fine pass are recomputed coarsely.
                best[remaining] = -1
                edge[remaining] = NO_ROAD_DISTANCE_M
                centre[remaining] = NO_ROAD_DISTANCE_M
            found = best >= 0
            # Coarse search is only trusted up to the coarse cell size.
            found &= centre <= _COARSE_CELL_M
            best[~found] = -1
            edge[~found] = NO_ROAD_DISTANCE_M
            centre[~found] = NO_ROAD_DISTANCE_M
        road_class = np.zeros(len(xs), dtype=np.int8)
        kind = np.full(len(xs), "", dtype=object)
        has = best >= 0
        road_class[has] = self.road_class[best[has]]
        kind[has] = self.kind[best[has]]
        return RoadInfo(edge, centre, road_class, kind)

    def roadside_candidates(
        self,
        spacing_m: float,
        maximum_per_tier: int,
        keep: callable,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Generate roadside points at the tier offsets.

        Stations are placed every ``spacing_m`` along the road; ``keep(x, y)``
        filters stations (e.g. corridor/DEM checks).  Stations are thinned on a
        growing grid, keeping the highest road class per cell, until each tier
        holds at most ``maximum_per_tier`` points.  Returns x, y and the
        intended tier (1..4) of every candidate.
        """
        empty = (np.zeros(0), np.zeros(0), np.zeros(0, dtype=np.int8))
        if len(self) == 0:
            return empty
        lengths = np.hypot(self.bx - self.ax, self.by - self.ay)
        valid = lengths > 0.0
        cumulative = np.cumsum(np.where(valid, lengths, 0.0))
        total = float(cumulative[-1]) if len(cumulative) else 0.0
        if total <= 0.0:
            return empty
        positions = np.arange(spacing_m * 0.5, total, spacing_m)
        pieces = np.searchsorted(cumulative, positions, side="right")
        pieces = np.clip(pieces, 0, len(self) - 1)
        before = cumulative[pieces] - lengths[pieces]
        t = np.clip((positions - before) / np.maximum(lengths[pieces], 1e-9), 0.0, 1.0)
        ux = (self.bx - self.ax)[pieces] / np.maximum(lengths[pieces], 1e-9)
        uy = (self.by - self.ay)[pieces] / np.maximum(lengths[pieces], 1e-9)
        sx = self.ax[pieces] + (self.bx - self.ax)[pieces] * t
        sy = self.ay[pieces] + (self.by - self.ay)[pieces] * t
        mask = keep(sx, sy)
        pieces, sx, sy, ux, uy = pieces[mask], sx[mask], sy[mask], ux[mask], uy[mask]
        if len(pieces) == 0:
            return empty
        road_class = self.road_class[pieces]
        cell = max(spacing_m, 90.0)
        while True:
            keys = _cell_keys(np.floor(sx / cell), np.floor(sy / cell))
            order = np.lexsort((road_class, keys))
            _, first = np.unique(keys[order], return_index=True)
            chosen = np.sort(order[first])
            if len(chosen) <= maximum_per_tier:
                break
            cell *= 1.5
        pieces, sx, sy, ux, uy = pieces[chosen], sx[chosen], sy[chosen], ux[chosen], uy[chosen]
        side = np.where(np.arange(len(pieces)) % 2 == 0, 1.0, -1.0)
        nx, ny = -uy * side, ux * side
        half = self.half_width[pieces]
        out_x, out_y, out_tier = [], [], []
        for tier, offset in enumerate(TIER_OFFSETS_M, 1):
            out_x.append(sx + nx * (half + offset))
            out_y.append(sy + ny * (half + offset))
            out_tier.append(np.full(len(pieces), tier, dtype=np.int8))
        return np.concatenate(out_x), np.concatenate(out_y), np.concatenate(out_tier)


class RoadNetwork:
    """Nationwide road index loaded once per process."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        with np.load(self.path, allow_pickle=False) as data:
            self.vx = data["vx"]
            self.vy = data["vy"]
            self.line_start = data["line_start"]
            self.line_kind = data["line_kind"]
            self.line_class = data["line_class"]
            self.kinds = np.asarray([str(item) for item in data["kinds"]], dtype=object)
            self.cell_size = float(data["cell_size_m"])
            self.cell_origin = data["cell_origin"].astype(float)
            self.cell_shape = tuple(int(item) for item in data["cell_shape"])
            self.cell_start = data["cell_start"]
            self.max_line_extent = float(data["max_line_extent_m"])
        # Map every vertex to its line once; segments never cross lines.
        counts = np.diff(self.line_start)
        self._vertex_line = np.repeat(np.arange(len(counts), dtype=np.int32), counts)

    def segments(self, left: float, bottom: float, right: float, top: float) -> RoadSegments:
        pad = self.max_line_extent + self.cell_size
        col0 = int(np.floor((left - pad - self.cell_origin[0]) / self.cell_size))
        col1 = int(np.floor((right + pad - self.cell_origin[0]) / self.cell_size))
        row0 = int(np.floor((bottom - pad - self.cell_origin[1]) / self.cell_size))
        row1 = int(np.floor((top + pad - self.cell_origin[1]) / self.cell_size))
        rows, cols = self.cell_shape
        col0, col1 = max(0, col0), min(cols - 1, col1)
        row0, row1 = max(0, row0), min(rows - 1, row1)
        vertex_ranges = []
        if col0 <= col1 and row0 <= row1:
            for row in range(row0, row1 + 1):
                first = row * cols + col0
                last = row * cols + col1
                line_a, line_b = int(self.cell_start[first]), int(self.cell_start[last + 1])
                if line_b > line_a:
                    vertex_ranges.append((int(self.line_start[line_a]), int(self.line_start[line_b])))
        if not vertex_ranges:
            empty = np.zeros(0)
            return RoadSegments(empty, empty, empty, empty, np.zeros(0, dtype=np.int8), np.zeros(0, dtype=object))
        index = np.concatenate([np.arange(a, b - 1) for a, b in vertex_ranges])
        same_line = self._vertex_line[index] == self._vertex_line[index + 1]
        index = index[same_line]
        ax = self.vx[index] / 10.0
        ay = self.vy[index] / 10.0
        bx = self.vx[index + 1] / 10.0
        by = self.vy[index + 1] / 10.0
        inside = (
            (np.maximum(ax, bx) >= left)
            & (np.minimum(ax, bx) <= right)
            & (np.maximum(ay, by) >= bottom)
            & (np.minimum(ay, by) <= top)
        )
        index, ax, ay, bx, by = index[inside], ax[inside], ay[inside], bx[inside], by[inside]
        line = self._vertex_line[index]
        return RoadSegments(
            ax, ay, bx, by, self.line_class[line], self.kinds[self.line_kind[line]]
        )


def _cell_keys(cx: np.ndarray, cy: np.ndarray) -> np.ndarray:
    return (np.asarray(cx, dtype=np.int64) << 32) + (np.asarray(cy, dtype=np.int64) & 0xFFFFFFFF)


def _point_segment_matrix(
    xs: np.ndarray, ys: np.ndarray, ax: np.ndarray, ay: np.ndarray, bx: np.ndarray, by: np.ndarray
) -> np.ndarray:
    dx = (bx - ax)[None, :]
    dy = (by - ay)[None, :]
    denom = dx * dx + dy * dy
    px = xs[:, None] - ax[None, :]
    py = ys[:, None] - ay[None, :]
    t = np.where(denom > 0.0, (px * dx + py * dy) / np.where(denom > 0.0, denom, 1.0), 0.0)
    t = np.clip(t, 0.0, 1.0)
    return np.hypot(px - t * dx, py - t * dy)
