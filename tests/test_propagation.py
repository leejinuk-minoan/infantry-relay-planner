from math import isclose

import numpy as np

from relay_planner.models import ProjectedPoint
from relay_planner.propagation import (
    bounded_clutter_loss_db,
    bullington_loss_db,
    evaluate_link,
    knife_edge_loss_db,
)


def test_clear_knife_edge_has_no_loss() -> None:
    assert knife_edge_loss_db(-0.78) == 0.0
    assert knife_edge_loss_db(-2.0) == 0.0


def test_grazing_knife_edge_is_about_six_db() -> None:
    assert isclose(knife_edge_loss_db(0.0), 6.03, abs_tol=0.1)


def test_obstruction_loss_increases_with_v() -> None:
    assert knife_edge_loss_db(2.0) > knife_edge_loss_db(1.0) > knife_edge_loss_db(0.0)


class _FlatTerrain:
    def profile(self, start, end, spacing_m):
        distance = float(np.hypot(end.x - start.x, end.y - start.y))
        count = max(3, int(np.ceil(distance / spacing_m)) + 1)
        distances = np.linspace(0.0, distance, count)
        xs = np.linspace(start.x, end.x, count)
        ys = np.linspace(start.y, end.y, count)
        ground = np.zeros(count)
        return distances, ground, ground, xs, ys


def test_flat_nominal_range_is_zero_margin_after_reference_normalization() -> None:
    result = evaluate_link(
        _FlatTerrain(),
        ProjectedPoint(0.0, 0.0),
        ProjectedPoint(8_000.0, 0.0),
        start_height_agl_m=2.0,
        end_height_agl_m=5.0,
        nominal_range_m=8_000.0,
    )
    assert result.connected
    assert isclose(result.normalized_margin_db, 0.0, abs_tol=1e-9)


def test_flat_short_path_has_positive_normalized_margin() -> None:
    result = evaluate_link(
        _FlatTerrain(),
        ProjectedPoint(0.0, 0.0),
        ProjectedPoint(2_000.0, 0.0),
        start_height_agl_m=2.0,
        end_height_agl_m=5.0,
        nominal_range_m=8_000.0,
    )
    assert result.connected
    assert result.normalized_margin_db > 0.0


class _HighToHighTerrain(_FlatTerrain):
    def profile(self, start, end, spacing_m):
        distances, dem, dsm, xs, ys = super().profile(start, end, spacing_m)
        dem[0] = dem[-1] = 1_000.0
        dsm[0] = dsm[-1] = 1_000.0
        return distances, dem, dsm, xs, ys


def test_clear_high_to_high_path_can_use_saved_flat_diffraction_margin() -> None:
    result = evaluate_link(
        _HighToHighTerrain(),
        ProjectedPoint(0.0, 0.0),
        ProjectedPoint(12_000.0, 0.0),
        start_height_agl_m=5.0,
        end_height_agl_m=5.0,
        nominal_range_m=8_000.0,
    )
    assert result.connected
    assert result.reason == "connected_extended_los"


def test_clutter_is_bounded_and_separate_from_terrain_diffraction() -> None:
    distances = np.linspace(0.0, 2_000.0, 23)
    dem = np.zeros(23)
    dsm = np.full(23, 12.0)
    loss, depth = bounded_clutter_loss_db(
        distances,
        dem,
        dsm,
        5.0,
        2.0,
        effective_earth_radius_m=8_500_000.0,
    )
    assert depth > 0.0
    assert 0.0 < loss <= 6.0


def test_mid_path_proxy_clutter_is_not_misused_as_terminal_woodland() -> None:
    distances = np.linspace(0.0, 2_000.0, 23)
    dem = np.zeros(23)
    dsm = np.zeros(23)
    dsm[9:14] = 12.0
    loss, depth = bounded_clutter_loss_db(
        distances,
        dem,
        dsm,
        5.0,
        2.0,
        effective_earth_radius_m=8_500_000.0,
    )
    assert loss == 0.0
    assert depth == 0.0


def test_infrastructure_clearance_ignores_first_300m_of_terminal_clutter() -> None:
    distances = np.arange(0.0, 1_001.0, 100.0)
    dem = np.zeros(len(distances))
    dsm = np.zeros(len(distances))
    dsm[:6] = 12.0
    full_loss, full_depth = bounded_clutter_loss_db(
        distances,
        dem,
        dsm,
        5.0,
        2.0,
        effective_earth_radius_m=8_500_000.0,
    )
    cleared_loss, cleared_depth = bounded_clutter_loss_db(
        distances,
        dem,
        dsm,
        5.0,
        2.0,
        effective_earth_radius_m=8_500_000.0,
        start_clearance_m=300.0,
    )
    assert full_depth == 600.0
    assert cleared_depth == 200.0
    assert 0.0 < cleared_loss < full_loss


def test_link_entirely_inside_infrastructure_clearance_has_no_dsm_loss() -> None:
    distances = np.arange(0.0, 301.0, 100.0)
    dem = np.zeros(len(distances))
    dsm = np.full(len(distances), 12.0)
    loss, depth = bounded_clutter_loss_db(
        distances,
        dem,
        dsm,
        5.0,
        2.0,
        effective_earth_radius_m=8_500_000.0,
        start_clearance_m=300.0,
    )
    assert loss == 0.0
    assert depth == 0.0


def test_bullington_single_obstacle_matches_p526_equation_57() -> None:
    wavelength = 299_792_458.0 / 30_000_000.0
    target_v = 1.0
    obstacle_height = target_v / np.sqrt(0.002 * 10.0 / (wavelength * 5.0 * 5.0))
    luc = knife_edge_loss_db(target_v)
    expected = luc + (1.0 - np.exp(-luc / 6.0)) * (10.0 + 0.02 * 10.0)
    actual, _ = bullington_loss_db(
        np.asarray([0.0, 5_000.0, 10_000.0]),
        np.asarray([0.0, obstacle_height, 0.0]),
        0.0,
        0.0,
        frequency_hz=30_000_000.0,
        effective_earth_radius_m=1e30,
    )
    assert isclose(actual, expected, abs_tol=0.05)


def test_system_margin_shifts_every_link_by_the_same_db() -> None:
    kwargs = dict(start_height_agl_m=2.0, end_height_agl_m=5.0, nominal_range_m=8_000.0)
    base = evaluate_link(_FlatTerrain(), ProjectedPoint(0.0, 0.0), ProjectedPoint(10_000.0, 0.0), **kwargs)
    relaxed = evaluate_link(
        _FlatTerrain(), ProjectedPoint(0.0, 0.0), ProjectedPoint(10_000.0, 0.0), system_margin_db=7.5, **kwargs
    )
    assert not base.connected
    assert relaxed.connected
    assert isclose(relaxed.normalized_margin_db - base.normalized_margin_db, 7.5, abs_tol=1e-9)
    assert relaxed.system_margin_db == 7.5
    strict = evaluate_link(
        _FlatTerrain(), ProjectedPoint(0.0, 0.0), ProjectedPoint(8_000.0, 0.0), system_margin_db=-0.1, **kwargs
    )
    assert not strict.connected  # a negative reserve fails even the flat nominal range
