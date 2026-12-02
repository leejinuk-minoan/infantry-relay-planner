"""Application configuration and data paths (project ``data`` folder)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import sys


PROJECT_DATA = Path(__file__).resolve().parents[2] / "data"
DEFAULT_DEM = PROJECT_DATA / "south_korea_dem_90m_epsg5179_alltiles.tif"
DEFAULT_DSM = PROJECT_DATA / "south_korea_temporary_dsm_gap_filled_90m_epsg5179.tif"
DEFAULT_BASEMAP = PROJECT_DATA / "south-korea.pmtiles"
DEFAULT_ROADS = PROJECT_DATA / "south_korea_roads_epsg5179.npz"

# Equipment reserve fitted to the 1st field test (2026-11-24, 80 links) with
# the 90 m DEM/DSM half-cell registration fix and bilinear sampling
# (2026-12-02); see app.js.
DEFAULT_SYSTEM_MARGIN_DB = 17.0

EXPECTED_SHA256 = {
    "dem": "9142905a2f77cfef14ebe6bc3a1ffec169baa18003db03411996d00854271fe2",
    "dsm": "10aa575dd0f9f1b0c423fc8c693332a5ffc7f5e10263b5bafd673585988b5f7f",
    "basemap": "d47207a2cba604fdf7cf80ca211e818c82e5992f3136d8570c3411a4e022c804",
}


def packaged_data_paths() -> tuple[Path, Path, Path, Path] | None:
    """Return data files placed beside a frozen desktop executable."""
    if not getattr(sys, "frozen", False):
        return None
    data_root = Path(sys.executable).resolve().parent / "data"
    return (
        data_root / "south_korea_dem_90m_epsg5179_alltiles.tif",
        data_root / "south_korea_temporary_dsm_gap_filled_90m_epsg5179.tif",
        data_root / "south-korea.pmtiles",
        data_root / "south_korea_roads_epsg5179.npz",
    )


@dataclass(frozen=True)
class AppConfig:
    dem_path: Path
    dsm_path: Path
    basemap_path: Path
    roads_path: Path | None = None
    host: str = "127.0.0.1"
    port: int = 63821
    frequency_hz: float = 30_000_000.0
    profile_spacing_m: float = 90.0
    candidate_spacing_m: float = 450.0
    effective_earth_radius_m: float = 8_500_000.0
    # Equipment reserve added to every normalized link margin (0 = the flat
    # 4/8 km nominal range is the exact limit).  Set per request from the UI.
    # Default +17.0 dB: 1st field test (2026-11-24, 80 links) refitted after
    # the DEM half-cell registration fix with bilinear sampling (centre of the
    # balanced-accuracy maximum 16.5~17.6; 67/80 hits, 5 dangerous misses).
    # Previously +19.3 dB (nearest cell) and +13.9 dB (before the fix).
    system_margin_db: float = DEFAULT_SYSTEM_MARGIN_DB

    @classmethod
    def from_environment(cls) -> "AppConfig":
        packaged = packaged_data_paths()
        default_dem, default_dsm, default_basemap, default_roads = (
            packaged
            if packaged is not None
            else (DEFAULT_DEM, DEFAULT_DSM, DEFAULT_BASEMAP, DEFAULT_ROADS)
        )
        return cls(
            dem_path=Path(os.environ.get("RELAY_PLANNER_DEM", default_dem)),
            dsm_path=Path(os.environ.get("RELAY_PLANNER_DSM", default_dsm)),
            basemap_path=Path(
                os.environ.get("RELAY_PLANNER_BASEMAP", default_basemap)
            ),
            roads_path=Path(os.environ.get("RELAY_PLANNER_ROADS", default_roads)),
            port=int(os.environ.get("RELAY_PLANNER_PORT", "63821")),
        )

    def validate(self) -> None:
        missing = [
            str(path)
            for path in (self.dem_path, self.dsm_path, self.basemap_path, self.roads_path)
            if path is not None and not path.is_file()
        ]
        if missing:
            raise FileNotFoundError("필수 데이터 파일을 찾을 수 없습니다: " + ", ".join(missing))
        if self.host not in {"127.0.0.1", "localhost"}:
            raise ValueError("로컬 루프백 주소만 사용할 수 있습니다.")
