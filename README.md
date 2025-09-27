# SHT Multi-Sensor Web Panel

A Flask-based control panel for pairing two SHT temperature / humidity sensors, recording CSV logs at one-second intervals, and visualizing live and historical data in the browser. The app supports both physical sensors (via USB serial) and a built-in demo simulator for lab-free testing.

## Highlights
- Auto-detects supported USB serial adapters and spins up per-port reader threads automatically.
- Records synchronized readings for a two-sensor pair with auto-stop when their Fahrenheit delta stays within the configured threshold.
- Live dashboard built with Chart.js showing temperature, humidity, and ΔT; includes elapsed timer, logging status, and quick access to the active CSV.
- Demo simulator emits deterministic synthetic data so you can test the workflow without hardware.
- Logs are stored as wide CSV files (second index plus °F/RH columns) and can be replayed in the UI or downloaded.

## Quick Startwhether
2. **Clone and enter the project**
   ```bash
   git clone <this repo>
   cd shttestwebpanel
   ```
3. **Create the virtual environment and install dependencies**
   ```bash
   make deps
   ```
   This creates `.venv/` and installs `Flask`, `pyserial`, `Chart.js` front-end assets, and test tooling.
4. **Run the development server**
   ```bash
   make run
   ```
   The Makefile boots Flask with `FLASK_DEBUG=1`. Browse to `http://127.0.0.1:5000/` (Flask default) or `http://127.0.0.1:5050/` when running via `python app.py` directly.

### Running without Make
If `make` is unavailable, run the equivalent commands manually:
```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
FLASK_APP=app.py FLASK_DEBUG=1 flask run
```

## Working with Sensors
- **Port detection**: `app.py` scans via `serial.tools.list_ports` for adapter IDs containing `usbserial`, `wchusb`, `ch340`, `silabs`, or `cp210`. Adjust `PORT_OVERRIDES` near the top of `app.py` to hard-code specific device paths if needed.
- **Expected payloads**: Each connected device should emit JSON lines terminated by `\n` of the form:
  ```json
  {"id": "Enclosure Temperature", "t": 22.4, "rh": 45.1}
  ```
  or with `temperature` / `humidity` keys instead of `t` / `rh`. Temperatures are interpreted in °C and converted to °F in the UI.
- **Threading model**: `port_scanner()` launches a long-running `reader_loop()` thread per discovered port. Readers push latest samples into a shared cache guarded by `latest_lock`.
- **Auto-stop**: Logging stops automatically after `REQUIRED_CONSEC` consecutive samples where the absolute ΔT is ≤ `WITHIN_DEG_F` (defaults: 3 samples, 1.0°F). Tweak the constants in `app.py` as needed.

## Demo Simulator
Use the simulator to exercise the interface without hardware:
- Click **Start demo** in the UI, or call `POST /demo/start` with optional fields (`interval`, `amplitude`, `base_temp`, `delta_between`, `rh_base`, `rh_span`, `noise`, `sensors`).
- The simulator runs in its own thread and publishes readings through the same pipeline as real sensors. Stop it via the UI toggle or `POST /demo/stop`.
- Status (running flag, configuration, emitted sample count) is returned from `/demo/status` and included in the `/data` payload.

## Using the Web UI
- **Start a test**: Enter a test name (sanitized to a safe filename) and click **Start test**. Recording begins immediately and a CSV file named `<test>_<timestamp>.csv` is created under `logs/`.
- **Monitor live data**: The dashboard shows current readings per sensor, rolling 60-second charts for temperature, humidity, and ΔT, and the elapsed time since logging began.
- **Stop conditions**: Click **Stop now** for manual stop or let the auto-stop rule trigger. When stopped, the file link pill becomes clickable for quick download.
- **Replay logs**: The **Load previous test** card lists CSVs found in `logs/`. Selecting a file and clicking **Load** plots historical charts in the browser and exposes a download link.

