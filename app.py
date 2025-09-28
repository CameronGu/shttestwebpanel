# app.py — Flask server for SHT sensors (2-sensor CSV logging by second, °F, auto-stop)

from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

import serial
from flask import Flask, jsonify, render_template, request, send_from_directory
from serial.tools import list_ports

from demo_sim import DemoSensorSimulator

app = Flask(__name__)

# ---------------------- CONFIG ----------------------
LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

BAUD = 115200
WITHIN_DEG_F = 1.0  # auto-stop threshold (°F)
REQUIRED_CONSEC = 3  # consecutive samples within threshold to stop
POLL_MS = 1000  # browser polling period (ms)

# Hardcode your port here if needed (change if it enumerates differently, e.g., ...-11)
# NOTE:
# - Set PORT_OVERRIDES = [] to enable auto-detection of supported adapters
#   (usbserial, wchusb, ch340, silabs, cp210). On macOS, /dev/tty.* is
#   automatically converted to the preferred /dev/cu.* via prefer_cu().
# - For hardware sessions, run `python app.py` (port 5050) so the serial
#   port scanner starts. `make run` / `flask run` is for UI-only dev (port 5000).
PORT_OVERRIDES: List[str] = ["/dev/cu.usbserial-10"]  # [] = auto-detect

# ---------------------- STATE -----------------------
latest_by_sensor: Dict[str, Dict[str, Any]] = {}  # id -> {t_c,t_f,rh,ts,port}
latest_lock = threading.Lock()

logging_active = False
logging_file: Optional[str] = None
logging_start_ms: Optional[int] = None
logging_pair: Optional[List[str]] = (
    None  # [ "Enclosure Temperature", "Room Temperature" ]
)
consecutive_ok = 0
stop_reason: Optional[str] = None
logging_metadata: Dict[str, str] = {}
sequence_counters: Dict[tuple[str, str], int] = {}

# CSV writer resources
_log_fh = None
_writer = None
logging_lock = threading.Lock()

# logger thread controls
logger_thread: Optional[threading.Thread] = None
logger_stop = threading.Event()
sec_index = 0


# Demo simulator hooks
def _publish_demo(sensor_id: str, temp_f: float, rh: float) -> None:
    rec = {
        "t_c": round(f_to_c(temp_f), 2),
        "t_f": round(temp_f, 1),
        "rh": float(rh),
        "ts": now_ms(),
        "port": "demo",
        "source": "demo",
    }
    with latest_lock:
        latest_by_sensor[sensor_id] = rec


def _remove_demo(sensor_id: str) -> None:
    with latest_lock:
        rec = latest_by_sensor.get(sensor_id)
        if rec and rec.get("port") == "demo":
            latest_by_sensor.pop(sensor_id, None)


demo_simulator = DemoSensorSimulator(_publish_demo, _remove_demo)


# ---------------------- HELPERS ---------------------
def now_ms() -> int:
    return int(time.time() * 1000)


def c_to_f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


def f_to_c(f: float) -> float:
    return (f - 32.0) * 5.0 / 9.0


def prefer_cu(dev: Optional[str]) -> Optional[str]:
    if dev and dev.startswith("/dev/tty."):
        return dev.replace("/dev/tty.", "/dev/cu.", 1)
    return dev


def candidate_ports() -> List[str]:
    if PORT_OVERRIDES:
        return [prefer_cu(p) or p for p in PORT_OVERRIDES]

    out: List[str] = []
    for p in list_ports.comports():
        name = p.device or ""
        desc = (p.description or "").lower()
        hwid = (p.hwid or "").lower()
        blob = desc + hwid + name.lower()
        if any(s in blob for s in ("usbserial", "wchusb", "ch340", "silabs", "cp210")):
            out.append(prefer_cu(name) or name)
    return out


def sanitize_name(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"[^A-Za-z0-9_\- ]", "_", s)
    s = re.sub(r"\s+", "_", s)
    return s or "test"


