"""Read configured Tuya BLE sensors for the weather plugin."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

LOW_BATTERY_PERCENT = 15
# Same floor as read_ble_sensor.py: BlueZ needs time to hear a 6–10s broadcast and connect.
CONNECT_TIMEOUT_SECONDS = 30
READ_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 1.0
HISTORY_SECONDS = 24 * 60 * 60

_TEMP_DPS = ("1", "8", "101")
_HUMIDITY_DPS = ("2", "102")
_BATTERY_DPS = ("4", "3", "14")


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return ["" if item is None else str(item) for item in value]
    return [str(value)]


def configured_sensors(settings: dict[str, Any]) -> list[dict[str, str]]:
    """Sensors saved from the weather settings form. Blank rows are skipped."""
    names = _as_list(settings.get("sensorName[]"))
    addresses = _as_list(settings.get("sensorAddress[]"))
    device_ids = _as_list(settings.get("sensorDeviceId[]"))
    local_keys = _as_list(settings.get("sensorLocalKey[]"))
    uuids = _as_list(settings.get("sensorUuid[]"))
    count = max(len(names), len(addresses), len(device_ids), len(local_keys), len(uuids), 0)
    sensors = []
    for index in range(count):
        address = _field(addresses, index).upper()
        device_id = _field(device_ids, index)
        local_key = _field(local_keys, index)
        if not address or not device_id or not local_key:
            continue
        name = _field(names, index) or "Sensor"
        sensors.append(
            {
                "name": name,
                "address": address,
                "device_id": device_id,
                "local_key": local_key,
                "uuid": _field(uuids, index),
            }
        )
    return sensors


def _field(values: list[str], index: int) -> str:
    if index >= len(values):
        return ""
    return values[index].strip()


def _pick(dps: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in dps:
            return dps[key]
    return None


def _tenths(value: Any) -> float | None:
    """Humidity is a whole percent, except sensors that send tenths (470 = 47%)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if abs(number) >= 100:
        number /= 10.0
    return number


def _temperature_c(value: Any) -> float | None:
    """Tuya temperature datapoints are tenths of a degree: 18 = 1.8°C, 225 = 22.5°C."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) / 10.0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _format_temperature(celsius: float | None, units: str) -> str:
    if celsius is None:
        return "—"
    if units == "imperial":
        value = celsius * 9.0 / 5.0 + 32.0
    elif units == "standard":
        value = celsius + 273.15
    else:
        value = celsius
    rounded = round(value, 1)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:.1f}"


def _history_path() -> str:
    return os.path.join(os.path.dirname(__file__), "cache", "sensor-history.json")


def _load_history(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_history(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, separators=(",", ":"))
    os.replace(temporary, path)


def _recent(samples: Any, now: float) -> list[dict[str, Any]]:
    if not isinstance(samples, list):
        return []
    cutoff = now - HISTORY_SECONDS
    kept = []
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        stamp = sample.get("t")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp >= cutoff:
            kept.append({"t": stamp, "temp": sample.get("temp"), "humidity": sample.get("humidity")})
    return kept


def recent_samples(path: str, address: str, now: float | None = None) -> list[dict[str, Any]]:
    moment = time.time() if now is None else now
    return _recent(_load_history(path).get(address, []), moment)


def record_sample(
    path: str,
    address: str,
    temperature_c: float | None,
    humidity: float | None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Remember one reading and return this sensor's samples from the last 24 hours."""
    moment = time.time() if now is None else now
    data = _load_history(path)
    samples = _recent(data.get(address, []), moment)
    if temperature_c is not None or humidity is not None:
        samples.append({"t": moment, "temp": temperature_c, "humidity": humidity})
    data[address] = samples
    for key in list(data):
        data[key] = _recent(data[key], moment)
        if not data[key]:
            del data[key]
    try:
        _save_history(path, data)
    except OSError as exc:
        logger.warning("Could not store sensor history: %s", exc)
    return samples


def _values(samples: list[dict[str, Any]], key: str) -> list[float]:
    values = []
    for sample in samples:
        value = sample.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(float(value))
    return values


def apply_range(reading: dict[str, Any], samples: list[dict[str, Any]], units: str) -> dict[str, Any]:
    temperatures = _values(samples, "temp")
    humidities = _values(samples, "humidity")
    reading["temp_min"] = _format_temperature(min(temperatures) if temperatures else None, units)
    reading["temp_max"] = _format_temperature(max(temperatures) if temperatures else None, units)
    reading["humidity_min"] = "—" if not humidities else str(int(round(min(humidities))))
    reading["humidity_max"] = "—" if not humidities else str(int(round(max(humidities))))
    return reading


