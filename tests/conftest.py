import os
import threading
from typing import Generator

import pytest

import app as app_module


@pytest.fixture(autouse=True)
def reset_state(tmp_path) -> Generator[None, None, None]:
    """Provide isolated log directory and clean globals for each test."""
    original_log_dir = app_module.LOG_DIR
    new_log_dir = tmp_path / "logs"
    os.makedirs(new_log_dir, exist_ok=True)
    app_module.LOG_DIR = str(new_log_dir)

    try:
        yield
    finally:
        app_module.stop_logging()
        if app_module.logger_thread and app_module.logger_thread.is_alive():
            app_module.logger_stop.set()
            app_module.logger_thread.join(timeout=1.5)
        app_module.logger_thread = None
        app_module.logger_stop = threading.Event()
        app_module.logging_active = False
        app_module.logging_file = None
        app_module.logging_pair = None
        app_module.stop_reason = None
        app_module.logging_start_ms = None
        app_module.consecutive_ok = 0
        app_module.demo_simulator.stop()
        with app_module.latest_lock:
            app_module.latest_by_sensor.clear()
        app_module.LOG_DIR = original_log_dir


@pytest.fixture
def client():
    """Flask test client bound to the application."""
    with app_module.app.test_client() as test_client:
        yield test_client
