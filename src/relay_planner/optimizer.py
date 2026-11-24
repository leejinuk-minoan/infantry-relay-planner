"""Greedy connected set-cover optimizer for fixed and instant relay placement."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Any, Iterable

import numpy as np

from .config import AppConfig
from .models import GeoPoint, ProjectedPoint, antenna_range
from .propagation import INFRASTRUCTURE_DSM_CLEARANCE_M, evaluate_link
from .roads import (
    CLASS_FARM_TRACK,
    CLASS_FOREST_TRACK,
    CLASS_VEHICLE,
    ROAD_TIERS_M,
    RoadInfo,
)
from .terrain import TerrainData, TerrainWindow


ROUTE_HEIGHT_AGL_M = 2.0
RELAY_HEIGHT_AGL_M = 5.0
SUCCESS_THRESHOLD = 0.80
WALKING_SPEED_M_S = 4_000.0 / 3_600.0
EXTENDED_LOS_SEARCH_FACTOR = 2.0
ROUTE_PHASE_WEIGHTS = {"front": 0.7, "middle": 1.0, "rear": 1.5}
RF_ROUTE_SAMPLE_LIMIT = 120
RF_CANDIDATE_SHORTLIST_LIMIT = 140
# The 450 m candidate grid can fall on a slope just below a summit, which then
# shadows half the circle.  Each grid candidate also contributes the highest
# DEM cell within this radius (just over half the grid spacing, so neighbouring
# search squares overlap and no summit between grid points is missed).
SUMMIT_SEARCH_RADIUS_M = 270.0
# 도로 인근 우선안: distance tiers (5/10/20/30 m from the road edge) are
# searched strictly in order; inside a tier the road class adds a bonus on the
# same scale as RF utility (10,000 = one newly connected route sample).
ROAD_CLASS_BONUS = {
    CLASS_VEHICLE: 40_000.0,
    CLASS_FOREST_TRACK: 20_000.0,
    CLASS_FARM_TRACK: 0.0,
}
ROAD_STATION_SPACING_M = 90.0
ROAD_CANDIDATES_PER_TIER = 2_500
ROAD_CORRIDOR_M = 8_000.0
# Beyond 30 m (fallback) every metre to the nearest road costs this much.
ROAD_FALLBACK_PENALTY_PER_M = 20.0
ROAD_FALLBACK_DISTANCE_CAP_M = 1_000.0
# RF-verified shortlist batches per road tier (140 candidates each).
ROAD_MAX_RF_BATCHES = 12


ROAD_POLICY = {
    "tiers_m": list(ROAD_TIERS_M),
    "class_priority": ["차량도로(고속도로~서비스도로)", "임도", "농로"],
    "distance_reference": "도로 가장자리(OSM 중심선 - 도로종류별 추정 반폭)",
    "fallback": "30 m 이내 후보로 연결 불가 시 도로거리 패널티를 적용해 30 m 밖에서 선정",
}


@dataclass
class RoadCandidates:
    """Candidate set of the 도로 인근 우선안 with road attributes."""

    x: np.ndarray
    y: np.ndarray
    dem: np.ndarray
    dsm: np.ndarray
    info: RoadInfo

    @property
    def tier(self) -> np.ndarray:
        return self.info.tier

    def tier_bonus(self) -> np.ndarray:
        bonus = np.zeros(len(self.x), dtype=float)
        for road_class, value in ROAD_CLASS_BONUS.items():
            bonus[self.info.road_class == road_class] = value
        return bonus

    def fallback_bonus(self) -> np.ndarray:
        distance = np.minimum(self.info.edge_distance_m, ROAD_FALLBACK_DISTANCE_CAP_M)
        return self.tier_bonus() - distance * ROAD_FALLBACK_PENALTY_PER_M


@dataclass
class Placement:
    relay_id: str
    antenna: str
    point: ProjectedPoint
    parent_kind: str
    parent_id: str
    parent_link: Any


def resample_polyline(
    points: Iterable[ProjectedPoint], spacing_m: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    pts = tuple(points)
    if len(pts) < 2:
        raise ValueError("기동로는 최소 2개 점이 필요합니다.")
    out_x: list[float] = [pts[0].x]
    out_y: list[float] = [pts[0].y]
    cumulative: list[float] = [0.0]
    travelled = 0.0
    for start, end in zip(pts, pts[1:]):
        length = float(np.hypot(end.x - start.x, end.y - start.y))
        if length <= 0.0:
            continue
        steps = max(1, int(ceil(length / spacing_m)))
        for index in range(1, steps + 1):
            fraction = index / steps
            x = start.x + (end.x - start.x) * fraction
            y = start.y + (end.y - start.y) * fraction
            segment_step = float(np.hypot(x - out_x[-1], y - out_y[-1]))
            travelled += segment_step
            out_x.append(x)
            out_y.append(y)
            cumulative.append(travelled)
    if len(out_x) < 2:
        raise ValueError("기동로 길이가 0입니다.")
    return np.asarray(out_x), np.asarray(out_y), np.asarray(cumulative)


def _route_phase_weights(
    unit_slices: list[dict[str, Any]], point_count: int
) -> np.ndarray:
    """Weight each unit route by its own cumulative-distance thirds."""
    weights = np.ones(point_count, dtype=float)
    for unit in unit_slices:
        start, end = int(unit["start"]), int(unit["end"])
        cumulative = np.asarray(unit["cumulative"], dtype=float)
        if end <= start or len(cumulative) != end - start:
            continue
        total = float(cumulative[-1])
        if total <= 0.0:
            weights[start:end] = ROUTE_PHASE_WEIGHTS["middle"]
            continue
        progress = cumulative / total
        weights[start:end] = np.where(
            progress < 1.0 / 3.0,
            ROUTE_PHASE_WEIGHTS["front"],
            np.where(
                progress < 2.0 / 3.0,
                ROUTE_PHASE_WEIGHTS["middle"],
                ROUTE_PHASE_WEIGHTS["rear"],
            ),
        )
    return weights


def _phase_connectivity_for_route(
    connected: np.ndarray, cumulative: np.ndarray
) -> dict[str, dict[str, float | int]]:
    """Summarize actual RF connectivity by distance-based route thirds."""
    cumulative = np.asarray(cumulative, dtype=float)
    if len(connected) == 0:
        progress = np.asarray([], dtype=float)
    elif len(cumulative) != len(connected) or float(cumulative[-1]) <= 0.0:
        progress = np.linspace(0.0, 1.0, len(connected))
    else:
        progress = cumulative / float(cumulative[-1])
    masks = {
        "front": progress < 1.0 / 3.0,
        "middle": (progress >= 1.0 / 3.0) & (progress < 2.0 / 3.0),
        "rear": progress >= 2.0 / 3.0,
    }
    result: dict[str, dict[str, float | int]] = {}
    for phase, mask in masks.items():
        count = int(np.count_nonzero(mask))
        connected_count = int(np.count_nonzero(connected[mask]))
        result[phase] = {
            "connected_points": connected_count,
            "analysis_points": count,
            "connected_percent": round(100.0 * connected_count / max(1, count), 1),
            "weight": ROUTE_PHASE_WEIGHTS[phase],
        }
    return result


def _point_segment_distance(
    xs: np.ndarray,
    ys: np.ndarray,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> np.ndarray:
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 0.0:
        return np.hypot(xs - ax, ys - ay)
    t = np.clip(((xs - ax) * dx + (ys - ay) * dy) / denom, 0.0, 1.0)
    return np.hypot(xs - (ax + t * dx), ys - (ay + t * dy))


def _candidate_points(
    terrain_window: TerrainWindow,
    command: ProjectedPoint,
    route_x: np.ndarray,
    route_y: np.ndarray,
    spacing_m: float,
    maximum: int = 4_500,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    route_points = np.column_stack((route_x, route_y))
    nearest_index = int(np.argmin((route_x - command.x) ** 2 + (route_y - command.y) ** 2))
    connector = np.array([[command.x, command.y], route_points[nearest_index]])
    polyline = np.vstack((connector, route_points[nearest_index + 1 :]))
    if len(polyline) < 2:
        polyline = np.vstack((connector, route_points))

    offsets = np.arange(-8_000.0, 8_000.0 + spacing_m, spacing_m)
    raw: list[tuple[float, float]] = []
    segments = list(zip(polyline, polyline[1:]))
    for (ax, ay), (bx, by) in segments:
        length = float(np.hypot(bx - ax, by - ay))
        if length <= 0.0:
            continue
        steps = max(1, int(ceil(length / spacing_m)))
        ux, uy = (bx - ax) / length, (by - ay) / length
        px, py = -uy, ux
        for step in range(steps + 1):
            t = min(1.0, step / steps)
            cx, cy = ax + (bx - ax) * t, ay + (by - ay) * t
            for offset in offsets:
                raw.append((cx + px * offset, cy + py * offset))
    if not raw:
        raw = [(command.x, command.y)]
    raw_arr = np.asarray(raw, dtype=float)
    inv = ~terrain_window.transform
    cols, rows = inv * (raw_arr[:, 0], raw_arr[:, 1])
    cols = np.floor(cols).astype(int)
    rows = np.floor(rows).astype(int)
    keys = np.column_stack((rows, cols))
    _, unique_indices = np.unique(keys, axis=0, return_index=True)
    rows = rows[unique_indices]
    cols = cols[unique_indices]
    xs, ys = terrain_window.transform * (cols + 0.5, rows + 0.5)
    xs = np.asarray(xs, dtype=float)
    ys = np.asarray(ys, dtype=float)
    dem, dsm, valid = terrain_window.sample_xy(xs, ys)
    xs, ys, dem, dsm = xs[valid], ys[valid], dem[valid], dsm[valid]
    if len(xs) > maximum:
        stride = int(ceil(len(xs) / maximum))
        keep = np.arange(0, len(xs), stride)[:maximum]
        xs, ys, dem, dsm = xs[keep], ys[keep], dem[keep], dsm[keep]
    return xs, ys, dem, dsm


def _local_summit_points(
    terrain_window: TerrainWindow,
    xs: np.ndarray,
    ys: np.ndarray,
    radius_m: float = SUMMIT_SEARCH_RADIUS_M,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Highest valid DEM cell around each point, deduplicated.

    Returns cell-centre coordinates with their DEM/DSM values, in the same
    layout as ``_candidate_points``.  Points whose whole search square is
    NoData are dropped.
    """
    if len(xs) == 0:
        empty = np.zeros(0, dtype=float)
        return empty, empty, empty, empty
    transform = terrain_window.transform
    cell = abs(float(transform.a))
    reach = max(1, int(round(radius_m / cell)))
    dem = np.asarray(terrain_window.dem, dtype=float)
    dem = np.where(np.isfinite(dem) & (dem != terrain_window.nodata), dem, -np.inf)
    rows_total, cols_total = dem.shape
    inv = ~transform
    cols_global, rows_global = inv * (np.asarray(xs, dtype=float), np.asarray(ys, dtype=float))
    rows = np.floor(rows_global).astype(int) - terrain_window.row_offset
    cols = np.floor(cols_global).astype(int) - terrain_window.col_offset
    found: set[tuple[int, int]] = set()
    for row, col in zip(rows, cols):
        r0, r1 = max(0, row - reach), min(rows_total, row + reach + 1)
        c0, c1 = max(0, col - reach), min(cols_total, col + reach + 1)
        if r0 >= r1 or c0 >= c1:
            continue
        block = dem[r0:r1, c0:c1]
        flat = int(np.argmax(block))
        if not np.isfinite(block.flat[flat]):
            continue
        br, bc = divmod(flat, block.shape[1])
        found.add((r0 + br, c0 + bc))
    if not found:
        empty = np.zeros(0, dtype=float)
        return empty, empty, empty, empty
    cells = np.asarray(sorted(found), dtype=float)
    out_x, out_y = transform * (
        cells[:, 1] + terrain_window.col_offset + 0.5,
        cells[:, 0] + terrain_window.row_offset + 0.5,
    )
    out_x = np.asarray(out_x, dtype=float)
    out_y = np.asarray(out_y, dtype=float)
    dem_v, dsm_v, valid = terrain_window.sample_xy(out_x, out_y)
    return out_x[valid], out_y[valid], dem_v[valid], dsm_v[valid]