def _coerce_float(payload: Dict[str, Any], key: str, default: float) -> float:
    try:
        return float(payload.get(key, default))
    except (TypeError, ValueError):
        return float(default)


def _open_writer_with_header(
    pair: List[str], metadata: Optional[Dict[str, str]] = None
) -> None:
    """Open CSV writer and write header with fixed columns."""
    global _log_fh, _writer
    if not logging_file:
        return

    # close any previous
    if _log_fh:
        try:
            _log_fh.close()
        except Exception:
            pass

    path = os.path.join(LOG_DIR, logging_file)
    _log_fh = open(path, "w", newline="")
    _writer = csv.writer(_log_fh)

    if metadata:
        label_map = {
            "enclosure_type": "Enclosure Type",
            "heater_type": "Heater Type",
            "sequence_number": "Sequence Number",
        }
        for key, label in label_map.items():
            value = metadata.get(key)
            if value:
                _writer.writerow([f"# {label}", value])

    # Header: second + 2 columns per sensor (Temp °F, RH %)
    h = ["second"]
    h += [f"{pair[0]} (°F)", f"{pair[0]} RH (%)"]
    h += [f"{pair[1]} (°F)", f"{pair[1]} RH (%)"]
    _writer.writerow(h)
    _log_fh.flush()


def write_row_second(second: int, pair: List[str]) -> None:
    """Write one row for this second index using latest readings."""
    if not _writer:
        return

    def snapshot(sid: str):
        with latest_lock:
            rec = latest_by_sensor.get(sid)
        if rec and now_ms() - rec["ts"] <= 2500:
            tf = f"{rec['t_f']:.1f}"
            rh = f"{rec['rh']:.1f}"
            return tf, rh
        return "", ""

    tf_a, rh_a = snapshot(pair[0])
    tf_b, rh_b = snapshot(pair[1])

    _writer.writerow([second, tf_a, rh_a, tf_b, rh_b])
    if _log_fh:
        _log_fh.flush()


def stop_logging(reason: Optional[str] = None) -> None:
    """Signal logger to stop and close CSV."""
    global logging_active, stop_reason, logging_start_ms, logging_metadata
    global _log_fh, _writer
    with logging_lock:
        logging_active = False
        stop_reason = reason or stop_reason
        logger_stop.set()

        if _log_fh:
            try:
                _log_fh.flush()
                _log_fh.close()
            except Exception:
                pass
        _log_fh = None
        _writer = None

    logging_start_ms = None  # stop elapsed timer
    logging_metadata = {}


def ensure_pair() -> Optional[List[str]]:
    """Try to lock a stable two-sensor pair."""
    global logging_pair
    if logging_pair and len(logging_pair) >= 2:
        return logging_pair

    with latest_lock:
        ids = list(latest_by_sensor.keys())

    if len(ids) >= 2:
        # Prefer known names if present
        prefer = ["Enclosure Temperature", "Room Temperature"]
        ordered = [s for s in prefer if s in ids]
        for s in ids:
            if s not in ordered:
                ordered.append(s)
        logging_pair = ordered[:2]
        return logging_pair
    return None


def check_autostop_if_ready() -> None:
    """Stop when the chosen pair is within threshold for REQUIRED_CONSEC samples."""
    global consecutive_ok, stop_reason
    if not logging_active or not logging_pair or len(logging_pair) < 2:
        return

    with latest_lock:
        a = latest_by_sensor.get(logging_pair[0])
        b = latest_by_sensor.get(logging_pair[1])

    if not a or not b:
        return

    # require fresh samples (<= 2.5s old)
    if (now_ms() - a["ts"] > 2500) or (now_ms() - b["ts"] > 2500):
        return

    diff = abs(a["t_f"] - b["t_f"])
    if diff <= WITHIN_DEG_F:
        consecutive_ok += 1
    else:
        consecutive_ok = 0

    if consecutive_ok >= REQUIRED_CONSEC:
        stop_reason = (
            f"auto_stop: |ΔT| ≤ {WITHIN_DEG_F:.1f}°F for {REQUIRED_CONSEC} samples"
        )
        stop_logging()


