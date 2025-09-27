import csv
import time
from pathlib import Path

import app as app_module


def wait_for(predicate, *, timeout=2.5, interval=0.05):
    """Poll predicate until true or timeout."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_sanitize_name_basic():
    assert app_module.sanitize_name("  Demo run!!  ") == "Demo_run__"
    assert app_module.sanitize_name("") == "test"


def test_demo_start_and_stop_cycle(client):
    resp = client.post("/demo/start", json={"interval": 0.05})
    assert resp.status_code == 200
    assert resp.get_json()["status"]["running"] is True

    def demo_sensors_present():
        payload = client.get("/data").get_json()
        return "Enclosure Temperature" in payload["sensors"]

    assert wait_for(demo_sensors_present), "demo sensors did not appear"

    payload = client.get("/data").get_json()
    enclosure = payload["sensors"]["Enclosure Temperature"]
    assert enclosure["source"] == "demo"

    stop_resp = client.post("/demo/stop")
    assert stop_resp.status_code == 200
    assert stop_resp.get_json()["status"]["running"] is False
    assert wait_for(
        lambda: not client.get("/data").get_json()["sensors"], timeout=1.0
    ), "demo sensors remained after stop"


def test_logging_cycle_with_demo_generates_csv(client):
    client.post("/demo/start", json={"interval": 0.05})

    def have_pair():
        payload = client.get("/data").get_json()
        sensors = payload["sensors"]
        return len(sensors) >= 2

    assert wait_for(have_pair), "expected demo sensors before starting test"

    start_resp = client.post("/start_test", json={"name": "pytest_demo"})
    assert start_resp.status_code == 200
    file_name = start_resp.get_json()["file"]
    assert file_name.endswith(".csv")

    # Allow logger thread to flush a couple of rows
    time.sleep(2.2)

    stop_resp = client.post("/stop_test")
    assert stop_resp.status_code == 200

    assert wait_for(
        lambda: not client.get("/data").get_json()["status"]["active"], timeout=1.0
    ), "logging still marked active after stop"

    log_path = Path(app_module.LOG_DIR) / file_name
    assert log_path.exists(), "expected CSV file to be created"

    with log_path.open(newline="") as fh:
        rows = list(csv.reader(fh))

    assert len(rows) >= 2, "header + at least one data row expected"
    numeric_cells = [cell for row in rows[1:] for cell in row[1:] if cell.strip()]
    assert numeric_cells, "data rows should contain sensor readings"

    listing = client.get("/logs/list").get_json()
    assert file_name in listing["files"]

    loaded = client.get(f"/logs/load?file={file_name}").get_json()
    assert "series" in loaded and loaded["series"], "loaded chart data missing"
    for series in loaded["series"].values():
        assert series["ts"], "expected timestamps in loaded series"
        assert series["t_f"], "expected temperature data in loaded series"

    client.post("/demo/stop")