## Log Files
- Location: `logs/<test_name>_<YYYYMMDD_HHMMSS>.csv`
- Format: Wide rows per second with headers `second`, `<Sensor A> (°F)`, `<Sensor A> RH (%)`, `<Sensor B> (°F)`, `<Sensor B> RH (%)`.
- The loader endpoint enforces a 200k-point limit to keep browsers responsive; truncated loads return `{ "truncated": true }`.

## REST Endpoints
| Method | Path | Description |
| ------ | ---- | ----------- |
| GET | `/` | Render the dashboard (Chart.js UI). |
| GET | `/data` | Current sensor map, logging status, now timestamp, demo status. Polled by the UI every `POLL_MS` (1s). |
| POST | `/start_test` | Begin logging; accepts `{ "name": "..." }`. Spawns the logger thread. |
| POST | `/stop_test` | Stop logging and close the CSV (manual stop). |
| POST | `/demo/start` | Start the simulator with optional tuning parameters. |
| POST | `/demo/stop` | Stop the simulator and remove demo readings. |
| GET | `/demo/status` | Simulator status snapshot. |
| GET | `/logs/list` | List available CSV filenames in `logs/`. |
| GET | `/logs/get/<file>` | Download a CSV (sets `Content-Disposition: attachment`). |
| GET | `/logs/load?file=<name>` | Parse a CSV and return chart-ready series data. |

## Background Threads
- **Port scanner**: Forever loop that watches for serial ports and spawns reader threads.
- **Reader threads**: One per port; parse newline-delimited JSON frames and cache the latest reading per sensor ID.
- **Logger thread**: Created when recording starts; writes one CSV row per second, re-checks sensor pairing, and coordinates auto-stop.
- **Demo simulator thread**: Optional; generates synthetic readings at configurable intervals.

All mutable globals (e.g., `latest_by_sensor`, `logging_active`) are protected by locks where concurrent access matters (`latest_lock`, `logging_lock`).

## Testing & Quality
- Run the full suite:
  ```bash
  make test
  ```
- Tests cover name sanitization, the demo simulator lifecycle, CSV generation, list/load endpoints, and ensure log files contain numeric readings.
- Pytest fixtures isolate log directories and reset shared state between tests.

## Project Structure
```
app.py          # Flask app, serial handlers, logging logic, endpoints
demo_sim.py     # DemoSensorSimulator class and configuration dataclass
templates/      # Jinja template for the dashboard (Chart.js front-end)
logs/           # CSV outputs (auto-created)
Makefile        # Helper targets: deps, run, test, clean
requirements.txt# Python dependencies (Flask, pyserial, pytest, etc.)
tests/          # Pytest suite covering API behavior and logging
```

## Configuration Notes
- `PORT_OVERRIDES` can be set to a list of specific device paths when auto-detection is unreliable.
- `WITHIN_DEG_F`, `REQUIRED_CONSEC`, and `POLL_MS` at the top of `app.py` control auto-stop tolerance and UI polling cadence.
- Environment variables are not currently used; adjust the constants directly or factor them into config management if desired.

## Troubleshooting
- **No sensors detected**: Confirm USB permissions, adjust `PORT_OVERRIDES`, and ensure devices emit newline-delimited JSON.
- **CSV empty**: Verify that at least two sensors are publishing within 2.5 seconds; the logger writes blanks otherwise.
- **Demo charts stagnant**: The demo emits every 0.5 s by default. Increase amplitude or interval via `/demo/start` parameters if needed.
- **Auto-stop never triggers**: Check the ΔT in the UI; increase `WITHIN_DEG_F` or decrease `REQUIRED_CONSEC` for tighter thresholds.

## Next Steps
- Package configurable thresholds via ENV or CLI flags.
- Add authentication if hosting beyond trusted networks.
- Extend the loader endpoint to support more than two sensors if your hardware pipeline grows.
