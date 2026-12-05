import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from plugins.weather.tuya_sensors import apply_range, configured_sensors, format_sensor, record_sample, recent_samples


def test_configured_sensors_skip_blank_rows():
    settings = {
        "sensorName[]": ["Living room", ""],
        "sensorAddress[]": ["dc:23:50:a7:06:de", ""],
        "sensorDeviceId[]": ["abc", ""],
        "sensorLocalKey[]": ["secret", ""],
        "sensorUuid[]": ["uuid-1", ""],
    }
    sensors = configured_sensors(settings)
    assert sensors == [
        {
            "name": "Living room",
            "address": "DC:23:50:A7:06:DE",
            "device_id": "abc",
            "local_key": "secret",
            "uuid": "uuid-1",
        }
    ]


def test_format_sensor_scales_temperature_and_flags_low_battery():
    reading = format_sensor("Room", {"1": 225, "2": 47, "4": 14}, "metric")
    assert reading["temperature"] == "22.5"
    assert reading["celsius"] == 22.5
    assert reading["humidity"] == "47"
    assert reading["battery"] == "14"
    assert reading["battery_low"] is True


def test_format_sensor_scales_single_digit_temperature_tenths():
    reading = format_sensor("Room", {"1": 18, "2": 47, "4": 80}, "metric")
    assert reading["temperature"] == "1.8"
    assert reading["celsius"] == 1.8
    assert reading["humidity"] == "47"
    assert reading["humidity_pct"] == 47
    assert reading["battery"] == "80"
    assert reading["battery_low"] is False


def test_format_sensor_converts_to_fahrenheit():
    reading = format_sensor("Room", {"1": 225, "2": 47, "4": 80}, "imperial")
    assert reading["temperature"] == "72.5"
    assert reading["battery_low"] is False


def test_format_sensor_missing_reading():
    reading = format_sensor("Room", None, "metric", error="offline")
    assert reading["temperature"] == "—"
    assert reading["temp_min"] == "—"
    assert reading["battery_low"] is False


def test_history_keeps_24h_min_max_and_drops_older_samples():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "sensor-history.json")
        now = 1_700_000_000
        record_sample(path, "AA:BB", 18.0, 40, now=now - 25 * 3600)
        record_sample(path, "AA:BB", 21.2, 55, now=now - 3600)
        samples = record_sample(path, "AA:BB", 22.5, 47, now=now)
        assert recent_samples(path, "AA:BB", now=now) == samples
        assert len(samples) == 2
        reading = apply_range(format_sensor("Room", {"1": 225, "2": 47, "4": 80}, "metric"), samples, "metric")
        assert reading["temp_min"] == "21.2"
        assert reading["temp_max"] == "22.5"
        assert reading["humidity_min"] == "47"
        assert reading["humidity_max"] == "55"