def _coverage_counts(
    cand_x: np.ndarray,
    cand_y: np.ndarray,
    route_x: np.ndarray,
    route_y: np.ndarray,
    uncovered: np.ndarray,
    radius_m: float,
    route_weights: np.ndarray,
) -> np.ndarray:
    indices = np.flatnonzero(uncovered)
    if len(indices) == 0:
        return np.zeros(len(cand_x), dtype=float)
    counts = np.zeros(len(cand_x), dtype=float)
    selected_x = route_x[indices]
    selected_y = route_y[indices]
    selected_weights = route_weights[indices]
    for start in range(0, len(cand_x), 256):
        end = min(len(cand_x), start + 256)
        dx = cand_x[start:end, None] - selected_x[None, :]
        dy = cand_y[start:end, None] - selected_y[None, :]
        covered = dx * dx + dy * dy <= radius_m**2
        counts[start:end] = covered @ selected_weights
    return counts


def _sample_uncovered_indices(
    uncovered: np.ndarray, maximum: int = RF_ROUTE_SAMPLE_LIMIT
) -> np.ndarray:
    """Return a deterministic, route-wide sample of uncovered analysis points."""
    indices = np.flatnonzero(uncovered)
    if len(indices) <= maximum:
        return indices
    positions = np.linspace(0, len(indices) - 1, maximum)
    return indices[np.unique(np.rint(positions).astype(int))]


def _candidate_route_rf_utility(
    *,
    terrain_window: TerrainWindow,
    candidate_index: int,
    candidate_point: ProjectedPoint,
    route_x: np.ndarray,
    route_y: np.ndarray,
    route_indices: np.ndarray,
    route_weights: np.ndarray,
    antenna: str,
    config: AppConfig,
    link_cache: dict[tuple[int, int, str], Any],
) -> tuple[float, float, int]:
    """Score actual terrain-aware marginal route links for one candidate.

    The old optimizer counted points inside a nominal circle.  This function
    deliberately uses the same RF engine and endpoint heights as the final
    route analysis so that terrain-blocked points cannot inflate placement
    utility.
    """
    radius = antenna_range(antenna)
    connected_weight = 0.0
    margin_utility = 0.0
    connected_count = 0
    for route_index_value in route_indices:
        route_index = int(route_index_value)
        distance = float(
            np.hypot(
                route_x[route_index] - candidate_point.x,
                route_y[route_index] - candidate_point.y,
            )
        )
        if distance > radius * EXTENDED_LOS_SEARCH_FACTOR:
            continue
        cache_key = (candidate_index, route_index, antenna)
        link = link_cache.get(cache_key)
        if link is None:
            link = evaluate_link(
                terrain_window,
                ProjectedPoint(float(route_x[route_index]), float(route_y[route_index])),
                candidate_point,
                start_height_agl_m=ROUTE_HEIGHT_AGL_M,
                end_height_agl_m=RELAY_HEIGHT_AGL_M,
                nominal_range_m=radius,
                frequency_hz=config.frequency_hz,
                profile_spacing_m=config.profile_spacing_m,
                effective_earth_radius_m=config.effective_earth_radius_m,
                system_margin_db=config.system_margin_db,
                end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
            )
            link_cache[cache_key] = link
        if not link.connected:
            continue
        weight = float(route_weights[route_index])
        connected_weight += weight
        margin_utility += weight * float(
            np.clip(link.normalized_margin_db, 0.0, 12.0)
        )
        connected_count += 1
    return connected_weight, margin_utility, connected_count