# ------------------ SERIAL READER -------------------
def reader_loop(port: str) -> None:
    ser = None
    buf = b""

    while True:
        try:
            if ser is None:
                try:
                    ser = serial.Serial(port, BAUD, timeout=1)
                    ser.dtr = False
                    ser.rts = False
                    ser.reset_input_buffer()
                    print(f"[reader] connected to {port}")
                except Exception as e:
                    print(f"[reader] open failed on {port}: {e}")
                    time.sleep(1.0)
                    continue

            chunk = ser.read(256)
            if not chunk:
                continue

            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                s = line.decode(errors="ignore").strip()
                if not (s.startswith("{") and s.endswith("}")):
                    continue

                try:
                    obj = json.loads(s)
                except Exception:
                    continue

                # Accept {"t","rh"} or {"temperature","humidity"}
                t_c = obj.get("t", obj.get("temperature"))
                rh = obj.get("rh", obj.get("humidity"))
                if t_c is None or rh is None:
                    continue

                sensor_id = str(obj.get("id") or os.path.basename(port))
                rec = {
                    "t_c": float(t_c),
                    "t_f": round(c_to_f(float(t_c)), 1),
                    "rh": float(rh),
                    "ts": now_ms(),
                    "port": port,
                }

                with latest_lock:
                    latest_by_sensor[sensor_id] = rec

            # check auto-stop based on newest values
            check_autostop_if_ready()

        except (serial.SerialException, OSError) as e:
            print(f"[reader] serial error on {port}: {e} (reopening)")
            try:
                if ser:
                    ser.close()
            except Exception:
                pass
            ser = None
            time.sleep(0.8)

        except Exception as e:
            print(f"[reader] unexpected on {port}: {e}")
            time.sleep(0.5)


def port_scanner() -> None:
    launched: set[str] = set()
    while True:
        try:
            for p in candidate_ports():
                if p and p not in launched:
                    t = threading.Thread(target=reader_loop, args=(p,), daemon=True)
                    t.start()
                    launched.add(p)
        except Exception as e:
            print(f"[scanner] {e}")

        time.sleep(2.0)


# ------------------ LOGGER THREAD -------------------
def logger_run() -> None:
    """Every 1 second write one row with both sensors, until stopped."""
    global sec_index
    sec_index = 0
    next_t = time.monotonic()

    # Wait briefly for two sensors to be seen (up to 3s)
    deadline = time.monotonic() + 3.0
    while not logger_stop.is_set():
        pair = ensure_pair()
        if pair and len(pair) >= 2:
            break
        if time.monotonic() > deadline:
            break
        time.sleep(0.05)

    pair = ensure_pair()
    pair_for_writer: Optional[List[str]] = None
    if pair and len(pair) >= 2:
        pair_for_writer = pair[:2]
    else:
        print(
            "[logger] Warning: fewer than 2 sensors visible; logging will continue with blanks"
        )

    header_labels = pair_for_writer[:] if pair_for_writer else ["Sensor A", "Sensor B"]
    wrote_any_rows = False

    # Open CSV with header based on the best available naming
    with logging_lock:
        _open_writer_with_header(header_labels, logging_metadata)

    if pair_for_writer is None:
        pair_for_writer = header_labels[:]

    while not logger_stop.is_set():
        sec_index += 1

        current_pair = ensure_pair()
        if current_pair and len(current_pair) >= 2:
            desired_pair = current_pair[:2]
            if pair_for_writer != desired_pair:
                pair_for_writer = desired_pair
            if (
                pair_for_writer
                and header_labels != pair_for_writer
                and not wrote_any_rows
            ):
                header_labels = pair_for_writer[:]
                with logging_lock:
                    _open_writer_with_header(header_labels, logging_metadata)

        with logging_lock:
            if _writer and pair_for_writer:
                write_row_second(sec_index, pair_for_writer)
                wrote_any_rows = True

        # Auto-stop check uses the latest readings (updated by reader threads)
        check_autostop_if_ready()

        next_t += 1.0
        time.sleep(max(0.0, next_t - time.monotonic()))


