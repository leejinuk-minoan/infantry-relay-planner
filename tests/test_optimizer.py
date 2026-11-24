import numpy as np
from types import SimpleNamespace

from relay_planner.models import ProjectedPoint, antenna_range
from relay_planner import optimizer
from relay_planner.optimizer import (
    _candidate_route_rf_utility,
    _coverage_counts,
    _gap_runs,
    _phase_connectivity_for_route,
    _route_phase_weights,
    resample_polyline,
)


def test_route_resampling_preserves_endpoints_and_spacing() -> None:
    x, y, cumulative = resample_polyline(
        [ProjectedPoint(0.0, 0.0), ProjectedPoint(1_000.0, 0.0)],
        90.0,
    )
    assert x[0] == 0.0
    assert x[-1] == 1_000.0
    assert y[-1] == 0.0
    assert cumulative[-1] == 1_000.0
    assert np.max(np.diff(cumulative)) <= 90.0


def test_gap_runs_group_contiguous_failures() -> None:
    connected = np.asarray([True, False, False, True, False])
    assert _gap_runs(connected) == [(1, 2), (4, 4)]


def test_antenna_ranges_are_hard_limits() -> None:
    assert antenna_range("short") == 4_000.0
    assert antenna_range("long") == 8_000.0


def test_route_phase_weights_use_each_units_distance_thirds() -> None:
    unit_slices = [
        {
            "start": 0,
            "end": 7,
            "cumulative": np.asarray([0.0, 100.0, 200.0, 300.0, 400.0, 500.0, 600.0]),
        },
        {
            "start": 7,
            "end": 11,
            "cumulative": np.asarray([0.0, 100.0, 200.0, 300.0]),
        },
    ]
    weights = _route_phase_weights(unit_slices, 11)
    assert np.allclose(weights[:7], [0.7, 0.7, 1.0, 1.0, 1.5, 1.5, 1.5])
    assert np.allclose(weights[7:], [0.7, 1.0, 1.5, 1.5])


def test_weighted_coverage_prefers_rear_route_point() -> None:
    utility = _coverage_counts(
        np.asarray([0.0, 1_000.0]),
        np.asarray([0.0, 0.0]),
        np.asarray([0.0, 1_000.0]),
        np.asarray([0.0, 0.0]),
        np.asarray([True, True]),
        100.0,
        np.asarray([0.7, 1.5]),
    )
    assert np.allclose(utility, [0.7, 1.5])


def test_phase_connectivity_reports_actual_distance_thirds() -> None:
    summary = _phase_connectivity_for_route(
        np.asarray([True, False, True, False, True, True]),
        np.asarray([0.0, 100.0, 200.0, 300.0, 400.0, 500.0]),
    )
    assert summary["front"]["connected_percent"] == 50.0
    assert summary["middle"]["connected_percent"] == 50.0
    assert summary["rear"]["connected_percent"] == 100.0


def test_rf_utility_counts_only_actually_connected_weighted_points(monkeypatch) -> None:
    def fake_evaluate_link(_terrain, start, _end, **_kwargs):
        return SimpleNamespace(
            connected=start.x >= 1_000.0,
            normalized_margin_db=6.0 if start.x >= 1_000.0 else -10.0,
        )

    monkeypatch.setattr(optimizer, "evaluate_link", fake_evaluate_link)
    connected_weight, margin_utility, connected_count = _candidate_route_rf_utility(
        terrain_window=object(),
        candidate_index=3,
        candidate_point=ProjectedPoint(500.0, 0.0),
        route_x=np.asarray([0.0, 1_000.0]),
        route_y=np.asarray([0.0, 0.0]),
        route_indices=np.asarray([0, 1]),
        route_weights=np.asarray([0.7, 1.5]),
        antenna="long",
        config=SimpleNamespace(
            frequency_hz=30_000_000.0,
            profile_spacing_m=90.0,
            effective_earth_radius_m=8_500_000.0,
            system_margin_db=0.0,
        ),
        link_cache={},
    )
    assert connected_count == 1
    assert connected_weight == 1.5
    assert margin_utility == 9.0


def test_local_summit_points_find_peak_between_grid_points() -> None:
    from rasterio.transform import from_origin

    from relay_planner.optimizer import _local_summit_points
    from relay_planner.terrain import TerrainWindow

    dem = np.full((20, 20), 100.0, dtype=np.float32)
    dem[8, 11] = 400.0  # summit two cells from the grid point
    dem[0, 0] = -9999.0  # NoData never wins
    window = TerrainWindow(
        dem=dem,
        dsm=dem.copy(),
        transform=from_origin(0.0, 1_800.0, 90.0, 90.0),
        nodata=-9999.0,
        row_offset=0,
        col_offset=0,
    )
    grid_x = np.asarray([9 * 90.0 + 45.0, 9 * 90.0 + 45.0])
    grid_y = np.asarray([1_800.0 - (9 * 90.0 + 45.0), 1_800.0 - (9 * 90.0 + 45.0)])
    xs, ys, dems, _ = _local_summit_points(window, grid_x, grid_y, radius_m=270.0)
    assert len(xs) == 1  # duplicates collapse
    assert dems[0] == 400.0
    assert xs[0] == 11 * 90.0 + 45.0
    assert ys[0] == 1_800.0 - (8 * 90.0 + 45.0)