def _choose_connected_candidate(
    *,
    terrain_window: TerrainWindow,
    cand_x: np.ndarray,
    cand_y: np.ndarray,
    cand_dem: np.ndarray,
    used: np.ndarray,
    route_x: np.ndarray,
    route_y: np.ndarray,
    uncovered: np.ndarray,
    antenna: str,
    network: list[tuple[str, str, ProjectedPoint, float]],
    config: AppConfig,
    elevation_weight: float,
    progress_weight: float,
    route_weights: np.ndarray,
    candidate_route_link_cache: dict[tuple[int, int, str], Any],
    candidate_bonus: np.ndarray | None = None,
) -> tuple[int, str, str, Any] | None:
    radius = antenna_range(antenna)
    parent_distances = []
    parent_eligible = []
    for _, _, parent_point, parent_radius in network:
        distances = np.hypot(cand_x - parent_point.x, cand_y - parent_point.y)
        parent_distances.append(distances)
        parent_eligible.append(
            distances <= min(radius, parent_radius) * EXTENDED_LOS_SEARCH_FACTOR
        )
    distance_matrix = np.vstack(parent_distances)
    eligible_matrix = np.vstack(parent_eligible)
    accessible = np.any(eligible_matrix, axis=0) & ~used
    if not np.any(accessible):
        return None
    # Use the conservative nominal radius for route coverage utility.  The
    # exact parent link may still exploit extended LOS; using 2x here caused
    # many candidates to look equally good and clustered relays near CP.
    counts = _coverage_counts(
        cand_x, cand_y, route_x, route_y, uncovered, radius, route_weights
    )
    nearest_route = np.full(len(cand_x), np.inf)
    for start in range(0, len(route_x), 512):
        end = min(len(route_x), start + 512)
        dx = cand_x[:, None] - route_x[None, start:end]
        dy = cand_y[:, None] - route_y[None, start:end]
        nearest_route = np.minimum(nearest_route, np.min(np.hypot(dx, dy), axis=1))
    normalized_elevation = cand_dem - np.nanmedian(cand_dem)
    score = (
        counts.astype(float) * 10_000.0
        - nearest_route * progress_weight
        + normalized_elevation * elevation_weight
    )
    if candidate_bonus is not None:
        score = score + candidate_bonus
    score[~accessible] = -np.inf
    accessible_indices = np.flatnonzero(accessible)
    # Keep the inexpensive geometric screen, but include high terrain and
    # near-route alternatives so a useful ridge is not discarded before the
    # actual RF calculation.  Geometry never decides the final placement.
    geometric_order = accessible_indices[
        np.argsort(score[accessible_indices])[::-1]
    ][:90]
    elevation_order = accessible_indices[
        np.argsort(cand_dem[accessible_indices])[::-1]
    ][:30]
    proximity_order = accessible_indices[
        np.argsort(nearest_route[accessible_indices])
    ][:20]
    if candidate_bonus is None:
        shortlist = np.unique(
            np.concatenate((geometric_order, elevation_order, proximity_order))
        )
        if len(shortlist) > RF_CANDIDATE_SHORTLIST_LIMIT:
            shortlist = shortlist[:RF_CANDIDATE_SHORTLIST_LIMIT]
        batches = [shortlist]
    else:
        # Road tiers: an empty result must mean "no site in this tier can
        # join the network", not "the screen missed it".  Screens are merged
        # in priority order and further batches of the geometric ranking are
        # RF-verified as well.
        class_order = accessible_indices[
            np.lexsort((-cand_dem[accessible_indices], -candidate_bonus[accessible_indices]))
        ][:30]
        full_order = accessible_indices[np.argsort(score[accessible_indices])[::-1]]
        ordered = np.concatenate(
            (geometric_order, class_order, elevation_order, proximity_order, full_order)
        )
        _, first_seen = np.unique(ordered, return_index=True)
        ordered = ordered[np.sort(first_seen)]
        batches = [
            ordered[start : start + RF_CANDIDATE_SHORTLIST_LIMIT]
            for start in range(
                0,
                min(len(ordered), RF_CANDIDATE_SHORTLIST_LIMIT * ROAD_MAX_RF_BATCHES),
                RF_CANDIDATE_SHORTLIST_LIMIT,
            )
        ]
    route_indices = _sample_uncovered_indices(uncovered)
    best: tuple[float, int, str, str, Any] | None = None
    for batch in batches:
        for candidate_index in batch:
            if not np.isfinite(score[candidate_index]):
                continue
            candidate_point = ProjectedPoint(
                float(cand_x[candidate_index]), float(cand_y[candidate_index])
            )
            parent_order = np.argsort(distance_matrix[:, candidate_index])
            best_parent: tuple[float, str, str, Any] | None = None
            for parent_index in parent_order[:5]:
                if not eligible_matrix[parent_index, candidate_index]:
                    continue
                parent_kind, parent_id, parent_point, parent_radius = network[parent_index]
                link = evaluate_link(
                    terrain_window,
                    parent_point,
                    candidate_point,
                    start_height_agl_m=RELAY_HEIGHT_AGL_M,
                    end_height_agl_m=RELAY_HEIGHT_AGL_M,
                    nominal_range_m=min(radius, parent_radius),
                    frequency_hz=config.frequency_hz,
                    profile_spacing_m=config.profile_spacing_m,
                    effective_earth_radius_m=config.effective_earth_radius_m,
                    system_margin_db=config.system_margin_db,
                    start_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
                    end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
                )
                if link.connected:
                    parent_quality = (
                        50.0 * float(np.clip(link.normalized_margin_db, 0.0, 20.0))
                        - 50.0 * link.diffraction_loss_db
                    )
                    if best_parent is None or parent_quality > best_parent[0]:
                        best_parent = (parent_quality, parent_kind, parent_id, link)
            if best_parent is None:
                continue
            connected_weight, margin_utility, connected_count = (
                _candidate_route_rf_utility(
                    terrain_window=terrain_window,
                    candidate_index=int(candidate_index),
                    candidate_point=candidate_point,
                    route_x=route_x,
                    route_y=route_y,
                    route_indices=route_indices,
                    route_weights=route_weights,
                    antenna=antenna,
                    config=config,
                    link_cache=candidate_route_link_cache,
                )
            )
            if connected_count == 0:
                continue
            # Actual newly connected weighted points dominate.  Margin, parent
            # quality, elevation and proximity break near-ties in that order.
            exact_score = (
                connected_weight * 10_000.0
                + margin_utility * 100.0
                + best_parent[0]
                + normalized_elevation[candidate_index] * elevation_weight
                - nearest_route[candidate_index] * progress_weight * 0.05
            )
            if candidate_bonus is not None:
                exact_score += float(candidate_bonus[candidate_index])
            if best is None or exact_score > best[0]:
                best = (
                    exact_score,
                    int(candidate_index),
                    best_parent[1],
                    best_parent[2],
                    best_parent[3],
                )
        # The original single shortlist ends here; road tiers verify every
        # batch so the best roadside site wins, not the first usable one.
        if best is not None and candidate_bonus is None:
            break
    if best is None:
        return None
    return best[1], best[2], best[3], best[4]


