import numpy as np

from relay_planner import optimizer
from relay_planner.optimizer import RoadCandidates, _choose_road_candidate
from relay_planner.roads import (
    CLASS_FARM_TRACK,
    CLASS_FOREST_TRACK,
    CLASS_VEHICLE,
    RoadInfo,
    RoadNetwork,
    RoadSegments,
    road_tier,
)


def _segments(rows):
    """rows: (ax, ay, bx, by, class, kind)"""
    arr = list(zip(*rows))
    return RoadSegments(
        np.asarray(arr[0], dtype=float),
        np.asarray(arr[1], dtype=float),
        np.asarray(arr[2], dtype=float),
        np.asarray(arr[3], dtype=float),
        np.asarray(arr[4], dtype=np.int8),
        np.asarray(arr[5], dtype=object),
    )


def test_road_tiers_are_5_10_20_30_m_from_the_edge() -> None:
    tiers = road_tier(np.asarray([0.0, 5.0, 5.1, 10.0, 19.9, 30.0, 30.1]))
    assert tiers.tolist() == [1, 1, 2, 2, 3, 4, 0]


def test_nearest_measures_from_estimated_road_edge() -> None:
    # residential half width 3 m, track half width 1.5 m
    segments = _segments(
        [
            (0.0, 0.0, 1_000.0, 0.0, CLASS_VEHICLE, "residential"),
            (0.0, 500.0, 1_000.0, 500.0, CLASS_FOREST_TRACK, "track"),
        ]
    )
    info = segments.nearest([500.0, 500.0, 500.0, 500.0], [5.0, -12.0, 480.0, 3_000.0])
    assert np.allclose(info.edge_distance_m[:3], [2.0, 9.0, 18.5])
    assert info.tier.tolist() == [1, 2, 3, 0]
    assert info.road_class.tolist() == [CLASS_VEHICLE, CLASS_VEHICLE, CLASS_FOREST_TRACK, 0]
    assert info.describe(0)["class_name"] == "차량도로"
    assert info.describe(2)["class_name"] == "임도"
    assert info.describe(3)["edge_distance_m"] is None


def test_nearest_is_exact_across_bucket_borders() -> None:
    segments = _segments([(-5_000.0, 199.0, 5_000.0, 199.0, CLASS_FARM_TRACK, "track")])
    xs = np.linspace(-4_000.0, 4_000.0, 41)
    info = segments.nearest(xs, np.full(len(xs), 260.0))
    assert np.allclose(info.edge_distance_m, 61.0 - 1.5)
    assert np.all(info.road_class == CLASS_FARM_TRACK)


def test_roadside_candidates_cover_every_tier() -> None:
    segments = _segments([(0.0, 0.0, 2_000.0, 0.0, CLASS_VEHICLE, "secondary")])
    xs, ys, tiers = segments.roadside_candidates(90.0, 1_000, lambda x, y: np.ones(len(x), dtype=bool))
    assert set(tiers.tolist()) == {1, 2, 3, 4}
    actual = segments.nearest(xs, ys)
    assert np.array_equal(actual.tier, tiers)


def test_road_network_index_round_trip(tmp_path) -> None:
    path = tmp_path / "roads.npz"
    vx = (np.asarray([0.0, 100.0, 200.0, 10_000.0, 10_100.0]) * 10).astype(np.int32)
    vy = (np.asarray([0.0, 0.0, 0.0, 10_000.0, 10_000.0]) * 10).astype(np.int32)
    np.savez_compressed(
        path,
        vx=vx,
        vy=vy,
        line_start=np.asarray([0, 3, 5]),
        line_kind=np.asarray([8, 9], dtype=np.uint8),
        line_class=np.asarray([CLASS_VEHICLE, CLASS_FARM_TRACK], dtype=np.uint8),
        kinds=np.asarray(
            ["motorway", "trunk", "primary", "secondary", "tertiary", "unclassified",
             "residential", "living_street", "service", "track"]
        ),
        cell_size_m=np.float64(5_000.0),
        cell_origin=np.asarray([0.0, 0.0]),
        cell_shape=np.asarray([3, 3]),
        cell_start=np.asarray([0, 1, 1, 1, 1, 1, 1, 1, 2, 2]),
        max_line_extent_m=np.float64(200.0),
    )
    network = RoadNetwork(path)
    near = network.segments(-50.0, -50.0, 300.0, 50.0)
    assert len(near) > 0 and set(near.kind.tolist()) == {"service"}
    far = network.segments(9_900.0, 9_900.0, 10_200.0, 10_100.0)
    assert set(far.kind.tolist()) == {"track"}


