"""Normalized VHF terrain diffraction model derived from ITU-R P.526.

The published 4/8 km flat-terrain ranges are used as the link-budget
calibration point.  Terrain is handled with the Bullington construction so
that a path with several obstacles is not reduced to whichever sampled cell
happens to have the largest knife-edge parameter.
"""

from __future__ import annotations

from functools import lru_cache
from math import log10, sqrt

import numpy as np

from .models import LinkResult, ProjectedPoint
from .terrain import TerrainWindow


SPEED_OF_LIGHT_M_S = 299_792_458.0
CLUTTER_HEIGHT_THRESHOLD_M = 1.5
CLUTTER_SPECIFIC_ATTENUATION_DB_M = 0.02
CLUTTER_MAX_ATTENUATION_DB = 6.0
INFRASTRUCTURE_DSM_CLEARANCE_M = 300.0


def knife_edge_loss_db(v: float) -> float:
    """ITU-R knife-edge loss approximation J(v)."""
    if v <= -0.78:
        return 0.0
    return 6.9 + 20.0 * log10(sqrt((v - 0.1) ** 2 + 1.0) + v - 0.1)


def bullington_loss_db(
    distances_m: np.ndarray,
    surface_msl_m: np.ndarray,
    start_msl_m: float,
    end_msl_m: float,
    *,
    frequency_hz: float,
    effective_earth_radius_m: float,
) -> tuple[float, int | None]:
    """Return P.526 Bullington diffraction loss and a diagnostic index.

    This implements the general-path Bullington construction (P.526-16,
    section 4.5.1).  The complete spherical-earth correction is deliberately
    not added because the operational paths are short (nominally 4/8 km).
    """
    if len(distances_m) <= 2:
        return 0.0, None
    total_km = float(distances_m[-1]) / 1000.0
    di_km = np.asarray(distances_m[1:-1], dtype=float) / 1000.0
    if total_km <= 0.0 or np.any(di_km <= 0.0) or np.any(di_km >= total_km):
        return 0.0, None
    hi = np.asarray(surface_msl_m[1:-1], dtype=float)
    ce_km = 1_000.0 / effective_earth_radius_m
    curved_hi = hi + 500.0 * ce_km * di_km * (total_km - di_km)
    stim_values = (curved_hi - start_msl_m) / di_km
    stim_index = int(np.argmax(stim_values))
    stim = float(stim_values[stim_index])
    str_line = (end_msl_m - start_msl_m) / total_km
    wavelength_m = SPEED_OF_LIGHT_M_S / frequency_hz

    if stim < str_line:
        line = (
            start_msl_m * (total_km - di_km) + end_msl_m * di_km
        ) / total_km
        clearance = curved_hi - line
        v_values = clearance * np.sqrt(
            0.002 * total_km / (wavelength_m * di_km * (total_km - di_km))
        )
        local_index = int(np.argmax(v_values))
        luc = knife_edge_loss_db(float(v_values[local_index]))
        diagnostic_index = local_index + 1
    else:
        srim_values = (curved_hi - end_msl_m) / (total_km - di_km)
        srim = float(np.max(srim_values))
        denominator = stim + srim
        if denominator <= 0.0:
            return 0.0, None
        db_km = float(np.clip((end_msl_m - start_msl_m + srim * total_km) / denominator, 1e-6, total_km - 1e-6))
        bullington_height = start_msl_m + stim * db_km
        los_height = (
            start_msl_m * (total_km - db_km) + end_msl_m * db_km
        ) / total_km
        vb = (bullington_height - los_height) * sqrt(
            0.002 * total_km / (wavelength_m * db_km * (total_km - db_km))
        )
        luc = knife_edge_loss_db(vb)
        diagnostic_index = int(np.argmin(np.abs(di_km - db_km))) + 1

    # P.526 Eq. (57): Bullington loss for the actual profile.
    loss = luc + (1.0 - np.exp(-luc / 6.0)) * (10.0 + 0.02 * total_km)
    return float(max(0.0, loss)), diagnostic_index


@lru_cache(maxsize=64)
def _flat_reference_diffraction_db(
    nominal_range_m: float,
    start_height_agl_m: float,
    end_height_agl_m: float,
    frequency_hz: float,
    profile_spacing_m: float,
    effective_earth_radius_m: float,
) -> float:
    """Diffraction already implicit in the published flat-terrain range."""
    count = max(3, int(np.ceil(nominal_range_m / profile_spacing_m)) + 1)
    distances = np.linspace(0.0, nominal_range_m, count)
    flat_surface = np.zeros(count, dtype=float)
    loss, _ = bullington_loss_db(
        distances,
        flat_surface,
        start_height_agl_m,
        end_height_agl_m,
        frequency_hz=frequency_hz,
        effective_earth_radius_m=effective_earth_radius_m,
    )
    return loss


