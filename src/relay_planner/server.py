"""Loopback-only HTTP server for the offline relay planner."""

from __future__ import annotations

from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

import numpy as np

from .config import AppConfig
from .coverage import relay_coverage_grid
from .models import GeoPoint
from .optimizer import analyze_mission, reanalyze_manual_relays
from .terrain import TerrainData


MAX_REQUEST_BYTES = 2 * 1024 * 1024
RANGE_PATTERN = re.compile(r"bytes=(\d*)-(\d*)$")


class RelayPlannerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config: AppConfig, static_root: Path) -> None:
        config.validate()
        self.config = config
        self.static_root = static_root.resolve()
        self.terrain = TerrainData(config.dem_path, config.dsm_path, config.roads_path)
        super().__init__((config.host, config.port), RelayPlannerHandler)

    def server_close(self) -> None:
        try:
            self.terrain.close()
        finally:
            super().server_close()


class RelayPlannerHandler(BaseHTTPRequestHandler):
    server: RelayPlannerServer
    server_version = "relay-planner-local"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:
        print(f"[{self.log_date_time_string()}] {format % args}")

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/health":
            self._json(
                HTTPStatus.OK,
                {"status": "ok", "app": "infantry-relay-planner"},
            )
            return
        if path == "/api/status":
            self._json(
                HTTPStatus.OK,
                {
                    "status": "ready",
                    "offline": True,
                    "coordinate_display": "MGRS-10",
                    "terrain": self.server.terrain.public_metadata(),
                    "basemap": {
                        "available": self.server.config.basemap_path.is_file(),
                        "url": "/basemap/south-korea.pmtiles",
                        "format": "PMTiles v3 / MVT 2.2.0",
                        "attribution": "© OpenStreetMap contributors, ODbL",
                    },
                    "defaults": {
                        "success_threshold_percent": 80,
                        "walking_speed_kmh": 4,
                        "command_antenna": "long",
                        "route_height_agl_m": 2,
                        "relay_height_agl_m": 5,
                        "relocation_time_s": 0,
                    },
                    "warnings": [
                        "DSM은 실측자료가 아닌 토지피복 기반 휴리스틱 프록시입니다.",
                        "결과는 계획지원용 추정값이며 현장 통달시험을 대체하지 않습니다.",
                    ],
                },
            )
            return
        if path == "/basemap/south-korea.pmtiles":
            self._serve_range_file(self.server.config.basemap_path, "application/vnd.pmtiles")
            return
        self._serve_static(path)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        try:
            payload = self._read_json()
            if path == "/api/sample":
                point = self._geo(payload)
                projected = self.server.terrain.geo_to_projected(point)
                window = self.server.terrain.open_window([projected], padding_m=180.0)
                dem, dsm, valid = window.sample_xy([projected.x], [projected.y])
                if not bool(valid[0]):
                    raise ValueError("선택 위치가 DEM/DSM NoData 구간입니다.")
                self._json(
                    HTTPStatus.OK,
                    {
                        "lon": point.lon,
                        "lat": point.lat,
                        "mgrs": self.server.terrain.geo_to_mgrs(point),
                        "dem_msl_m": round(float(dem[0]), 2),
                        "dsm_msl_m": round(float(dsm[0]), 2),
                    },
                )
                return
            if path == "/api/mgrs":
                point = self.server.terrain.mgrs_to_geo(str(payload.get("mgrs", "")))
                self._json(
                    HTTPStatus.OK,
                    {
                        "lon": point.lon,
                        "lat": point.lat,
                        "mgrs": self.server.terrain.geo_to_mgrs(point),
                    },
                )
                return
            if path == "/api/to-mgrs":
                point = self._geo(payload)
                self._json(
                    HTTPStatus.OK,
                    {"mgrs": self.server.terrain.geo_to_mgrs(point)},
                )
                return
            if path == "/api/analyze":
                command_payload = payload.get("command")
                if not isinstance(command_payload, dict):
                    raise ValueError("지휘소 위치가 필요합니다.")
                units_payload = payload.get("units")
                if not isinstance(units_payload, list):
                    # Backward compatibility with saved v1 projects.
                    route_payload = payload.get("route")
                    if not isinstance(route_payload, list):
                        raise ValueError("기동부대 기동로 목록이 필요합니다.")
                    units_payload = [{"id": "U1", "name": "1부대", "route": route_payload}]
                relay_antennas = payload.get("relay_antennas")
                if not isinstance(relay_antennas, list):
                    raise ValueError("중계소 안테나 목록이 필요합니다.")
                result = analyze_mission(
                    terrain=self.server.terrain,
                    config=self._config(payload),
                    command_geo=self._geo(command_payload),
                    command_antenna=str(payload.get("command_antenna", "long")),
                    units_geo=[
                        {
                            "id": str(unit.get("id", f"U{index + 1}")),
                            "name": str(unit.get("name", f"{index + 1}부대")),
                            "route": [self._geo(item) for item in unit.get("route", [])],
                        }
                        for index, unit in enumerate(units_payload)
                        if isinstance(unit, dict)
                    ],
                    relay_antennas=[str(item) for item in relay_antennas],
                )
                result["command"] = {
                    **command_payload,
                    "mgrs": self.server.terrain.geo_to_mgrs(self._geo(command_payload)),
                }
                self._json(HTTPStatus.OK, result)
                return
            if path == "/api/coverage":
                relay_payload = payload.get("relay")
                if not isinstance(relay_payload, dict):
                    raise ValueError("중계소 위치가 필요합니다.")
                result = relay_coverage_grid(
                    terrain=self.server.terrain,
                    config=self._config(payload),
                    relay_geo=self._geo(relay_payload),
                    antenna=str(payload.get("antenna", "long")),
                )
                self._json(HTTPStatus.OK, result)
                return
            if path == "/api/reanalyze-relays":
                command_payload = payload.get("command")
                units_payload = payload.get("units")
                relays_payload = payload.get("relays")
                if not isinstance(command_payload, dict):
                    raise ValueError("지휘소 위치가 필요합니다.")
                if not isinstance(units_payload, list):
                    raise ValueError("기동부대 기동로 목록이 필요합니다.")
                if not isinstance(relays_payload, list):
                    raise ValueError("수동 중계소 위치 목록이 필요합니다.")
                plan = reanalyze_manual_relays(
                    terrain=self.server.terrain,
                    config=self._config(payload),
                    command_geo=self._geo(command_payload),
                    command_antenna=str(payload.get("command_antenna", "long")),
                    units_geo=[
                        {
                            "id": str(unit.get("id", f"U{index + 1}")),
                            "name": str(unit.get("name", f"{index + 1}부대")),
                            "route": [self._geo(item) for item in unit.get("route", [])],
                        }
                        for index, unit in enumerate(units_payload)
                        if isinstance(unit, dict)
                    ],
                    relays_geo=[
                        {
                            "id": str(relay.get("id", f"R{index + 1:02d}")),
                            "antenna": str(relay.get("antenna", "long")),
                            "point": self._geo(relay),
                        }
                        for index, relay in enumerate(relays_payload)
                        if isinstance(relay, dict)
                    ],
                    plan_id=str(payload.get("plan_id", "manual")),
                    plan_name=str(payload.get("plan_name", "사용자 조정안")),
                )
                self._json(HTTPStatus.OK, {"plan": plan})
                return
            self._error(HTTPStatus.NOT_FOUND, "요청한 API를 찾을 수 없습니다.")
        except (ValueError, TypeError, KeyError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"분석 중 오류가 발생했습니다: {exc}")

    SYSTEM_MARGIN_LIMIT_DB = 60.0

    def _config(self, payload: dict[str, Any]) -> AppConfig:
        """Server config with the request's equipment reserve (-60~+60 dB).

        A request without a value uses the configured default.
        """
        raw = payload.get("system_margin_db")
        if raw is None:
            raw = self.server.config.system_margin_db
        try:
            margin = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("장비 여유는 숫자(dB)여야 합니다.") from exc
        limit = self.SYSTEM_MARGIN_LIMIT_DB
        if not np.isfinite(margin) or not -limit <= margin <= limit:
            raise ValueError("장비 여유는 -60 ~ +60 dB 범위여야 합니다.")
        return replace(self.server.config, system_margin_db=margin)

    @staticmethod
    def _geo(payload: dict[str, Any]) -> GeoPoint:
        lon = float(payload["lon"])
        lat = float(payload["lat"])
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            raise ValueError("유효하지 않은 좌표입니다.")
        return GeoPoint(lon, lat)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise ValueError("요청 데이터 크기가 올바르지 않습니다.")
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("JSON 객체가 필요합니다.")
        return value

    def _serve_static(self, path: str) -> None:
        relative = "index.html" if path == "/" else path.lstrip("/")
        target = (self.server.static_root / relative).resolve()
        if self.server.static_root not in target.parents and target != self.server.static_root:
            self._error(HTTPStatus.NOT_FOUND, "파일을 찾을 수 없습니다.")
            return
        if not target.is_file():
            self._error(HTTPStatus.NOT_FOUND, "파일을 찾을 수 없습니다.")
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._bytes(HTTPStatus.OK, target.read_bytes(), content_type)

    def _serve_range_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._error(HTTPStatus.NOT_FOUND, "오프라인 배경지도를 찾을 수 없습니다.")
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")
        if range_header:
            match = RANGE_PATTERN.fullmatch(range_header.strip())
            if not match:
                self._error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "잘못된 범위 요청입니다.")
                return
            start_text, end_text = match.groups()
            if start_text:
                start = int(start_text)
                end = int(end_text) if end_text else size - 1
            elif end_text:
                suffix = int(end_text)
                start = max(0, size - suffix)
            if start < 0 or end < start or start >= size:
                self._error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "범위를 벗어났습니다.")
                return
            end = min(end, size - 1)
            status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self._security_headers()
        self.end_headers()
        with path.open("rb") as source:
            source.seek(start)
            remaining = length
            try:
                while remaining:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        self._bytes(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json(status, {"error": message})

    def _bytes(self, status: HTTPStatus, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(payload)

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: blob:; connect-src 'self'; worker-src 'self' blob:; "
            "font-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )


def run_server(config: AppConfig | None = None) -> None:
    resolved = config or AppConfig.from_environment()
    static_root = Path(__file__).with_name("static")
    server = RelayPlannerServer(resolved, static_root)
    print(f"기동로 통신중계소 배치 분석기: http://{resolved.host}:{resolved.port}")
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
