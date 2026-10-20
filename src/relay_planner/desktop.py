"""Windows desktop launcher for the frozen relay planner distribution."""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
from urllib.request import urlopen
import webbrowser


APP_ID = "infantry-relay-planner"


def _log_path() -> Path:
    root = (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path.cwd()
    )
    return root / "InfantryRelayPlanner-startup.log"


def _append_startup_log(message: str) -> None:
    if os.environ.get("RELAY_PLANNER_DIAGNOSTICS") != "1":
        return
    with _log_path().open("a", encoding="utf-8") as target:
        target.write(message + "\n")


def _show_error(message: str) -> None:
    ctypes.windll.user32.MessageBoxW(
        None,
        message,
        "기동로 통신중계소 배치 분석기",
        0x10,
    )


def _write_error_log() -> Path:
    target = _log_path().with_name("InfantryRelayPlanner-error.log")
    target.write_text(traceback.format_exc(), encoding="utf-8")
    return target


def _running_instance(url: str) -> bool:
    try:
        with urlopen(f"{url}/api/health", timeout=1.0) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload.get("status") == "ok" and payload.get("app") == APP_ID
    except Exception:
        return False


def _open_when_ready(url: str, timeout_s: float = 60.0) -> None:
    """Open the browser once the server answers (data loading takes a moment)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _running_instance(url):
            break
        time.sleep(0.3)
    webbrowser.open(url)


def main() -> None:
    try:
        _append_startup_log("launcher_started")
        from relay_planner.config import AppConfig
        _append_startup_log("configuration_loaded")
        from relay_planner.server import run_server
        _append_startup_log("analysis_engine_loaded")
        config = AppConfig.from_environment()
        url = f"http://{config.host}:{config.port}"
        open_browser = os.environ.get("RELAY_PLANNER_NO_BROWSER") != "1"
        if _running_instance(url):
            _append_startup_log("existing_instance_opened")
            if open_browser:
                webbrowser.open(url)
            return
        config.validate()
        _append_startup_log("data_validated")
        if open_browser:
            threading.Thread(target=_open_when_ready, args=(url,), daemon=True).start()
        _append_startup_log("server_starting")
        run_server(config)
    except Exception as exc:
        try:
            log_path = _write_error_log()
            log_note = f"\n\n오류 기록: {log_path}"
        except Exception:
            log_note = ""
        _show_error(
            "프로그램을 시작하지 못했습니다.\n\n"
            f"{exc}\n\n"
            "EXE와 data 폴더를 같은 배포 폴더 안에 유지하십시오."
            f"{log_note}"
        )


if __name__ == "__main__":
    main()