# ---------------------- ROUTES ----------------------
@app.route("/")
def index():
    return render_template(
        "index.html",
        poll_ms=POLL_MS,
        within_deg_f=WITHIN_DEG_F,
        req_consec=REQUIRED_CONSEC,
    )


@app.route("/data")
def data():
    with latest_lock:
        sensors = latest_by_sensor.copy()

    with logging_lock:
        status = {
            "active": logging_active,
            "file": logging_file,
            "pair": logging_pair,
            "within_deg_f": WITHIN_DEG_F,
            "required_consec": REQUIRED_CONSEC,
            "consecutive_ok": consecutive_ok,
            "stop_reason": stop_reason,
            "started_ms": logging_start_ms if logging_active else None,
            "metadata": logging_metadata.copy() if logging_metadata else None,
            "demo": demo_simulator.status(),
        }

    return jsonify({"sensors": sensors, "status": status, "now": now_ms()})


@app.route("/demo/start", methods=["POST"])
def demo_start():
    body = request.get_json(silent=True) or {}
    demo_simulator.start(
        interval=_coerce_float(body, "interval", 0.5),
        amplitude=_coerce_float(body, "amplitude", 3.0),
        base_temp=_coerce_float(body, "base_temp", 72.0),
        delta_between=_coerce_float(body, "delta_between", 2.0),
        rh_base=_coerce_float(body, "rh_base", 45.0),
        rh_span=_coerce_float(body, "rh_span", 6.0),
        noise=_coerce_float(body, "noise", 0.3),
        sensors=body.get("sensors"),
    )
    return jsonify({"ok": True, "status": demo_simulator.status()})


@app.route("/demo/stop", methods=["POST"])
def demo_stop():
    stopped = demo_simulator.stop()
    return jsonify({"ok": True, "stopped": stopped, "status": demo_simulator.status()})


@app.route("/demo/status")
def demo_status():
    return jsonify(demo_simulator.status())


@app.route("/start_test", methods=["POST"])
def start_test():
    global logging_active, logging_file, logging_pair, consecutive_ok, stop_reason
    global logging_start_ms, logger_thread, logger_stop, logging_metadata

    body = request.get_json(silent=True) or {}
    provided_name = (body.get("name") or "").strip()
    has_custom_name = bool(provided_name)
    name = sanitize_name(provided_name if has_custom_name else "test")
    enclosure_raw = body.get("enclosure_type")
    heater_raw = body.get("heater_type")

    # Be lenient: allow missing selections (tests start with name only)
    enclosure_clean = sanitize_name(str(enclosure_raw)) if enclosure_raw else "Enclosure"
    heater_clean = sanitize_name(str(heater_raw)) if heater_raw else "Heater"

    sequence_number: Optional[int] = None
    key = (enclosure_clean, heater_clean)
    if not has_custom_name and enclosure_raw and heater_raw:
        with logging_lock:
            last_value = sequence_counters.get(key, 0)
            sequence_number = last_value + 1
            sequence_counters[key] = sequence_number

    logging_metadata = {}
    if enclosure_raw:
        logging_metadata["enclosure_type"] = str(enclosure_raw)
    if heater_raw:
        logging_metadata["heater_type"] = str(heater_raw)
    if sequence_number is not None:
        logging_metadata["sequence_number"] = str(sequence_number)

    # Move timestamp to the END (or drop entirely if you prefer)
    ts_suffix = time.strftime("%Y%m%d_%H%M%S")
    if sequence_number is not None:
        logging_file = f"{enclosure_clean}_{heater_clean}_{sequence_number:03d}.csv"
    else:
        logging_file = f"{name}_{enclosure_clean}_{heater_clean}_{ts_suffix}.csv"

    consecutive_ok = 0
    stop_reason = None
    logging_pair = None
    logging_start_ms = now_ms()

    # Start/Restart logger thread
    logger_stop = threading.Event()
    logger_thread = threading.Thread(target=logger_run, daemon=True)
    with logging_lock:
        logging_active = True
    logger_thread.start()

    return jsonify({"ok": True, "file": logging_file})