def _road_candidates(
    terrain_window: TerrainWindow,
    command: ProjectedPoint,
    prepared: list[dict[str, Any]],
    grid_candidates: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
) -> RoadCandidates:
    """Roadside points at the 5/10/20/30 m tiers plus the regular grid.

    Roadside stations follow every road within the same 8 km corridor used
    for the grid candidates.  The grid points remain as the fallback set when
    no roadside point inside 30 m can join the network.
    """
    grid_x, grid_y, grid_dem, grid_dsm = grid_candidates
    corridor_x = [np.asarray([command.x])]
    corridor_y = [np.asarray([command.y])]
    for unit in prepared:
        nearest = int(np.argmin((unit["x"] - command.x) ** 2 + (unit["y"] - command.y) ** 2))
        reach = float(np.hypot(unit["x"][nearest] - command.x, unit["y"][nearest] - command.y))
        fractions = np.linspace(0.0, 1.0, max(2, int(ceil(reach / 360.0)) + 1))
        corridor_x.append(command.x + (unit["x"][nearest] - command.x) * fractions)
        corridor_y.append(command.y + (unit["y"][nearest] - command.y) * fractions)
        corridor_x.append(unit["x"][::4])
        corridor_y.append(unit["y"][::4])
    corridor_x_arr = np.concatenate(corridor_x)
    corridor_y_arr = np.concatenate(corridor_y)

    def inside_corridor(xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        nearest = np.full(len(xs), np.inf)
        for start in range(0, len(corridor_x_arr), 256):
            end = start + 256
            dx = xs[:, None] - corridor_x_arr[None, start:end]
            dy = ys[:, None] - corridor_y_arr[None, start:end]
            nearest = np.minimum(nearest, np.min(dx * dx + dy * dy, axis=1))
        return nearest <= ROAD_CORRIDOR_M**2

    roads = terrain_window.roads()
    if roads is not None and len(roads):
        side_x, side_y, _ = roads.roadside_candidates(
            ROAD_STATION_SPACING_M, ROAD_CANDIDATES_PER_TIER, inside_corridor
        )
        side_dem, side_dsm, valid = terrain_window.sample_xy(side_x, side_y)
        side_x, side_y = side_x[valid], side_y[valid]
        side_dem, side_dsm = side_dem[valid], side_dsm[valid]
    else:
        side_x = side_y = side_dem = side_dsm = np.zeros(0)
    xs = np.concatenate((side_x, grid_x))
    ys = np.concatenate((side_y, grid_y))
    dem = np.concatenate((side_dem, grid_dem))
    dsm = np.concatenate((side_dsm, grid_dsm))
    if roads is not None:
        info = roads.nearest(xs, ys)
    else:
        info = RoadInfo(
            np.full(len(xs), np.inf),
            np.full(len(xs), np.inf),
            np.zeros(len(xs), dtype=np.int8),
            np.full(len(xs), "", dtype=object),
        )
    return RoadCandidates(xs, ys, dem, dsm, info)


def _choose_road_candidate(
    *,
    terrain_window: TerrainWindow,
    road_candidates: RoadCandidates,
    used: np.ndarray,
    route_x: np.ndarray,
    route_y: np.ndarray,
    uncovered: np.ndarray,
    antenna: str,
    network: list[tuple[str, str, ProjectedPoint, float]],
    config: AppConfig,
    elevation_weight: float,
    progress_weight: float,
    route_weights: np.ndarray,
    link_caches: dict[int, dict[tuple[int, int, str], Any]],
) -> tuple[int, str, str, Any] | None:
    """Pick a relay site by road-edge distance tier first, then RF utility.

    Tiers 5 m -> 10 m -> 20 m -> 30 m are tried strictly in order; the first
    tier with any candidate that joins the network and connects new route
    points wins.  Inside a tier the road class (차량도로 > 임도 > 농로) adds a
    bonus to the RF score.  Only when no tier works is a site farther than
    30 m chosen, penalised by its distance to the nearest road.
    """
    tiers = road_candidates.tier
    class_bonus = road_candidates.tier_bonus()
    attempts: list[tuple[int, np.ndarray]] = [
        (tier, class_bonus) for tier in range(1, len(ROAD_TIERS_M) + 1)
    ]
    attempts.append((0, road_candidates.fallback_bonus()))
    for tier, bonus in attempts:
        subset = np.flatnonzero(tiers == tier)
        if len(subset) == 0 or np.all(used[subset]):
            continue
        choice = _choose_connected_candidate(
            terrain_window=terrain_window,
            cand_x=road_candidates.x[subset],
            cand_y=road_candidates.y[subset],
            cand_dem=road_candidates.dem[subset],
            used=used[subset],
            route_x=route_x,
            route_y=route_y,
            uncovered=uncovered,
            antenna=antenna,
            network=network,
            config=config,
            elevation_weight=elevation_weight,
            progress_weight=progress_weight,
            route_weights=route_weights,
            candidate_route_link_cache=link_caches.setdefault(tier, {}),
            candidate_bonus=bonus[subset],
        )
        if choice is not None:
            local_index, parent_kind, parent_id, parent_link = choice
            return int(subset[local_index]), parent_kind, parent_id, parent_link
    return None


def _road_descriptions(
    terrain: TerrainData, points: list[ProjectedPoint]
) -> list[dict[str, Any] | None]:
    """Nearest-road summary for output points (None when no road index)."""
    if terrain.roads is None or not points:
        return [None] * len(points)
    xs = np.asarray([p.x for p in points], dtype=float)
    ys = np.asarray([p.y for p in points], dtype=float)
    pad = 1_500.0
    segments = terrain.roads.segments(
        float(xs.min()) - pad, float(ys.min()) - pad, float(xs.max()) + pad, float(ys.max()) + pad
    )
    info = segments.nearest(xs, ys)
    return [info.describe(index) for index in range(len(points))]


def _evaluate_route(
    terrain_window: TerrainWindow,
    route_x: np.ndarray,
    route_y: np.ndarray,
    placements: list[Placement],
    command: ProjectedPoint,
    command_antenna: str,
    config: AppConfig,
) -> tuple[np.ndarray, np.ndarray, list[str]]:
    connected = np.zeros(len(route_x), dtype=bool)
    margins = np.full(len(route_x), np.nan, dtype=float)
    reasons = ["no_connected_relay"] * len(route_x)
    relay_x = np.asarray([p.point.x for p in placements], dtype=float)
    relay_y = np.asarray([p.point.y for p in placements], dtype=float)
    relay_ranges = np.asarray([antenna_range(p.antenna) for p in placements], dtype=float)
    route_dem, _, valid = terrain_window.sample_xy(route_x, route_y)
    for route_index, (x, y) in enumerate(zip(route_x, route_y)):
        if not valid[route_index]:
            reasons[route_index] = "terrain_nodata"
            continue
        # A moving unit may connect directly to the command post.  The old
        # implementation omitted this edge, which made points next to CP red.
        direct = evaluate_link(
            terrain_window,
            ProjectedPoint(float(x), float(y)),
            command,
            start_height_agl_m=ROUTE_HEIGHT_AGL_M,
            end_height_agl_m=RELAY_HEIGHT_AGL_M,
            nominal_range_m=antenna_range(command_antenna),
            frequency_hz=config.frequency_hz,
            profile_spacing_m=config.profile_spacing_m,
            effective_earth_radius_m=config.effective_earth_radius_m,
            system_margin_db=config.system_margin_db,
            end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
        )
        if direct.connected:
            connected[route_index] = True
            margins[route_index] = direct.normalized_margin_db
            reasons[route_index] = "direct_command"
            continue
        if not placements:
            margins[route_index] = direct.normalized_margin_db
            reasons[route_index] = direct.reason
            continue
        distances = np.hypot(relay_x - x, relay_y - y)
        possible = np.flatnonzero(
            distances <= relay_ranges * EXTENDED_LOS_SEARCH_FACTOR
        )
        if len(possible) == 0:
            margins[route_index] = direct.normalized_margin_db
            reasons[route_index] = direct.reason
            continue
        order = possible[np.argsort(distances[possible])]
        best_margin = -np.inf
        best_reason = "diffraction_margin_below_zero"
        for relay_index in order[:5]:
            placement = placements[int(relay_index)]
            result = evaluate_link(
                terrain_window,
                ProjectedPoint(float(x), float(y)),
                placement.point,
                start_height_agl_m=ROUTE_HEIGHT_AGL_M,
                end_height_agl_m=RELAY_HEIGHT_AGL_M,
                nominal_range_m=antenna_range(placement.antenna),
                frequency_hz=config.frequency_hz,
                profile_spacing_m=config.profile_spacing_m,
                effective_earth_radius_m=config.effective_earth_radius_m,
                system_margin_db=config.system_margin_db,
                end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
            )
            best_margin = max(best_margin, result.normalized_margin_db)
            best_reason = result.reason
            if result.connected:
                connected[route_index] = True
                margins[route_index] = result.normalized_margin_db
                reasons[route_index] = "connected"
                break
        if not connected[route_index]:
            margins[route_index] = best_margin
            reasons[route_index] = best_reason
    return connected, margins, reasons


def _gap_runs(connected: np.ndarray) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, value in enumerate(connected):
        if not value and start is None:
            start = index
        if value and start is not None:
            runs.append((start, index - 1))
            start = None
    if start is not None:
        runs.append((start, len(connected) - 1))
    return runs


def _serialize_plan(
    *,
    plan_id: str,
    name: str,
    terrain: TerrainData,
    route_x: np.ndarray,
    route_y: np.ndarray,
    cumulative: np.ndarray,
    connected: np.ndarray,
    margins: np.ndarray,
    reasons: list[str],
    placements: list[Placement],
    unit_slices: list[dict[str, Any]],
) -> dict[str, Any]:
    lons, lats = terrain.to_wgs84.transform(route_x, route_y)
    route_coords = [[float(lon), float(lat)] for lon, lat in zip(lons, lats)]
    gaps: list[dict[str, Any]] = []
    route_segments: list[dict[str, Any]] = []
    unit_results: list[dict[str, Any]] = []
    phase_totals = {
        phase: {"connected_points": 0, "analysis_points": 0}
        for phase in ROUTE_PHASE_WEIGHTS
    }
    gap_index = 0
    for unit in unit_slices:
        start_offset = int(unit["start"])
        end_offset = int(unit["end"])
        unit_connected = connected[start_offset:end_offset]
        unit_cumulative = np.asarray(unit["cumulative"], dtype=float)
        unit_count = int(np.count_nonzero(unit_connected))
        unit_ratio = unit_count / max(1, len(unit_connected))
        unit_gap_total = 0.0
        unit_gap_longest = 0.0
        unit_phases = _phase_connectivity_for_route(unit_connected, unit_cumulative)
        for phase, summary in unit_phases.items():
            phase_totals[phase]["connected_points"] += int(summary["connected_points"])
            phase_totals[phase]["analysis_points"] += int(summary["analysis_points"])
        for local_start, local_end in _gap_runs(unit_connected):
            gap_index += 1
            start = start_offset + local_start
            end = start_offset + local_end
            start_geo = GeoPoint(route_coords[start][0], route_coords[start][1])
            end_geo = GeoPoint(route_coords[end][0], route_coords[end][1])
            distance_m = float(unit_cumulative[local_end] - unit_cumulative[local_start])
            if local_end == local_start and local_end + 1 < len(unit_cumulative):
                distance_m = float(unit_cumulative[local_end + 1] - unit_cumulative[local_end])
            unit_gap_total += distance_m
            unit_gap_longest = max(unit_gap_longest, distance_m)
            cause = "지형자료 없음" if "terrain_nodata" in reasons[start : end + 1] else (
                "명목 통신거리 초과"
                if all(r == "nominal_range_exceeded" for r in reasons[start : end + 1])
                else "지형 차폐·회절손실"
            )
            gaps.append(
                {
                    "id": f"G{gap_index:02d}",
                    "unit_id": unit["id"],
                    "unit_name": unit["name"],
                    "start_index": start,
                    "end_index": end,
                    "start_mgrs": terrain.geo_to_mgrs(start_geo),
                    "end_mgrs": terrain.geo_to_mgrs(end_geo),
                    "distance_m": round(distance_m, 1),
                    "duration_s": round(distance_m / WALKING_SPEED_M_S, 1),
                    "entry_elapsed_s": round(float(unit_cumulative[local_start]) / WALKING_SPEED_M_S, 1),
                    "exit_elapsed_s": round(float(unit_cumulative[local_end]) / WALKING_SPEED_M_S, 1),
                    "cause": cause,
                }
            )
        for index in range(start_offset, end_offset - 1):
            if connected[index] and connected[index + 1]:
                status = "connected"
            elif "terrain_nodata" in {reasons[index], reasons[index + 1]}:
                status = "nodata"
            else:
                status = "disconnected"
            cause = "connected" if status == "connected" else reasons[index]
            route_segments.append(
                {
                    "type": "Feature",
                    "properties": {
                        "status": status,
                        "cause": cause,
                        "index": index,
                        "unit_id": unit["id"],
                        "unit_name": unit["name"],
                        "unit_color": unit["color"],
                    },
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [route_coords[index], route_coords[index + 1]],
                    },
                }
            )
        unit_results.append(
            {
                "id": unit["id"],
                "name": unit["name"],
                "color": unit["color"],
                "connected_points": unit_count,
                "analysis_points": len(unit_connected),
                "connected_percent": round(unit_ratio * 100.0, 1),
                "success": unit_ratio >= SUCCESS_THRESHOLD,
                "route_distance_m": round(float(unit_cumulative[-1]), 1),
                "total_gap_m": round(unit_gap_total, 1),
                "longest_gap_m": round(unit_gap_longest, 1),
                "phases": unit_phases,
            }
        )
    relay_items = []
    links = []
    road_items = _road_descriptions(terrain, [placement.point for placement in placements])
    for placement, road in zip(placements, road_items):
        geo = terrain.projected_to_geo(placement.point)
        relay_items.append(
            {
                "id": placement.relay_id,
                "antenna": placement.antenna,
                "range_m": antenna_range(placement.antenna),
                "lon": geo.lon,
                "lat": geo.lat,
                "mgrs": terrain.geo_to_mgrs(geo),
                "parent_kind": placement.parent_kind,
                "parent_id": placement.parent_id,
                "parent_margin_db": round(placement.parent_link.normalized_margin_db, 2),
                "parent_diffraction_db": round(placement.parent_link.diffraction_loss_db, 2),
                "extended_los": placement.parent_link.reason == "connected_extended_los",
                "road": road,
            }
        )
    relay_by_id = {p.relay_id: p for p in placements}
    for placement in placements:
        child_geo = terrain.projected_to_geo(placement.point)
        if placement.parent_kind == "command":
            parent_coords = None
        else:
            parent = relay_by_id[placement.parent_id]
            parent_geo = terrain.projected_to_geo(parent.point)
            parent_coords = [parent_geo.lon, parent_geo.lat]
        links.append(
            {
                "child_id": placement.relay_id,
                "parent_kind": placement.parent_kind,
                "parent_id": placement.parent_id,
                "child": [child_geo.lon, child_geo.lat],
                "parent": parent_coords,
                "distance_m": round(placement.parent_link.distance_m, 1),
                "margin_db": round(placement.parent_link.normalized_margin_db, 2),
                "extended_los": placement.parent_link.reason == "connected_extended_los",
            }
        )
    connected_count = int(np.count_nonzero(connected))
    ratio = connected_count / len(connected)
    gap_lengths = [item["distance_m"] for item in gaps]
    finite_margins = margins[np.isfinite(margins)]
    phase_connectivity: dict[str, dict[str, float | int]] = {}
    for phase, totals in phase_totals.items():
        phase_count = int(totals["analysis_points"])
        phase_connected = int(totals["connected_points"])
        phase_connectivity[phase] = {
            "connected_points": phase_connected,
            "analysis_points": phase_count,
            "connected_percent": round(
                100.0 * phase_connected / max(1, phase_count), 1
            ),
            "weight": ROUTE_PHASE_WEIGHTS[phase],
        }
    middle_rear_connected = (
        int(phase_totals["middle"]["connected_points"])
        + int(phase_totals["rear"]["connected_points"])
    )
    middle_rear_count = (
        int(phase_totals["middle"]["analysis_points"])
        + int(phase_totals["rear"]["analysis_points"])
    )
    phase_weights = _route_phase_weights(unit_slices, len(connected))
    weighted_ratio = float(
        np.sum(phase_weights * connected.astype(float)) / np.sum(phase_weights)
    )
    return {
        "id": plan_id,
        "name": name,
        "success": all(item["success"] for item in unit_results),
        "connected_points": connected_count,
        "analysis_points": len(connected),
        "connected_ratio": round(ratio, 6),
        "connected_percent": round(ratio * 100.0, 1),
        "weighted_connected_percent": round(weighted_ratio * 100.0, 1),
        "mid_rear_connected_percent": round(
            100.0 * middle_rear_connected / max(1, middle_rear_count), 1
        ),
        "phase_connectivity": phase_connectivity,
        "total_gap_m": round(sum(gap_lengths), 1),
        "longest_gap_m": round(max(gap_lengths, default=0.0), 1),
        "worst_margin_db": (
            None if len(finite_margins) == 0 else round(float(np.min(finite_margins)), 2)
        ),
        "relays": relay_items,
        "links": links,
        "gaps": gaps,
        "units": unit_results,
        "route_geojson": {"type": "FeatureCollection", "features": route_segments},
    }


