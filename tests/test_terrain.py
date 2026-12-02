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


def test_dem_registration_shift_puts_grid_points_half_a_cell_west_and_north() -> None:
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
        gx, gy = cx - 45.0, cy + 45.0  # grid point of raw[1, 1] after the fix
        dem, _, valid = window.sample_xy([gx, gx + 45.0, gx + 45.0], [gy, gy, gy - 45.0])
        assert valid.all()
        assert dem[0] == raw[1, 1]
        assert np.isclose(dem[1], (raw[1, 1] + raw[1, 2]) / 2.0)
        assert np.isclose(dem[2], raw[1:3, 1:3].mean())
        # Without the fix the same value sits at the original cell centre.
        raw_window = raw_grid.open_window([ProjectedPoint(cx, cy)], padding_m=500.0)
        dem, _, _ = raw_window.sample_xy([cx], [cy])
        assert dem[0] == raw[1, 1]
        assert np.allclose(window.transform.c - raw_window.transform.c, -45.0)
        assert np.allclose(window.transform.f - raw_window.transform.f, 45.0)
    finally:
        corrected.close()
        raw_grid.close()


def test_bilinear_sampling_grid_points_midpoints_nodata_and_dsm_floor() -> None:
    import numpy as np
    from affine import Affine

    from relay_planner.terrain import TerrainWindow

    nodata = -9999.0
    dem = np.array([[10.0, 20.0, 30.0], [40.0, 50.0, 60.0], [70.0, 80.0, nodata]], dtype=np.float32)
    dsm = np.array([[15.0, 10.0, 35.0], [45.0, 55.0, 65.0], [75.0, 85.0, 95.0]], dtype=np.float32)
    # 90 m cells, upper-left corner (0, 270); grid points are cell centres.
    window = TerrainWindow(dem=dem, dsm=dsm, transform=Affine(90.0, 0.0, 0.0, 0.0, -90.0, 270.0),
                           nodata=nodata, row_offset=0, col_offset=0)
    xs = [45.0, 90.0, 90.0, 180.0, 135.0, 10.0]
    ys = [225.0, 225.0, 180.0, 135.0, 90.0, 225.0]
    d, s, ok = window.sample_xy(xs, ys)
    assert ok.tolist() == [True, True, True, False, False, False]
    assert d[0] == 10.0  # on a grid point
    assert np.isclose(d[1], 15.0)  # halfway between 10 and 20
    assert np.isclose(d[2], 30.0)  # centre of 10, 20, 40, 50
    # DSM 15/10 interpolates to 12.5 and is then lifted to the DEM 15.
    assert np.isclose(s[1], 15.0)
    # (180, 135) touches the NoData grid point, (135, 90) lies on it,
    # and (10, 225) is outside the outer ring of grid points.
    assert np.isnan(d[3]) and np.isnan(d[4]) and np.isnan(d[5])
