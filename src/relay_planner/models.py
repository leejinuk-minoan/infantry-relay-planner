"""Small immutable model objects used across the planner."""

from __future__ import annotations

from dataclasses import dataclass


ANTENNA_RANGES_M = {"short": 4_000.0, "long": 8_000.0}


@dataclass(frozen=True)
class GeoPoint:
    lon: float
    lat: float


@dataclass(frozen=True)
class ProjectedPoint:
    x: float
    y: float


@dataclass(frozen=True)
class LinkResult:
    connected: bool
    distance_m: float
    diffraction_loss_db: float
    normalized_margin_db: float
    dominant_x: float | None = None
    dominant_y: float | None = None
    reason: str = ""
    distance_loss_db: float = 0.0
    flat_reference_diffraction_db: float = 0.0
    terrain_diffraction_loss_db: float = 0.0
    clutter_loss_db: float = 0.0
    clutter_depth_m: float = 0.0
    system_margin_db: float = 0.0


def antenna_range(name: str) -> float:
    try:
        return ANTENNA_RANGES_M[name]
    except KeyError as exc:
        raise ValueError(f"지원하지 않는 안테나 종류입니다: {name}") from exc