def _build_plan(
    *,
    plan_id: str,
    name: str,
    terrain: TerrainData,
    terrain_window: TerrainWindow,
    command: ProjectedPoint,
    command_antenna: str,
    relay_specs: list[tuple[str, str]],
    route_x: np.ndarray,
    route_y: np.ndarray,
    cumulative: np.ndarray,
    unit_slices: list[dict[str, Any]],
    candidate_data: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    config: AppConfig,
    elevation_weight: float,
    progress_weight: float,
    route_weights: np.ndarray,
    candidate_route_link_cache: dict[tuple[int, int, str], Any],
    road_candidates: RoadCandidates | None = None,
) -> tuple[dict[str, Any], list[Placement]]:
    if road_candidates is not None:
        cand_x, cand_y, cand_dem = road_candidates.x, road_candidates.y, road_candidates.dem
        # Candidate indices differ from the shared grid set, so each road
        # tier keeps its own link cache.
        road_link_caches: dict[int, dict[tuple[int, int, str], Any]] = {}
    else:
        cand_x, cand_y, cand_dem, _ = candidate_data
    used = np.zeros(len(cand_x), dtype=bool)
    direct_connected, _, _ = _evaluate_route(
        terrain_window,
        route_x,
        route_y,
        [],
        command,
        command_antenna,
        config,
    )
    uncovered = ~direct_connected
    command_radius = antenna_range(command_antenna)
    network: list[tuple[str, str, ProjectedPoint, float]] = [
        ("command", "CP", command, command_radius)
    ]
    placements: list[Placement] = []
    sorted_specs = sorted(relay_specs, key=lambda item: antenna_range(item[1]), reverse=True)
    for relay_id, antenna in sorted_specs:
        if not np.any(uncovered):
            break
        if road_candidates is not None:
            choice = _choose_road_candidate(
                terrain_window=terrain_window,
                road_candidates=road_candidates,
                used=used,
                route_x=route_x,
                route_y=route_y,
                uncovered=uncovered,
                antenna=antenna,
                network=network,
                config=config,
                elevation_weight=elevation_weight,
                progress_weight=progress_weight,
                route_weights=route_weights,
                link_caches=road_link_caches,
            )
        else:
            choice = _choose_connected_candidate(
                terrain_window=terrain_window,
                cand_x=cand_x,
                cand_y=cand_y,
                cand_dem=cand_dem,
                used=used,
                route_x=route_x,
                route_y=route_y,
                uncovered=uncovered,
                antenna=antenna,
                network=network,
                config=config,
                elevation_weight=elevation_weight,
                progress_weight=progress_weight,
                route_weights=route_weights,
                candidate_route_link_cache=candidate_route_link_cache,
            )
        if choice is None:
            continue
        candidate_index, parent_kind, parent_id, parent_link = choice
        point = ProjectedPoint(float(cand_x[candidate_index]), float(cand_y[candidate_index]))
        placement = Placement(relay_id, antenna, point, parent_kind, parent_id, parent_link)
        placements.append(placement)
        used[candidate_index] = True
        network.append(("relay", relay_id, point, antenna_range(antenna)))
        current_connected, _, _ = _evaluate_route(
            terrain_window,
            route_x,
            route_y,
            placements,
            command,
            command_antenna,
            config,
        )
        uncovered = ~current_connected
    connected, margins, reasons = _evaluate_route(
        terrain_window, route_x, route_y, placements, command, command_antenna, config
    )
    plan = _serialize_plan(
        plan_id=plan_id,
        name=name,
        terrain=terrain,
        route_x=route_x,
        route_y=route_y,
        cumulative=cumulative,
        connected=connected,
        margins=margins,
        reasons=reasons,
        placements=placements,
        unit_slices=unit_slices,
    )
    return plan, placements