def bounded_clutter_loss_db(
    distances_m: np.ndarray,
    dem_msl_m: np.ndarray,
    dsm_msl_m: np.ndarray,
    start_msl_m: float,
    end_msl_m: float,
    *,
    effective_earth_radius_m: float,
    start_clearance_m: float = 0.0,
    end_clearance_m: float = 0.0,
) -> tuple[float, float]:
    """Return a bounded P.833-inspired excess clutter loss.

    The available DSM is a 90 m heuristic proxy and cannot reliably identify
    species or building material.  It is therefore not used as terrain.  Only
    contiguous clutter at the two terminals contributes penetration depth.
    Applying the terminal-in-woodland formula to every disconnected DSM cell
    made almost every long path saturate at the maximum loss.
    """
    if len(distances_m) <= 2:
        return 0.0, 0.0
    total = float(distances_m[-1])
    d1 = distances_m
    line = start_msl_m + (end_msl_m - start_msl_m) * (d1 / total)
    earth_bulge = d1 * (total - d1) / (2.0 * effective_earth_radius_m)
    clutter_height = np.maximum(0.0, dsm_msl_m - dem_msl_m)
    intersects = (
        (clutter_height >= CLUTTER_HEIGHT_THRESHOLD_M)
        & (dsm_msl_m + earth_bulge > line)
    )
    if start_clearance_m > 0.0:
        intersects &= distances_m > start_clearance_m
    if end_clearance_m > 0.0:
        intersects &= (total - distances_m) > end_clearance_m
    if not np.any(intersects):
        return 0.0, 0.0
    # Command posts and relays can declare a local DSM exclusion zone.  The
    # ignored samples do not contribute loss, but contiguous clutter beyond
    # the exclusion boundary still does.
    start_index = (
        int(np.searchsorted(distances_m, start_clearance_m, side="right"))
        if start_clearance_m > 0.0
        else 0
    )
    end_limit = (
        int(np.searchsorted(distances_m, total - end_clearance_m, side="left"))
        if end_clearance_m > 0.0
        else len(intersects)
    )
    start_count = 0
    for value in intersects[start_index:]:
        if not bool(value):
            break
        start_count += 1
    end_count = 0
    for value in intersects[:end_limit][::-1]:
        if not bool(value):
            break
        end_count += 1
    terminal_count = min(int(np.count_nonzero(intersects)), start_count + end_count)
    if terminal_count == 0:
        return 0.0, 0.0
    sample_length = total / max(1, len(distances_m) - 1)
    depth_m = float(terminal_count * sample_length)
    loss = CLUTTER_MAX_ATTENUATION_DB * (
        1.0
        - np.exp(
            -depth_m
            * CLUTTER_SPECIFIC_ATTENUATION_DB_M
            / CLUTTER_MAX_ATTENUATION_DB
        )
    )
    return float(loss), depth_m


def evaluate_link(
    terrain: TerrainWindow,
    start: ProjectedPoint,
    end: ProjectedPoint,
    *,
    start_height_agl_m: float,
    end_height_agl_m: float,
    nominal_range_m: float,
    frequency_hz: float = 30_000_000.0,
    profile_spacing_m: float = 90.0,
    effective_earth_radius_m: float = 8_500_000.0,
    start_clutter_clearance_m: float = 0.0,
    end_clutter_clearance_m: float = 0.0,
    system_margin_db: float = 0.0,
) -> LinkResult:
    distance = float(np.hypot(end.x - start.x, end.y - start.y))
    if distance <= 0.0:
        return LinkResult(True, 0.0, 0.0, 99.0, reason="same_location")
    distances, dem, dsm, xs, ys = terrain.profile(start, end, profile_spacing_m)
    if np.any(~np.isfinite(dem)) or np.any(~np.isfinite(dsm)):
        return LinkResult(False, distance, 0.0, -99.0, reason="terrain_nodata")
    start_msl = float(dem[0] + start_height_agl_m)
    end_msl = float(dem[-1] + end_height_agl_m)
    # Terrain diffraction uses bare-earth DEM.  The heuristic DSM is handled
    # once as a separate bounded clutter term below.
    diffraction, dominant_index = bullington_loss_db(
        distances,
        dem,
        start_msl,
        end_msl,
        frequency_hz=frequency_hz,
        effective_earth_radius_m=effective_earth_radius_m,
    )
    flat_reference = _flat_reference_diffraction_db(
        float(nominal_range_m),
        float(start_height_agl_m),
        float(end_height_agl_m),
        float(frequency_hz),
        float(profile_spacing_m),
        float(effective_earth_radius_m),
    )
    clutter_loss, clutter_depth = bounded_clutter_loss_db(
        distances,
        dem,
        dsm,
        start_msl,
        end_msl,
        effective_earth_radius_m=effective_earth_radius_m,
        start_clearance_m=start_clutter_clearance_m,
        end_clearance_m=end_clutter_clearance_m,
    )
    distance_loss = 20.0 * log10(nominal_range_m / distance)
    margin = (
        distance_loss
        + flat_reference
        - diffraction
        - clutter_loss
        + system_margin_db
    )
    connected = margin >= 0.0
    return LinkResult(
        connected=connected,
        distance_m=distance,
        diffraction_loss_db=diffraction,
        normalized_margin_db=margin,
        dominant_x=None if dominant_index is None else float(xs[dominant_index]),
        dominant_y=None if dominant_index is None else float(ys[dominant_index]),
        reason=(
            "connected_extended_los"
            if connected and distance > nominal_range_m
            else "connected"
            if connected
            else "diffraction_margin_below_zero"
        ),
        distance_loss_db=distance_loss,
        flat_reference_diffraction_db=flat_reference,
        terrain_diffraction_loss_db=diffraction,
        clutter_loss_db=clutter_loss,
        clutter_depth_m=clutter_depth,
        system_margin_db=system_margin_db,
    )