def _road_candidates(tiers, classes):
    count = len(tiers)
    distances = np.asarray([{1: 2.0, 2: 8.0, 3: 15.0, 4: 25.0, 0: 400.0}[t] for t in tiers])
    return RoadCandidates(
        np.arange(count, dtype=float),
        np.zeros(count),
        np.zeros(count),
        np.zeros(count),
        RoadInfo(distances, distances, np.asarray(classes, dtype=np.int8), np.full(count, "x", dtype=object)),
    )


def _run_chooser(monkeypatch, road, viable):
    calls = []

    def fake_choose(**kwargs):
        subset_x = kwargs["cand_x"]
        calls.append((subset_x.copy(), kwargs["candidate_bonus"].copy()))
        for local, x in enumerate(subset_x):
            if int(x) in viable:
                return local, "command", "CP", None
        return None

    monkeypatch.setattr(optimizer, "_choose_connected_candidate", fake_choose)
    result = _choose_road_candidate(
        terrain_window=None,
        road_candidates=road,
        used=np.zeros(len(road.x), dtype=bool),
        route_x=np.zeros(1),
        route_y=np.zeros(1),
        uncovered=np.ones(1, dtype=bool),
        antenna="long",
        network=[],
        config=None,
        elevation_weight=1.0,
        progress_weight=1.0,
        route_weights=np.ones(1),
        link_caches={},
    )
    return result, calls


def test_distance_tier_beats_road_class(monkeypatch) -> None:
    # index: 0 farm road at 5 m tier, 1 vehicle road at 10 m tier
    road = _road_candidates([1, 2], [CLASS_FARM_TRACK, CLASS_VEHICLE])
    result, calls = _run_chooser(monkeypatch, road, viable={0, 1})
    assert result[0] == 0
    assert len(calls) == 1


def test_tiers_escalate_in_order_then_fallback(monkeypatch) -> None:
    road = _road_candidates([1, 2, 3, 4, 0], [CLASS_VEHICLE] * 5)
    result, calls = _run_chooser(monkeypatch, road, viable={3})
    assert result[0] == 3
    assert [c[0].tolist() for c in calls] == [[0.0], [1.0], [2.0], [3.0]]
    result, calls = _run_chooser(monkeypatch, road, viable={4})
    assert result[0] == 4
    assert len(calls) == 5


def test_class_bonus_orders_vehicle_forest_farm(monkeypatch) -> None:
    road = _road_candidates([1, 1, 1], [CLASS_VEHICLE, CLASS_FOREST_TRACK, CLASS_FARM_TRACK])
    _, calls = _run_chooser(monkeypatch, road, viable={0})
    bonus = calls[0][1]
    assert bonus[0] > bonus[1] > bonus[2]


def test_fallback_penalises_distance_to_road() -> None:
    road = _road_candidates([0, 0], [CLASS_VEHICLE, CLASS_VEHICLE])
    road.info.edge_distance_m[:] = [100.0, 600.0]
    bonus = road.fallback_bonus()
    assert bonus[0] > bonus[1]


def test_empty_segments_report_no_road() -> None:
    empty = np.zeros(0, dtype=float)
    segments = RoadSegments(empty, empty, empty, empty, np.zeros(0, dtype=np.int8), np.asarray([], dtype="<U13"))
    info = segments.nearest([1_000.0], [2_000.0])
    assert info.road_class[0] == 0