def format_sensor(name: str, dps: dict[str, Any] | None, units: str, error: str | None = None) -> dict[str, Any]:
    temperature = humidity = battery = None
    if dps and not error:
        temperature = _temperature_c(_pick(dps, _TEMP_DPS))
        humidity = _tenths(_pick(dps, _HUMIDITY_DPS))
        battery = _number(_pick(dps, _BATTERY_DPS))
    battery_percent = None if battery is None else int(round(battery))
    reading = {
        "name": name,
        "temperature": _format_temperature(temperature, units),
        "humidity": "—" if humidity is None else str(int(round(humidity))),
        "battery": "—" if battery_percent is None else str(battery_percent),
        "battery_low": battery_percent is not None and battery_percent < LOW_BATTERY_PERCENT,
        "error": error,
        "celsius": temperature,
        "humidity_pct": humidity,
    }
    return apply_range(reading, [], units)


def _error_text(exc: BaseException) -> str:
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


async def _disconnect(client: Any, address: str) -> None:
    try:
        await client.disconnect()
    except Exception:
        logger.debug("disconnect failed for %s", address, exc_info=True)


async def _connect(address: str):
    """Let BlueZ scan and connect from the MAC.

    A BleakScanner plus BleakClient(device) calls Connect while discovery is
    still held, and that Connect times out on BlueZ. The working reader passes
    only the address so BlueZ releases its own scan before connecting.
    """
    from bleak import BleakClient, BleakError

    client = BleakClient(address, timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        await client.connect(timeout=CONNECT_TIMEOUT_SECONDS)
    except (TimeoutError, BleakError, OSError) as exc:
        await _disconnect(client, address)
        raise TimeoutError(f"could not connect to {address} ({_error_text(exc)})") from exc
    return client


async def _read_one(sensor: dict[str, str]) -> dict[str, Any]:
    from bleak import BleakError

    from plugins.weather.tuya_ble_v4 import TuyaV4Error, read_v4

    if not sensor["uuid"]:
        raise TuyaV4Error("uuid is required")
    last_error: Exception | None = None
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            client = await _connect(sensor["address"])
        except TimeoutError as exc:
            last_error = exc
            logger.warning(
                "Tuya sensor %s connect attempt %s/%s failed: %s",
                sensor["name"],
                attempt,
                READ_ATTEMPTS,
                _error_text(exc),
            )
            await asyncio.sleep(RETRY_PAUSE_SECONDS)
            continue
        try:
            return await read_v4(client, sensor["device_id"], sensor["local_key"], sensor["uuid"])
        except (TuyaV4Error, BleakError, OSError, TimeoutError) as exc:
            last_error = exc
            logger.warning(
                "Tuya sensor %s read attempt %s/%s failed: %s",
                sensor["name"],
                attempt,
                READ_ATTEMPTS,
                _error_text(exc),
            )
        finally:
            await _disconnect(client, sensor["address"])
        await asyncio.sleep(RETRY_PAUSE_SECONDS)
    assert last_error is not None
    raise last_error


async def _read_all(sensors: list[dict[str, str]]) -> list[tuple[dict[str, str], dict[str, Any] | None, Exception | None]]:
    """One adapter, one sensor at a time. Overlapping connects make BlueZ drop both."""
    results = []
    for index, sensor in enumerate(sensors):
        if index:
            await asyncio.sleep(RETRY_PAUSE_SECONDS)
        started = time.monotonic()
        try:
            dps = await _read_one(sensor)
        except Exception as exc:
            logger.warning(
                "Tuya sensor %s (%s) failed after %.1fs: %s",
                sensor["name"],
                sensor["address"],
                time.monotonic() - started,
                _error_text(exc),
            )
            results.append((sensor, None, exc))
        else:
            logger.info("Tuya sensor %s read in %.1fs", sensor["name"], time.monotonic() - started)
            results.append((sensor, dps, None))
    return results


def read_configured_sensors(settings: dict[str, Any], history_path: str | None = None) -> list[dict[str, Any]]:
    """Read every configured sensor. A failure becomes a blank reading, not a failed frame."""
    units = settings.get("units") or "metric"
    path = history_path or _history_path()
    sensors = configured_sensors(settings)
    if not sensors:
        return []
    try:
        outcomes = asyncio.run(_read_all(sensors))
    except Exception as exc:
        logger.warning("Tuya sensors were not read: %s", _error_text(exc))
        outcomes = [(sensor, None, exc) for sensor in sensors]
    readings = []
    for sensor, dps, error in outcomes:
        if error is None:
            reading = format_sensor(sensor["name"], dps, units)
            samples = record_sample(path, sensor["address"], reading["celsius"], reading["humidity_pct"])
        else:
            reading = format_sensor(sensor["name"], None, units, error=_error_text(error))
            samples = recent_samples(path, sensor["address"])
        readings.append(apply_range(reading, samples, units))
    return readings


class SensorRead:
    """Runs the Bluetooth read on a thread so it overlaps the weather request."""

    def __init__(self, settings: dict[str, Any]) -> None:
        self._settings = settings
        self._result: list[dict[str, Any]] = []
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not configured_sensors(self._settings):
            return
        self._thread = threading.Thread(target=self._run, name="tuya-sensor", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self._result = read_configured_sensors(self._settings)
        except Exception as exc:
            logger.warning("Tuya sensors were not read: %s", exc)
            self._result = []

    def finish(self) -> list[dict[str, Any]]:
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        return self._result
