from relay_planner.config import AppConfig
from relay_planner.models import GeoPoint
from relay_planner.terrain import TerrainData


def test_canonical_terrain_metadata_and_mgrs_roundtrip() -> None:
    config = AppConfig.from_environment()
    terrain = TerrainData(config.dem_path, config.dsm_path)
    try:
        metadata = terrain.public_metadata()
        assert metadata["crs"] == "EPSG:5179"
        assert metadata["resolution_m"] == [90.0, 90.0]
        point = GeoPoint(127.0, 37.0)
        encoded = terrain.geo_to_mgrs(point)
        decoded = terrain.mgrs_to_geo(encoded)
        assert abs(decoded.lon - point.lon) < 0.0001
        assert abs(decoded.lat - point.lat) < 0.0001
    finally:
        terrain.close()



def test_typed_mgrs_round_trips_unchanged_and_bad_input_is_rejected() -> None:
    import pytest

    config = AppConfig.from_environment()
    terrain = TerrainData(config.dem_path, config.dsm_path)
    try:
        for value in ("52SCF3206302371", "52SDG2773293518"):
            assert terrain.geo_to_mgrs(terrain.mgrs_to_geo(value)) == value
        assert terrain.geo_to_mgrs(terrain.mgrs_to_geo("52S CF 32063 02371")) == "52SCF3206302371"
        for bad in ("abc", "52SCF320630237"):
            with pytest.raises(ValueError):
                terrain.mgrs_to_geo(bad)
    finally:
        terrain.close()


def test_dem_registration_shift_moves_values_half_a_cell_west_and_north() -> None:
    import numpy as np
    import rasterio

    from relay_planner.models import ProjectedPoint
    from relay_planner.terrain import DEM_REGISTRATION_SHIFT_M

    assert DEM_REGISTRATION_SHIFT_M == (-45.0, 45.0)
    config = AppConfig.from_environment()
    corrected = TerrainData(config.dem_path, config.dsm_path)
    raw_grid = TerrainData(config.dem_path, config.dsm_path, registration_shift_m=(0.0, 0.0))
    try:
        assert corrected.public_metadata()["registration_shift_m"] == [-45.0, 45.0]
        # A mountain cell (1st field-test area) whose neighbours differ.
        centre = corrected.geo_to_projected(corrected.mgrs_to_geo("52SDG3018094817"))
        with rasterio.open(config.dem_path) as src:
            row, col = src.index(centre.x, centre.y)
            raw = src.read(1, window=((row - 1, row + 2), (col - 1, col + 2))).astype(float)
            cx, cy = src.transform * (col + 0.5, row + 0.5)
        assert raw[1, 1] != raw[1, 2] and raw[1, 1] != raw[0, 1]
        window = corrected.open_window([ProjectedPoint(cx, cy)], padding_m=500.0)
        moved_x, moved_y = cx - 45.0, cy + 45.0
        for dx, dy in ((0, 0), (-30, 30), (30, -30), (-30, -30), (30, 30)):
            dem, _, valid = window.sample_xy([moved_x + dx], [moved_y + dy])
            assert bool(valid[0]) and dem[0] == raw[1, 1]
        # 60 m east of the moved centre is the next original column.
        dem, _, _ = window.sample_xy([moved_x + 60.0], [moved_y])
        assert dem[0] == raw[1, 2]
        # Without the correction the original cell centre still reads that value.
        raw_window = raw_grid.open_window([ProjectedPoint(cx, cy)], padding_m=500.0)
        dem, _, _ = raw_window.sample_xy([cx], [cy])
        assert dem[0] == raw[1, 1]
        assert np.allclose(window.transform.c - raw_window.transform.c, -45.0)
        assert np.allclose(window.transform.f - raw_window.transform.f, 45.0)
    finally:
        corrected.close()
        raw_grid.close()