def _relocation_suggestions(
    *,
    terrain: TerrainData,
    terrain_window: TerrainWindow,
    config: AppConfig,
    command: ProjectedPoint,
    command_antenna: str,
    plan: dict[str, Any],
    placements: list[Placement],
    candidate_data: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    route_x: np.ndarray,
    route_y: np.ndarray,
    unit_slices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if plan["success"] or not placements:
        return []
    cand_x, cand_y, _, _ = candidate_data
    suggestions: list[dict[str, Any]] = []
    moving_relay = placements[-1]
    current_point = moving_relay.point
    current_connected, _, _ = _evaluate_route(
        terrain_window, route_x, route_y, placements, command, command_antenna, config
    )
    unit_by_id = {str(item["id"]): item for item in unit_slices}
    fixed_network: list[tuple[str, str, ProjectedPoint, float]] = [
        ("command", "CP", command, antenna_range(command_antenna))
    ]
    fixed_network.extend(
        ("relay", item.relay_id, item.point, antenna_range(item.antenna))
        for item in placements[:-1]
    )
    for phase, gap in enumerate(plan["gaps"][:5], start=1):
        unit_slice = unit_by_id[str(gap["unit_id"])]
        unit_end = int(unit_slice["end"])
        mid_index = (gap["start_index"] + gap["end_index"]) // 2
        gx, gy = route_x[mid_index], route_y[mid_index]
        relay = moving_relay
        radius = antenna_range(relay.antenna)
        distances = np.hypot(cand_x - gx, cand_y - gy)
        eligible = np.flatnonzero(
            distances <= radius * EXTENDED_LOS_SEARCH_FACTOR
        )
        if len(eligible) == 0:
            continue
        future_x = route_x[mid_index:unit_end]
        future_y = route_y[mid_index:unit_end]
        before_future_percent = (
            100.0 * float(np.count_nonzero(current_connected[mid_index:unit_end])) / len(future_x)
        )
        nominal_future_counts = _coverage_counts(
            cand_x[eligible],
            cand_y[eligible],
            future_x,
            future_y,
            np.ones(len(future_x), dtype=bool),
            radius * EXTENDED_LOS_SEARCH_FACTOR,
            np.ones(len(future_x), dtype=float),
        )
        candidate_order = eligible[
            np.lexsort((distances[eligible], -nominal_future_counts))
        ][:240]
        chosen: tuple[int, str, str, Any, float] | None = None
        valid_trials = 0
        coarse_stride = max(1, int(ceil(len(future_x) / 160)))
        for new_index in candidate_order:
            new_point = ProjectedPoint(float(cand_x[new_index]), float(cand_y[new_index]))
            infantry_link = evaluate_link(
                terrain_window,
                ProjectedPoint(float(gx), float(gy)),
                new_point,
                start_height_agl_m=ROUTE_HEIGHT_AGL_M,
                end_height_agl_m=RELAY_HEIGHT_AGL_M,
                nominal_range_m=radius,
                frequency_hz=config.frequency_hz,
                profile_spacing_m=config.profile_spacing_m,
                effective_earth_radius_m=config.effective_earth_radius_m,
                system_margin_db=config.system_margin_db,
                end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
            )
            if not infantry_link.connected:
                continue
            for parent_kind, parent_id, parent_point, parent_radius in sorted(
                fixed_network,
                key=lambda item: np.hypot(new_point.x - item[2].x, new_point.y - item[2].y),
            ):
                if np.hypot(new_point.x - parent_point.x, new_point.y - parent_point.y) > min(radius, parent_radius) * EXTENDED_LOS_SEARCH_FACTOR:
                    continue
                parent_link = evaluate_link(
                    terrain_window,
                    parent_point,
                    new_point,
                    start_height_agl_m=RELAY_HEIGHT_AGL_M,
                    end_height_agl_m=RELAY_HEIGHT_AGL_M,
                    nominal_range_m=min(radius, parent_radius),
                    frequency_hz=config.frequency_hz,
                    profile_spacing_m=config.profile_spacing_m,
                    effective_earth_radius_m=config.effective_earth_radius_m,
                    system_margin_db=config.system_margin_db,
                    start_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
                    end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
                )
                if parent_link.connected:
                    simulated = [*placements[:-1], Placement(
                        relay.relay_id,
                        relay.antenna,
                        new_point,
                        parent_kind,
                        parent_id,
                        parent_link,
                    )]
                    coarse_connected, _, _ = _evaluate_route(
                        terrain_window,
                        future_x[::coarse_stride],
                        future_y[::coarse_stride],
                        simulated,
                        command,
                        command_antenna,
                        config,
                    )
                    coarse_percent = 100.0 * float(np.count_nonzero(coarse_connected)) / len(coarse_connected)
                    if chosen is None or coarse_percent > chosen[4]:
                        chosen = int(new_index), parent_kind, parent_id, parent_link, coarse_percent
                    valid_trials += 1
                    break
            if valid_trials >= 24:
                break
        if chosen is None:
            continue
        new_index, parent_kind, parent_id, parent_link, _ = chosen
        old_geo = terrain.projected_to_geo(current_point)
        new_point = ProjectedPoint(float(cand_x[new_index]), float(cand_y[new_index]))
        new_geo = terrain.projected_to_geo(new_point)
        trigger_geo = terrain.projected_to_geo(ProjectedPoint(float(gx), float(gy)))
        simulated_placements = [*placements[:-1], Placement(
            relay.relay_id,
            relay.antenna,
            new_point,
            parent_kind,
            parent_id,
            parent_link,
        )]
        after_connected, _, _ = _evaluate_route(
            terrain_window,
            route_x,
            route_y,
            simulated_placements,
            command,
            command_antenna,
            config,
        )
        after_future_percent = (
            100.0 * float(np.count_nonzero(after_connected[mid_index:unit_end])) / len(future_x)
        )
        if after_future_percent <= before_future_percent:
            continue
        suggestions.append(
            {
                "phase": phase,
                "unit_id": gap["unit_id"],
                "unit_name": gap["unit_name"],
                "relay_id": relay.relay_id,
                "antenna": relay.antenna,
                "from_mgrs": terrain.geo_to_mgrs(old_geo),
                "to_mgrs": terrain.geo_to_mgrs(new_geo),
                "trigger_mgrs": terrain.geo_to_mgrs(trigger_geo),
                "from": [old_geo.lon, old_geo.lat],
                "to": [new_geo.lon, new_geo.lat],
                "trigger": [trigger_geo.lon, trigger_geo.lat],
                "movement_distance_m": round(
                    float(np.hypot(new_point.x - current_point.x, new_point.y - current_point.y)), 1
                ),
                "assumption": "철수·이동·설치시간 0, 지정점에서 즉시 이동",
                "target_gap_id": gap["id"],
                "parent_kind": parent_kind,
                "parent_id": parent_id,
                "parent_margin_db": round(parent_link.normalized_margin_db, 2),
                "validated": True,
                "expected_future_connected_percent_before": round(before_future_percent, 1),
                "expected_future_connected_percent_after": round(after_future_percent, 1),
            }
        )
        current_point = new_point
        current_connected = after_connected
    return suggestions


def analyze_mission(
    *,
    terrain: TerrainData,
    config: AppConfig,
    command_geo: GeoPoint,
    command_antenna: str,
    units_geo: list[dict[str, Any]],
    relay_antennas: list[str],
) -> dict[str, Any]:
    if not 1 <= len(units_geo) <= 5:
        raise ValueError("기동부대는 1~5개여야 합니다.")
    if not 1 <= len(relay_antennas) <= 20:
        raise ValueError("중계소 수는 1~20개여야 합니다.")
    antenna_range(command_antenna)
    for antenna in relay_antennas:
        antenna_range(antenna)
    command = terrain.geo_to_projected(command_geo)
    palette = ["#1f6feb", "#8b5cf6", "#e07a1f", "#d13f73", "#15935f"]
    prepared: list[dict[str, Any]] = []
    window_points = [command]
    for index, unit in enumerate(units_geo):
        route_geo = unit.get("route")
        if not isinstance(route_geo, list) or not 2 <= len(route_geo) <= 30:
            raise ValueError(f"{index + 1}부대 기동로 점은 2~30개여야 합니다.")
        route_control = [terrain.geo_to_projected(point) for point in route_geo]
        x, y, unit_cumulative = resample_polyline(route_control, config.profile_spacing_m)
        prepared.append(
            {
                "id": str(unit.get("id") or f"U{index + 1}"),
                "name": str(unit.get("name") or f"{index + 1}부대")[:30],
                "color": palette[index],
                "control": route_control,
                "x": x,
                "y": y,
                "cumulative": unit_cumulative,
            }
        )
        window_points.extend(route_control)
    terrain_window = terrain.open_window(window_points, padding_m=8_500.0)
    route_x = np.concatenate([unit["x"] for unit in prepared])
    route_y = np.concatenate([unit["y"] for unit in prepared])
    cumulative = np.concatenate([unit["cumulative"] for unit in prepared])
    unit_slices: list[dict[str, Any]] = []
    offset = 0
    for unit in prepared:
        end = offset + len(unit["x"])
        unit_slices.append(
            {
                "id": unit["id"],
                "name": unit["name"],
                "color": unit["color"],
                "start": offset,
                "end": end,
                "cumulative": unit["cumulative"],
            }
        )
        offset = end
    _, _, route_valid = terrain_window.sample_xy(route_x, route_y)
    candidate_parts = [
        _candidate_points(
            terrain_window,
            command,
            unit["x"],
            unit["y"],
            config.candidate_spacing_m,
            maximum=2_500,
        )
        for unit in prepared
    ]
    merged = [np.concatenate([part[column] for part in candidate_parts]) for column in range(4)]
    candidate_keys = np.round(np.column_stack((merged[0], merged[1])) / 10.0).astype(np.int64)
    _, unique_indices = np.unique(candidate_keys, axis=0, return_index=True)
    unique_indices.sort()
    if len(unique_indices) > 6_500:
        unique_indices = unique_indices[:: int(ceil(len(unique_indices) / 6_500))][:6_500]
    grid_data = [values[unique_indices] for values in merged]
    # Summits next to the grid are added after the cap so that thinning a very
    # large grid never drops them.
    summits = _local_summit_points(terrain_window, grid_data[0], grid_data[1])
    grid_keys = {
        (int(round(x / 10.0)), int(round(y / 10.0)))
        for x, y in zip(grid_data[0], grid_data[1])
    }
    new_summit = np.asarray(
        [
            (int(round(x / 10.0)), int(round(y / 10.0))) not in grid_keys
            for x, y in zip(summits[0], summits[1])
        ],
        dtype=bool,
    )
    candidate_data = tuple(
        np.concatenate((grid_values, summit_values[new_summit]))
        for grid_values, summit_values in zip(grid_data, summits)
    )
    summit_candidate_count = int(np.count_nonzero(new_summit))
    relay_specs = [(f"R{index:02d}", antenna) for index, antenna in enumerate(relay_antennas, 1)]
    uniform_route_weights = np.ones(len(route_x), dtype=float)
    phased_route_weights = _route_phase_weights(unit_slices, len(route_x))
    variants = [
        ("road", "도로 인근 우선안", 1.0, 1.0, uniform_route_weights),
        ("optimal", "최적 연결안", 1.0, 1.0, uniform_route_weights),
        ("mid_rear", "중/후반 기동로 중심안", 1.0, 1.0, phased_route_weights),
    ]
    plans: list[dict[str, Any]] = []
    placements_by_plan: dict[str, list[Placement]] = {}
    candidate_route_link_cache: dict[tuple[int, int, str], Any] = {}
    # 도로 인근 우선안 keeps the plain grid as its >30 m fallback set (unchanged).
    road_candidates = _road_candidates(terrain_window, command, prepared, tuple(grid_data))
    for plan_id, name, elevation_weight, progress_weight, route_weights in variants:
        plan, placements = _build_plan(
            plan_id=plan_id,
            name=name,
            terrain=terrain,
            terrain_window=terrain_window,
            command=command,
            command_antenna=command_antenna,
            relay_specs=relay_specs,
            route_x=route_x,
            route_y=route_y,
            cumulative=cumulative,
            unit_slices=unit_slices,
            candidate_data=candidate_data,
            config=config,
            elevation_weight=elevation_weight,
            progress_weight=progress_weight,
            route_weights=route_weights,
            candidate_route_link_cache=candidate_route_link_cache,
            road_candidates=road_candidates if plan_id == "road" else None,
        )
        if plan_id == "road":
            plan["road_policy"] = dict(ROAD_POLICY)
        if plan_id == "mid_rear":
            plan["route_phase_weights"] = dict(ROUTE_PHASE_WEIGHTS)
        plans.append(plan)
        placements_by_plan[plan_id] = placements
    best = max(
        plans,
        key=lambda item: (
            item["success"],
            item["connected_ratio"],
            -item["longest_gap_m"],
            -item["total_gap_m"],
            item["worst_margin_db"] if item["worst_margin_db"] is not None else -999,
        )
    )
    relocation = _relocation_suggestions(
        terrain=terrain,
        terrain_window=terrain_window,
        config=config,
        command=command,
        command_antenna=command_antenna,
        plan=best,
        placements=placements_by_plan[best["id"]],
        candidate_data=candidate_data,
        route_x=route_x,
        route_y=route_y,
        unit_slices=unit_slices,
    )
    return {
        "success_threshold_percent": 80,
        "walking_speed_kmh": 4.0,
        "analysis_spacing_m": config.profile_spacing_m,
        "analysis_points": len(route_x),
        "unit_count": len(prepared),
        "route_distance_m": round(sum(float(unit["cumulative"][-1]) for unit in prepared), 1),
        "route_elapsed_s": round(max(float(unit["cumulative"][-1]) for unit in prepared) / WALKING_SPEED_M_S, 1),
        "route_nodata_points": int(np.count_nonzero(~route_valid)),
        "candidate_count": len(candidate_data[0]),
        "summit_candidate_count": summit_candidate_count,
        "road_candidate_count": len(road_candidates.x),
        "plans": plans,
        "best_plan_id": best["id"],
        "relocation_required": not best["success"],
        "relocation": relocation,
        "model": {
            "frequency_mhz": config.frequency_hz / 1_000_000.0,
            "short_range_km": 4.0,
            "long_range_km": 8.0,
            "command_height_agl_m": 5.0,
            "relay_height_agl_m": 5.0,
            "infantry_height_agl_m": 2.0,
            "diffraction": "ITU-R P.526-16 Bullington normalized proxy",
            "normalization": "same-model flat-terrain 4/8 km reference loss",
            "system_margin_db": config.system_margin_db,
            "extended_los_search_limit_multiple": EXTENDED_LOS_SEARCH_FACTOR,
            "terrain_surface": "DEM-only P.526 Bullington",
            "dsm": "terminal-only bounded P.833-inspired clutter proxy; max 6 dB",
        },
    }


def reanalyze_manual_relays(
    *,
    terrain: TerrainData,
    config: AppConfig,
    command_geo: GeoPoint,
    command_antenna: str,
    units_geo: list[dict[str, Any]],
    relays_geo: list[dict[str, Any]],
    plan_id: str,
    plan_name: str,
) -> dict[str, Any]:
    """Rebuild connectivity after the user drags one or more relays."""
    if not 1 <= len(units_geo) <= 5:
        raise ValueError("기동부대는 1~5개여야 합니다.")
    if not 1 <= len(relays_geo) <= 20:
        raise ValueError("수동 배치 중계소는 1~20개여야 합니다.")
    antenna_range(command_antenna)
    command = terrain.geo_to_projected(command_geo)
    palette = ["#1f6feb", "#8b5cf6", "#e07a1f", "#d13f73", "#15935f"]
    prepared: list[dict[str, Any]] = []
    window_points: list[ProjectedPoint] = [command]
    for index, unit in enumerate(units_geo):
        route_geo = unit.get("route")
        if not isinstance(route_geo, list) or not 2 <= len(route_geo) <= 30:
            raise ValueError(f"{index + 1}부대 기동로 점은 2~30개여야 합니다.")
        controls = [terrain.geo_to_projected(point) for point in route_geo]
        x, y, unit_cumulative = resample_polyline(controls, config.profile_spacing_m)
        prepared.append(
            {
                "id": str(unit.get("id") or f"U{index + 1}"),
                "name": str(unit.get("name") or f"{index + 1}부대")[:30],
                "color": palette[index],
                "x": x,
                "y": y,
                "cumulative": unit_cumulative,
            }
        )
        window_points.extend(controls)
    relay_specs: list[tuple[str, str, ProjectedPoint, GeoPoint]] = []
    for index, item in enumerate(relays_geo):
        antenna = str(item.get("antenna", "long"))
        antenna_range(antenna)
        geo = item.get("point")
        if not isinstance(geo, GeoPoint):
            raise ValueError("중계소 좌표 형식이 올바르지 않습니다.")
        point = terrain.geo_to_projected(geo)
        relay_specs.append((str(item.get("id") or f"R{index + 1:02d}"), antenna, point, geo))
        window_points.append(point)

    route_x = np.concatenate([unit["x"] for unit in prepared])
    route_y = np.concatenate([unit["y"] for unit in prepared])
    cumulative = np.concatenate([unit["cumulative"] for unit in prepared])
    unit_slices: list[dict[str, Any]] = []
    offset = 0
    for unit in prepared:
        end = offset + len(unit["x"])
        unit_slices.append(
            {
                "id": unit["id"],
                "name": unit["name"],
                "color": unit["color"],
                "start": offset,
                "end": end,
                "cumulative": unit["cumulative"],
            }
        )
        offset = end
    terrain_window = terrain.open_window(window_points, padding_m=8_500.0)
    _, _, relay_valid = terrain_window.sample_xy(
        [item[2].x for item in relay_specs],
        [item[2].y for item in relay_specs],
    )
    for item, is_valid in zip(relay_specs, relay_valid):
        if not bool(is_valid):
            raise ValueError(f"{item[0]} 이동 위치가 DEM/DSM NoData 구간입니다.")

    network: list[tuple[str, str, ProjectedPoint, float]] = [
        ("command", "CP", command, antenna_range(command_antenna))
    ]
    placements: list[Placement] = []
    pending = list(relay_specs)
    while pending:
        reachable: list[tuple[float, int, str, str, Any]] = []
        for relay_index, (relay_id, antenna, point, _) in enumerate(pending):
            radius = antenna_range(antenna)
            best_parent: tuple[float, str, str, Any] | None = None
            for parent_kind, parent_id, parent_point, parent_radius in network:
                if np.hypot(point.x - parent_point.x, point.y - parent_point.y) > min(radius, parent_radius) * EXTENDED_LOS_SEARCH_FACTOR:
                    continue
                link = evaluate_link(
                    terrain_window,
                    parent_point,
                    point,
                    start_height_agl_m=RELAY_HEIGHT_AGL_M,
                    end_height_agl_m=RELAY_HEIGHT_AGL_M,
                    nominal_range_m=min(radius, parent_radius),
                    frequency_hz=config.frequency_hz,
                    profile_spacing_m=config.profile_spacing_m,
                    effective_earth_radius_m=config.effective_earth_radius_m,
                    system_margin_db=config.system_margin_db,
                    start_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
                    end_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
                )
                if link.connected and (best_parent is None or link.normalized_margin_db > best_parent[0]):
                    best_parent = (link.normalized_margin_db, parent_kind, parent_id, link)
            if best_parent is not None:
                reachable.append((best_parent[0], relay_index, best_parent[1], best_parent[2], best_parent[3]))
        if not reachable:
            break
        _, relay_index, parent_kind, parent_id, parent_link = max(reachable, key=lambda item: item[0])
        relay_id, antenna, point, _ = pending.pop(relay_index)
        placements.append(Placement(relay_id, antenna, point, parent_kind, parent_id, parent_link))
        network.append(("relay", relay_id, point, antenna_range(antenna)))

    connected, margins, reasons = _evaluate_route(
        terrain_window,
        route_x,
        route_y,
        placements,
        command,
        command_antenna,
        config,
    )
    plan = _serialize_plan(
        plan_id=plan_id,
        name=plan_name,
        terrain=terrain,
        route_x=route_x,
        route_y=route_y,
        cumulative=cumulative,
        connected=connected,
        margins=margins,
        reasons=reasons,
        placements=placements,
        unit_slices=unit_slices,
    )
    connected_items = {item["id"]: item for item in plan["relays"]}
    all_items: list[dict[str, Any]] = []
    for relay_id, antenna, _, geo in relay_specs:
        item = connected_items.get(relay_id)
        if item is None:
            item = {
                "id": relay_id,
                "antenna": antenna,
                "range_m": antenna_range(antenna),
                "lon": geo.lon,
                "lat": geo.lat,
                "mgrs": terrain.geo_to_mgrs(geo),
                "parent_kind": "none",
                "parent_id": "미연결",
                "parent_margin_db": None,
                "parent_diffraction_db": None,
                "extended_los": False,
                "network_connected": False,
                "road": _road_descriptions(terrain, [terrain.geo_to_projected(geo)])[0],
            }
        else:
            item["network_connected"] = True
        all_items.append(item)
    plan["relays"] = all_items
    plan["disconnected_relay_ids"] = [item["id"] for item in all_items if not item["network_connected"]]
    if plan_id == "mid_rear":
        plan["route_phase_weights"] = dict(ROUTE_PHASE_WEIGHTS)
    if plan_id == "road":
        plan["road_policy"] = dict(ROAD_POLICY)
    plan["manually_adjusted"] = True
    return plan
