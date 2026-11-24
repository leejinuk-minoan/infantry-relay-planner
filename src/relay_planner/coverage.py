"""Relay-centred terrain coverage grid for interactive map inspection."""

from __future__ import annotations

from math import pi, sqrt
from typing import Any

import numpy as np

from .config import AppConfig
from .models import GeoPoint, ProjectedPoint, antenna_range
from .propagation import INFRASTRUCTURE_DSM_CLEARANCE_M, evaluate_link
from .terrain import TerrainData


DRONE_PLANNER_GRID_SPACING_M = 90.0
EXTENDED_DISPLAY_FACTOR = 2.0


def coverage_grade(margin_db: float) -> str:
    """Map normalized link margin to the user-defined four-colour bands."""
    if margin_db >= 6.0:
        return "very_good"
    if margin_db >= 3.0:
        return "good"
    if margin_db > 0.0:
        return "caution"
    return "disconnected"


def _extended_search_geojson(
    terrain: TerrainData,
    center: ProjectedPoint,
    nominal_radius_m: float,
) -> dict[str, Any]:
    """Gray annulus and diagonal hatching for unverified extended-LOS search."""
    outer_radius = nominal_radius_m * EXTENDED_DISPLAY_FACTOR
    angles = np.linspace(0.0, 2.0 * pi, 97)
    outer_x = center.x + outer_radius * np.cos(angles)
    outer_y = center.y + outer_radius * np.sin(angles)
    inner_x = center.x + nominal_radius_m * np.cos(angles[::-1])
    inner_y = center.y + nominal_radius_m * np.sin(angles[::-1])
    outer_lon, outer_lat = terrain.to_wgs84.transform(outer_x, outer_y)
    inner_lon, inner_lat = terrain.to_wgs84.transform(inner_x, inner_y)
    outer_ring = [[float(x), float(y)] for x, y in zip(outer_lon, outer_lat)]
    inner_ring = [[float(x), float(y)] for x, y in zip(inner_lon, inner_lat)]
    features: list[dict[str, Any]] = [
        {
            "type": "Feature",
            "properties": {"kind": "ring"},
            "geometry": {"type": "Polygon", "coordinates": [outer_ring, inner_ring]},
        }
    ]
    # Parallel projected lines; the coloured nominal grid is drawn above them.
    hatch_offsets = np.arange(
        -sqrt(2.0) * outer_radius,
        sqrt(2.0) * outer_radius + 600.0,
        600.0,
    )
    for offset in hatch_offsets:
        discriminant = 2.0 * outer_radius**2 - offset**2
        if discriminant <= 0.0:
            continue
        root = sqrt(discriminant)
        x1 = (-offset - root) / 2.0
        x2 = (-offset + root) / 2.0
        y1, y2 = x1 + offset, x2 + offset
        lon, lat = terrain.to_wgs84.transform(
            [center.x + x1, center.x + x2],
            [center.y + y1, center.y + y2],
        )
        features.append(
            {
                "type": "Feature",
                "properties": {"kind": "hatch"},
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[float(lon[0]), float(lat[0])], [float(lon[1]), float(lat[1])]],
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def relay_coverage_grid(
    *,
    terrain: TerrainData,
    config: AppConfig,
    relay_geo: GeoPoint,
    antenna: str,
    receiver_height_agl_m: float = 2.0,
) -> dict[str, Any]:
    """Calculate a bounded, clickable display grid for one relay.

    It is intentionally a display grid, not a probability surface.  Each cell
    is classified by the same normalized dB margin used by mission analysis.
    """
    radius = antenna_range(antenna)
    display_radius = radius * EXTENDED_DISPLAY_FACTOR
    relay = terrain.geo_to_projected(relay_geo)
    spacing = DRONE_PLANNER_GRID_SPACING_M
    offsets = np.arange(-radius, radius + spacing * 0.5, spacing)
    gx, gy = np.meshgrid(relay.x + offsets, relay.y + offsets)
    xs = gx.ravel()
    ys = gy.ravel()
    in_circle = (xs - relay.x) ** 2 + (ys - relay.y) ** 2 <= radius**2
    xs, ys = xs[in_circle], ys[in_circle]
    window = terrain.open_window([relay], padding_m=display_radius + spacing)
    _, _, valid = window.sample_xy(xs, ys)

    status: list[str] = []
    margins: list[float | None] = []
    losses: list[float | None] = []
    clutter_losses: list[float | None] = []
    clutter_depths: list[float | None] = []
    distance_losses: list[float | None] = []
    reference_losses: list[float | None] = []
    reasons: list[str] = []
    for x, y, is_valid in zip(xs, ys, valid):
        if not bool(is_valid):
            status.append("nodata")
            margins.append(None)
            losses.append(None)
            clutter_losses.append(None)
            clutter_depths.append(None)
            distance_losses.append(None)
            reference_losses.append(None)
            reasons.append("terrain_nodata")
            continue
        result = evaluate_link(
            window,
            relay,
            ProjectedPoint(float(x), float(y)),
            start_height_agl_m=5.0,
            end_height_agl_m=receiver_height_agl_m,
            nominal_range_m=radius,
            frequency_hz=config.frequency_hz,
            profile_spacing_m=config.profile_spacing_m,
            effective_earth_radius_m=config.effective_earth_radius_m,
            system_margin_db=config.system_margin_db,
            start_clutter_clearance_m=INFRASTRUCTURE_DSM_CLEARANCE_M,
        )
        margin = result.normalized_margin_db
        display_margin = round(margin, 2)
        grade = coverage_grade(display_margin)
        status.append(grade)
        margins.append(display_margin)
        losses.append(round(result.diffraction_loss_db, 2))
        clutter_losses.append(round(result.clutter_loss_db, 2))
        clutter_depths.append(round(result.clutter_depth_m, 1))
        distance_losses.append(round(result.distance_loss_db, 2))
        reference_losses.append(round(result.flat_reference_diffraction_db, 2))
        reasons.append(result.reason)

    half = spacing / 2.0
    corner_x: list[float] = []
    corner_y: list[float] = []
    for x, y in zip(xs, ys):
        corner_x.extend([x - half, x + half, x + half, x - half, x - half])
        corner_y.extend([y - half, y - half, y + half, y + half, y - half])
    corner_lon, corner_lat = terrain.to_wgs84.transform(corner_x, corner_y)
    features = []
    for index in range(len(xs)):
        start = index * 5
        coordinates = [
            [float(corner_lon[pos]), float(corner_lat[pos])]
            for pos in range(start, start + 5)
        ]
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "status": status[index],
                    "margin_db": margins[index],
                    "diffraction_db": losses[index],
                    "terrain_diffraction_db": losses[index],
                    "clutter_loss_db": clutter_losses[index],
                    "clutter_depth_m": clutter_depths[index],
                    "distance_loss_db": distance_losses[index],
                    "reference_diffraction_db": reference_losses[index],
                    "system_margin_db": config.system_margin_db,
                    "reason": reasons[index],
                },
                "geometry": {"type": "Polygon", "coordinates": [coordinates]},
            }
        )
    counts = {key: status.count(key) for key in ("very_good", "good", "caution", "disconnected", "nodata")}
    valid_count = len(status) - counts["nodata"]
    connected_count = counts["very_good"] + counts["good"] + counts["caution"]
    return {
        "relay": {
            "lon": relay_geo.lon,
            "lat": relay_geo.lat,
            "mgrs": terrain.geo_to_mgrs(relay_geo),
            "antenna": antenna,
            "range_m": radius,
            "display_radius_m": display_radius,
        },
        "grid_spacing_m": spacing,
        "receiver_height_agl_m": receiver_height_agl_m,
        "system_margin_db": config.system_margin_db,
        "counts": counts,
        "connected_percent": round(100.0 * connected_count / max(1, valid_count), 1),
        "geojson": {"type": "FeatureCollection", "features": features},
        "extended_geojson": _extended_search_geojson(terrain, relay, radius),
    }