@app.route("/stop_test", methods=["POST"])
def stop_test():
    stop_logging(reason="manual_stop")
    return jsonify({"ok": True, "file": logging_file})


@app.route("/logs/list")
def logs_list():
    files = sorted([f for f in os.listdir(LOG_DIR) if f.endswith(".csv")])
    return jsonify({"files": files})


@app.route("/logs/get/<path:fname>")
def logs_get(fname: str):
    return send_from_directory(LOG_DIR, fname, as_attachment=True)


@app.route("/logs/load")
def logs_load():
    """Parse the wide CSV:
    second, Enclosure (°F), Enclosure RH (%), Room (°F), Room RH (%)"""
    fname = request.args.get("file", "")
    path = os.path.join(LOG_DIR, fname)
    if not os.path.isfile(path):
        return jsonify({"error": "not_found"}), 404

    metadata: Dict[str, Any] = {}
    with open(path, newline="") as f:
        reader = csv.reader(f)

        header: Optional[List[str]] = None
        for row in reader:
            if not row:
                continue
            first = str(row[0]).strip()
            if first.startswith("#"):
                key = first.lstrip("# ").strip().lower().replace(" ", "_")
                value = row[1] if len(row) > 1 else ""
                if key:
                    metadata[key] = value
                continue
            header = row
            break

        if not header:
            return jsonify({"series": {}, "metadata": metadata})

        # Map: second, A_T, A_RH, B_T, B_RH
        series: Dict[str, Dict[str, List[Any]]] = {}
        idx_second = 0

        def clean_name(s: str) -> str:
            # "Enclosure Temperature (°F)" -> "Enclosure Temperature"
            return s.replace("(°F)", "").replace("RH (%)", "").strip()

        def parse_float(value: str) -> Optional[float]:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        if len(header) >= 5:
            sid_a = clean_name(header[1])
            sid_b = clean_name(header[3])
        else:
            sid_a, sid_b = "Sensor A", "Sensor B"

        series[sid_a] = {"ts": [], "t_f": [], "rh": []}
        series[sid_b] = {"ts": [], "t_f": [], "rh": []}

        max_points = 200_000
        total_points = 0
        truncated = False

        for r in reader:
            if len(r) < 5:
                continue
            try:
                sec = int(float(r[idx_second]))
            except Exception:
                continue

            tf_a = r[1].strip()
            rh_a = r[2].strip()
            tf_b = r[3].strip()
            rh_b = r[4].strip()

            if tf_a != "":
                tf_a_val = parse_float(tf_a)
                if tf_a_val is not None:
                    series[sid_a]["ts"].append(sec)
                    series[sid_a]["t_f"].append(tf_a_val)
                    rh_a_val = parse_float(rh_a) if rh_a != "" else None
                    series[sid_a]["rh"].append(rh_a_val)
                    total_points += 1

            if tf_b != "":
                tf_b_val = parse_float(tf_b)
                if tf_b_val is not None:
                    series[sid_b]["ts"].append(sec)
                    series[sid_b]["t_f"].append(tf_b_val)
                    rh_b_val = parse_float(rh_b) if rh_b != "" else None
                    series[sid_b]["rh"].append(rh_b_val)
                    total_points += 1

            if total_points >= max_points:
                truncated = True
                break

    resp: Dict[str, Any] = {"series": series, "metadata": metadata}
    if truncated:
        resp["truncated"] = True

    return jsonify(resp)


# ----------------------- MAIN -----------------------
if __name__ == "__main__":
    # Start exactly one scanner thread; disable reloader to avoid double-open of serial
    threading.Thread(target=port_scanner, daemon=True).start()
    app.run(debug=True, port=5050, use_reloader=False)
