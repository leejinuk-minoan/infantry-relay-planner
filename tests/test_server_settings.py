from types import SimpleNamespace

import pytest

from relay_planner.config import AppConfig
from relay_planner.server import RelayPlannerHandler


def _handler():
    handler = object.__new__(RelayPlannerHandler)
    handler.server = SimpleNamespace(config=AppConfig(dem_path="dem", dsm_path="dsm", basemap_path="map"))
    return handler


def test_request_margin_is_applied_with_0_1_db_steps() -> None:
    assert _handler()._config({"system_margin_db": 12.3}).system_margin_db == pytest.approx(12.3)
    assert _handler()._config({}).system_margin_db == 0.0


@pytest.mark.parametrize("value", [-0.1, 30.1, "abc", float("nan")])
def test_request_margin_outside_0_to_30_db_is_rejected(value) -> None:
    with pytest.raises(ValueError):
        _handler()._config({"system_margin_db": value})
