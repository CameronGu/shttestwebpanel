"""Demo sensor simulator for SHT web panel.

Provides a deterministic yet lively data source so that the application can run
without physical sensors attached. The simulator generates readings for two
virtual sensors on a configurable interval and pumps them through the same
latest- reading channels used by the real serial readers."""

from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional

PublishCallback = Callable[[str, float, float], None]
RemoveCallback = Callable[[str], None]


@dataclass
class DemoConfig:
    interval: float
    amplitude: float
    base_temp: float
    delta_between: float
    rh_base: float
    rh_span: float
    noise: float
    sensors: List[str]
    started_epoch_s: float


class DemoSensorSimulator:
    """Emit synthetic readings for two virtual sensors."""

    def __init__(self, publish_cb: PublishCallback, remove_cb: RemoveCallback) -> None:
        self._publish_cb = publish_cb
        self._remove_cb = remove_cb

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False

        self._config: Optional[DemoConfig] = None
        self._samples_emitted = 0
        self._last_emit_monotonic: Optional[float] = None

    # ----------------------------- API ---------------------------------
    def start(
        self,
        *,
        interval: float = 0.5,
        amplitude: float = 3.0,
        base_temp: float = 72.0,
        delta_between: float = 2.0,
        rh_base: float = 45.0,
        rh_span: float = 6.0,
        noise: float = 0.3,
        sensors: Optional[Iterable[str]] = None,
    ) -> DemoConfig:
        """Start the simulator with the given configuration."""

        self.stop()  # ensure clean slate

        sensor_names = self._select_sensor_names(sensors)

        cfg = DemoConfig(
            interval=max(0.05, float(interval)),
            amplitude=float(amplitude),
            base_temp=float(base_temp),
            delta_between=float(delta_between),
            rh_base=float(rh_base),
            rh_span=float(rh_span),
            noise=max(0.0, float(noise)),
            sensors=sensor_names,
            started_epoch_s=time.time(),
        )

        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._run,
            args=(cfg, stop_event),
            name="demo-sensors",
            daemon=True,
        )

        with self._lock:
            self._stop_event = stop_event
            self._thread = thread
            self._config = cfg
            self._running = True
            self._samples_emitted = 0
            self._last_emit_monotonic = None

        thread.start()
        return cfg

    def stop(self) -> bool:
        """Stop the simulator and clear demo sensors from the latest cache."""
        with self._lock:
            if not self._running:
                return False
            self._running = False
            stop_event = self._stop_event
            thread = self._thread

        stop_event.set()
        if thread:
            thread.join(timeout=1.5)

        for name in self._config.sensors if self._config else []:
            self._remove_cb(name)

        with self._lock:
            self._config = None
            self._thread = None
            self._stop_event = threading.Event()
            self._samples_emitted = 0
            self._last_emit_monotonic = None
        return True

    def status(self) -> dict:
        with self._lock:
            cfg = self._config
            running = self._running
            samples = self._samples_emitted
            last_emit = self._last_emit_monotonic
        return {
            "running": running,
            "config": cfg.__dict__ if cfg else None,
            "samples_emitted": samples,
            "last_emit_monotonic": last_emit,
        }

    # --------------------------- internals -----------------------------
    def _run(self, cfg: DemoConfig, stop_event: threading.Event) -> None:
        rng = random.Random(time.time())
        start_monotonic = time.monotonic()
        interval = cfg.interval
        sensors = cfg.sensors

        # Provide a gentle difference between sensors
        periods = [10.0, 13.0]
        rh_periods = [18.0, 21.0]

        while not stop_event.is_set():
            now_mono = time.monotonic()
            t = now_mono - start_monotonic

            for idx, name in enumerate(sensors):
                phase = t / periods[idx % len(periods)] + idx
                temp_f = (
                    cfg.base_temp
                    + idx * cfg.delta_between
                    + cfg.amplitude * math.sin(phase)
                    + rng.uniform(-cfg.noise, cfg.noise)
                )
                rh = (
                    cfg.rh_base
                    + cfg.rh_span * math.sin(t / rh_periods[idx % len(rh_periods)] + idx * 0.4)
                    + rng.uniform(-cfg.noise * 3.0, cfg.noise * 3.0)
                )
                rh = max(5.0, min(95.0, rh))
                self._publish_cb(name, temp_f, rh)

            with self._lock:
                self._samples_emitted += 1
                self._last_emit_monotonic = now_mono

            stop_event.wait(interval)

        # Thread exiting; any cleanup handled by stop()

    def _select_sensor_names(self, sensors: Optional[Iterable[str]]) -> List[str]:
        default_names = ["Enclosure Temperature", "Room Temperature"]
        if not sensors:
            return default_names
        cleaned = [str(s).strip() for s in sensors if str(s).strip()]
        if not cleaned:
            return default_names
        if len(cleaned) == 1:
            cleaned.append(f"{cleaned[0]} B")
        return cleaned[:2]
