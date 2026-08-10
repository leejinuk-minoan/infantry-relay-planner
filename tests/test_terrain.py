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

