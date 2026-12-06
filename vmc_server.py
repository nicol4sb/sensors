#!/usr/bin/env python3



import gzip
import hashlib
from pathlib import Path

import asyncio

import csv
import json
import math
import tempfile

import os

import struct

import threading
import time

from datetime import datetime, timedelta



from bleak import BleakScanner

from flask import Response, url_for, Flask, jsonify, render_template_string, request





# ============================================================

# Configuration

# ============================================================



COMPANY_ID = 0x0059

# Persist beside the script by default, independent of the launch directory.
# Deployments may point at an existing data directory with VMC_DATA_DIR.
_data_dir_override = os.environ.get("VMC_DATA_DIR", "").strip()
DATA_DIR = os.path.expanduser(_data_dir_override) if _data_dir_override else "vmc_data"
if not os.path.isabs(DATA_DIR):
    DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), DATA_DIR)
DATA_DIR = os.path.abspath(DATA_DIR)



SENSORS = {

    1: {

        "name": "salon",

        "color": "#ff5a5f",

        "file": "sensor1.csv",

    },

    2: {

        "name": "Parents",

        "color": "#35d07f",

        "file": "sensor2.csv",

    },

    3: {

        "name": "buanderie",

        "color": "#5da9ff",

        "file": "sensor3.csv",

    },

    4: {

        "name": "Outside",

        "color": "#f5b942",

        "file": "sensor4.csv",

    },

    5: {

        "name": "Sensor 5",

        "color": "#b38cff",

        "file": "sensor5.csv",

    },

    6: {

        "name": "Sensor 6",

        "color": "#36c9c6",

        "file": "sensor6.csv",

    },

}





# ============================================================

# Shared data

# ============================================================



latest_data = {}



data_lock = threading.Lock()
csv_lock = threading.Lock()
scanner_lock = threading.Lock()
history_cache_lock = threading.Lock()
history_cache = {}

scanner_state = {
    "running": False,
    "status": "starting",
    "restart_count": 0,
    "last_error": None,
    "last_started": None,
}





# ============================================================

# CSV storage

# ============================================================



CSV_HEADER = [

    "timestamp",

    "sequence",

    "temperature_c",

    "humidity_percent",

    "battery_mv",

    "rssi",

]





def ensure_data_directory():

    os.makedirs(DATA_DIR, exist_ok=True)



    for sensor in SENSORS.values():

        path = os.path.join(DATA_DIR, sensor["file"])



        if not os.path.exists(path):

            with open(path, "w", newline="") as f:

                writer = csv.writer(f)

                writer.writerow(CSV_HEADER)





def write_csv(sensor_id, packet):

    sensor = SENSORS[sensor_id]

    path = os.path.join(DATA_DIR, sensor["file"])



    row = [

        packet["timestamp"],

        packet["sequence"],

        f"{packet['temperature']:.2f}",

        f"{packet['humidity']:.2f}",

        packet["battery_mv"],

        packet["rssi"],

    ]



    with csv_lock:

        with open(path, "a", newline="") as f:

            writer = csv.writer(f)

            writer.writerow(row)





# ============================================================

# LiPo battery estimate

#

# Approximate 1S LiPo state of charge from voltage.

# This is deliberately shown as an estimate.

# ============================================================



LIPO_CURVE = [

    (3.30, 0),

    (3.46, 10),

    (3.58, 20),

    (3.63, 30),

    (3.66, 50),

    (3.84, 70),

    (3.94, 80),

    (4.05, 90),

    (4.17, 100),

    (4.20, 100),

]





def battery_percent(voltage):

    if voltage <= LIPO_CURVE[0][0]:

        return 0



    if voltage >= LIPO_CURVE[-1][0]:

        return 100



    for i in range(len(LIPO_CURVE) - 1):

        v1, p1 = LIPO_CURVE[i]

        v2, p2 = LIPO_CURVE[i + 1]



        if v1 <= voltage <= v2:

            fraction = (voltage - v1) / (v2 - v1)

            percent = p1 + fraction * (p2 - p1)



            return max(

                0,

                min(100, int(round(percent))),

            )



    return 0





# ============================================================

# Historical data

# ============================================================



class HistoryAggregator:
    """Keep recent detail and stream older readings into UTC-aligned averages."""

    def __init__(self, now):
        self.now_ms = now.timestamp() * 1000
        self.recent = []
        self.buckets = {}

    def add(self, point):
        age_ms = self.now_ms - point["timestamp_ms"]
        if age_ms <= 86400000:
            self.recent.append(point)
            return
        period_ms = 3600000 if age_ms <= 30 * 86400000 else 86400000
        self.add_bucket(point, period_ms, point["temperature"], point["humidity"], 1)

    def add_bucket(self, point, period_ms, temperature_sum, humidity_sum, count):
        key = (period_ms, int(point["timestamp_ms"] // period_ms))
        bucket = self.buckets.get(key)
        if bucket is None:
            bucket = {"latest": point, "temperature": 0.0,
                      "humidity": 0.0, "count": 0, "period_ms": period_ms}
            self.buckets[key] = bucket
        bucket["temperature"] += temperature_sum
        bucket["humidity"] += humidity_sum
        bucket["count"] += count
        if point["timestamp_ms"] > bucket["latest"]["timestamp_ms"]:
            bucket["latest"] = point

    def advance(self, now):
        """Age summaries without rereading source CSVs; retain unrounded sums."""
        self.now_ms = now.timestamp() * 1000
        recent, self.recent = self.recent, []
        changed = False
        for point in recent:
            changed |= self.now_ms - point["timestamp_ms"] > 86400000
            self.add(point)
        for key, bucket in list(self.buckets.items()):
            if key[0] == 3600000 and self.now_ms - bucket["latest"]["timestamp_ms"] > 30 * 86400000:
                del self.buckets[key]
                self.add_bucket(bucket["latest"], 86400000, bucket["temperature"],
                                bucket["humidity"], bucket["count"])
                changed = True
        return changed

    def points(self):
        points = list(self.recent)
        for bucket in self.buckets.values():
            points.append({
                **bucket["latest"],
                "temperature": round(bucket["temperature"] / bucket["count"], 2),
                "humidity": round(bucket["humidity"] / bucket["count"], 2),
                "sample_count": bucket["count"],
                "period_seconds": bucket["period_ms"] // 1000,
            })
        return points


def history_point(row):
    timestamp = datetime.fromisoformat(row["timestamp"])
    return {
        "timestamp": row["timestamp"], "timestamp_ms": timestamp.timestamp() * 1000,
        "sequence": int(row["sequence"]), "temperature": float(row["temperature_c"]),
        "humidity": float(row["humidity_percent"]), "battery_mv": int(row["battery_mv"]),
        "rssi": int(row["rssi"]),
    }


def file_signature(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def save_history_cache(path, entry, source_mode):
    aggregator = entry["aggregator"]
    payload = {key: value for key, value in entry.items() if key != "aggregator"}
    payload.update(version=1, recent=aggregator.recent, buckets=list(aggregator.buckets.values()))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=DATA_DIR, prefix=".history-cache-", delete=False) as output:
            temporary = output.name
            # Match source CSV access, including launches under different accounts.
            os.fchmod(output.fileno(), source_mode & 0o666)
            json.dump(payload, output, separators=(",", ":"))
        os.replace(temporary, path)
    except OSError as error:
        print(f"Could not persist history cache {path}: {error}")
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def load_history_cache(path, now):
    try:
        with open(path) as source:
            payload = json.load(source)
        if payload["version"] != 1:
            return None
        aggregator = HistoryAggregator(now)
        aggregator.recent = payload.pop("recent")
        for bucket in payload.pop("buckets"):
            point = bucket["latest"]
            aggregator.buckets[(bucket["period_ms"], int(point["timestamp_ms"] // bucket["period_ms"]))] = bucket
        # Validate essential metadata before accepting a rebuildable sidecar.
        assert len(payload["signature"]) == 4 and payload["offset"] >= 0
        payload["aggregator"] = aggregator
        return payload
    except (OSError, ValueError, KeyError, TypeError, AssertionError, ZeroDivisionError):
        return None


def cached_sensor_history(sensor_id, sensor, now):
    """Incrementally summarize append-only CSVs; replacement/truncation rebuilds."""
    path = os.path.join(DATA_DIR, sensor["file"])
    cache_path = os.path.join(DATA_DIR, f".history-cache-{sensor_id}.json")
    entry = history_cache.get(path)
    if entry is None:
        entry = load_history_cache(cache_path, now)
    # The caller owns history_cache_lock. Keep lock ordering cache -> CSV.
    with csv_lock:
        if not os.path.exists(path):
            history_cache.pop(path, None)
            return {"aggregator": HistoryAggregator(now), "latest": None, "last_full_charge": None}
        with open(path, "rb") as source:
            source_stat = os.fstat(source.fileno())
            source_mode = source_stat.st_mode
            signature = file_signature(source_stat)
            previous = entry["signature"] if entry else None
            # Same inode with growth is the supported append path. Same-size edits,
            # truncation, and atomic replacement all invalidate derived summaries.
            if previous is not None and (previous[:2] != signature[:2]
                    or signature[2] < previous[2]
                    or (signature[2] == previous[2] and signature[3] != previous[3])):
                entry = None
            if entry is None:
                entry = dict(aggregator=HistoryAggregator(now), signature=signature,
                             offset=0, latest=None, last_full_charge=None)
                dirty = True
            else:
                dirty = entry["aggregator"].advance(now)
            source.seek(entry["offset"])
            if entry["offset"] == 0:
                header = source.readline()
                if next(csv.reader([header.decode("utf-8")]), []) != CSV_HEADER:
                    raise ValueError(f"Unexpected CSV header in {path}")
                entry["offset"] = source.tell()
            while True:
                line = source.readline()
                if not line or not line.endswith(b"\n"):
                    break  # Retry a partially appended row on the next request.
                entry["offset"] = source.tell()
                dirty = True
                try:
                    row = next(csv.DictReader([line.decode("utf-8")], fieldnames=CSV_HEADER))
                    point = history_point(row)
                except (ValueError, KeyError, TypeError, UnicodeError, csv.Error):
                    continue
                entry["aggregator"].add(point)
                if entry["latest"] is None or point["timestamp_ms"] >= entry["latest"]["timestamp_ms"]:
                    entry["latest"] = point
                if battery_percent(point["battery_mv"] / 1000.0) == 100:
                    full = entry["last_full_charge"]
                    if full is None or point["timestamp_ms"] > datetime.fromisoformat(full).timestamp() * 1000:
                        entry["last_full_charge"] = point["timestamp"]
            entry["signature"] = signature
    history_cache[path] = entry
    if dirty:
        save_history_cache(cache_path, entry, source_mode)
    return entry


def read_cached_history(hours=None):
    now = datetime.now().astimezone()
    cutoff = -float("inf") if hours is None else (now - timedelta(hours=hours)).timestamp() * 1000
    result = {}
    with history_cache_lock:
        for sensor_id, sensor in SENSORS.items():
            entry = cached_sensor_history(sensor_id, sensor, now)
            points = [point for point in entry["aggregator"].points() if point["timestamp_ms"] >= cutoff]
            points.sort(key=lambda point: point["timestamp_ms"])
            result[str(sensor_id)] = dict(name=sensor["name"], color=sensor["color"], points=points)
    return result


CHART_POINT_LIMIT = 180
CHART_PERIODS = (
    1, 5, 10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800,
    21600, 43200, 86400, 172800, 604800, 1209600, 2592000, 7776000, 31536000,
)


def chart_samples(aggregator):
    # Use the original sums so regrouping old averages retains their weights.
    for point in aggregator.recent:
        yield (int(point["timestamp_ms"]), point["temperature"], point["humidity"], 1, 0)
    for bucket in aggregator.buckets.values():
        yield (int(bucket["latest"]["timestamp_ms"]), bucket["temperature"],
               bucket["humidity"], bucket["count"], bucket["period_ms"] // 1000)


def chart_points(samples, period):
    if not period:
        return sorted([stamp, temperature, humidity]
                      for stamp, temperature, humidity, _, _ in samples)

    buckets = {}
    for stamp, temperature_sum, humidity_sum, count, _ in samples:
        key = stamp // (period * 1000)
        bucket = buckets.setdefault(key, [stamp, 0.0, 0.0, 0])
        bucket[0] = max(bucket[0], stamp)
        bucket[1] += temperature_sum
        bucket[2] += humidity_sum
        bucket[3] += count
    return [[stamp, round(temp / count, 2), round(humidity / count, 2)]
            for stamp, temp, humidity, count in sorted(buckets.values())]


def read_chart_history(hours, window=None, point_limit=CHART_POINT_LIMIT):
    now = datetime.now().astimezone()
    end = int(now.timestamp() * 1000)
    cutoff = -math.inf if hours is None else end - hours * 3600000
    if window is not None:
        cutoff, end = window
    earliest, latest = math.inf, -math.inf
    visible_start, visible_end = math.inf, -math.inf
    period = 0
    series = []
    with history_cache_lock:
        for sensor_id, sensor in SENSORS.items():
            entry = cached_sensor_history(sensor_id, sensor, now)
            samples = []
            for sample in chart_samples(entry["aggregator"]):
                stamp = sample[0]
                if stamp > end:
                    continue
                earliest = min(earliest, stamp)
                latest = max(latest, stamp)
                if stamp >= cutoff:
                    samples.append(sample)
                    visible_start = min(visible_start, stamp)
                    visible_end = max(visible_end, stamp)
                    period = max(period, sample[4])
            if samples:
                series.append((sensor, samples))

    if period or any(len(samples) > point_limit for _, samples in series):
        # UTC-aligned intervals can have a partial bucket at both ends.
        minimum = max(period, (visible_end - visible_start) / (1000 * (point_limit - 1)))
        period = next((p for p in CHART_PERIODS if p >= minimum), None)
        if period is None:
            period = math.ceil(minimum / CHART_PERIODS[-1]) * CHART_PERIODS[-1]

    return {
        "spanHours": (latest - earliest) / 3600000 if latest >= earliest else 0,
        "periodSeconds": period,
        "sensors": [
            {"name": sensor["name"], "color": sensor["color"], "points": chart_points(samples, period)}
            for sensor, samples in series
        ],
    }


def read_history(hours=None, aggregate=False):
    if aggregate:
        return read_cached_history(hours)

    result = {}



    now = datetime.now().astimezone()
    cutoff = None



    if hours is not None:

        cutoff = (

            now - timedelta(hours=hours)

        )



    with csv_lock:

        for sensor_id, sensor in SENSORS.items():

            path = os.path.join(

                DATA_DIR,

                sensor["file"],

            )



            points = []



            if os.path.exists(path):

                try:

                    with open(path, "r", newline="") as f:

                        reader = csv.DictReader(f)



                        for row in reader:

                            try:

                                timestamp = datetime.fromisoformat(

                                    row["timestamp"]

                                )



                                if (

                                    cutoff is not None

                                    and timestamp < cutoff

                                ):

                                    continue



                                point = {

                                    "timestamp":

                                        row["timestamp"],



                                    "timestamp_ms":

                                        timestamp.timestamp() * 1000.0,



                                    "sequence":

                                        int(row["sequence"]),



                                    "temperature":

                                        float(row["temperature_c"]),



                                    "humidity":

                                        float(row["humidity_percent"]),



                                    "battery_mv":

                                        int(row["battery_mv"]),



                                    "rssi":

                                        int(row["rssi"]),

                                }
                                points.append(point)



                            except (

                                ValueError,

                                KeyError,

                                TypeError,

                            ):

                                continue



                except OSError as error:

                    print(

                        f"Could not read {path}: {error}"

                    )



            points.sort(

                key=lambda p: p["timestamp_ms"]

            )



            result[str(sensor_id)] = {

                "name": sensor["name"],

                "color": sensor["color"],

                "points": points,

            }



    return result





# ============================================================

# BLE packet parser

#

# 12 bytes:

#

# byte 0      protocol

# byte 1      sensor ID

# byte 2-5    sequence uint32 LE

# byte 6-7    temperature x100 int16 LE

# byte 8-9    humidity x100 uint16 LE

# byte 10-11  battery mV uint16 LE

# ============================================================



def parse_sensor_packet(data):

    if len(data) != 12:

        return None



    (

        protocol,

        sensor_id,

        sequence,

        temperature_raw,

        humidity_raw,

        battery_mv,

    ) = struct.unpack("<BBIhHH", data)



    if protocol != 1:

        return None



    voltage = battery_mv / 1000.0



    return {

        "protocol": protocol,

        "sensor_id": sensor_id,

        "sequence": sequence,

        "temperature": temperature_raw / 100.0,

        "humidity": humidity_raw / 100.0,

        "battery_mv": battery_mv,

        "battery_voltage": voltage,

        "battery_percent": battery_percent(voltage),

    }





# ============================================================

# BLE callback

# ============================================================



def detection_callback(device, advertisement_data):

    payload = (

        advertisement_data

        .manufacturer_data

        .get(COMPANY_ID)

    )



    if payload is None:

        return



    packet = parse_sensor_packet(bytes(payload))



    if packet is None:

        return



    sensor_id = packet["sensor_id"]



    if sensor_id not in SENSORS:

        return



    sensor = SENSORS[sensor_id]



    with data_lock:

        previous = latest_data.get(sensor_id)



        # Ignore repeated advertisements for the same measurement.

        if (

            previous is not None

            and previous["sequence"] == packet["sequence"]

        ):

            return



        now = datetime.now().astimezone()



        packet["timestamp"] = now.isoformat(

            timespec="seconds"

        )



        packet["rssi"] = advertisement_data.rssi

        packet["name"] = sensor["name"]

        packet["color"] = sensor["color"]



        packet["last_full_charge"] = (
            packet["timestamp"] if packet["battery_percent"] == 100
            else previous.get("last_full_charge") if previous else None
        )
        latest_data[sensor_id] = packet



    write_csv(sensor_id, packet)



    print(

        f"{now.strftime('%H:%M:%S')}  "

        f"{sensor['name']:<8}  "

        f"seq={packet['sequence']:<6}  "

        f"T={packet['temperature']:.2f} C  "

        f"RH={packet['humidity']:.2f} %  "

        f"BAT={packet['battery_voltage']:.3f} V "

        f"(~{packet['battery_percent']}%)  "

        f"RSSI={packet['rssi']} dBm"

    )





# ============================================================

# BLE scanner

# ============================================================



async def ble_scanner_session():
    """Run one BLE scanning session and rebuild it after suspend/resume."""

    print()
    print("Starting BLE scanner...")

    scanner = BleakScanner(
        detection_callback=detection_callback
    )

    await scanner.start()

    with scanner_lock:
        scanner_state["running"] = True
        scanner_state["status"] = "running"
        scanner_state["last_error"] = None
        scanner_state["last_started"] = (
            datetime.now().astimezone().isoformat(timespec="seconds")
        )

    print("BLE scanner running.")

    last_tick = time.monotonic()

    try:
        while True:
            await asyncio.sleep(5)

            now_tick = time.monotonic()
            gap = now_tick - last_tick
            last_tick = now_tick

            # Normally this loop wakes every ~5 seconds. A much larger gap
            # means the machine probably slept or the process was stalled.
            # Rebuilding the Bleak scanner gives BlueZ a clean session.
            if gap > 30:
                raise RuntimeError(
                    f"system sleep/stall detected ({gap:.1f} s gap)"
                )

    finally:
        with scanner_lock:
            scanner_state["running"] = False
            scanner_state["status"] = "restarting"

        try:
            await scanner.stop()
        except Exception as error:
            print(f"BLE scanner stop warning: {error}")


async def ble_supervisor():
    """Keep BLE scanning alive for the lifetime of the web server."""

    while True:
        try:
            await ble_scanner_session()

        except Exception as error:
            message = f"{type(error).__name__}: {error}"

            with scanner_lock:
                scanner_state["running"] = False
                scanner_state["status"] = "restarting"
                scanner_state["restart_count"] += 1
                scanner_state["last_error"] = message

            print()
            print(f"BLE scanner problem: {message}")
            print("Restarting BLE scanner in 5 seconds...")
            print()

            await asyncio.sleep(5)


def run_ble():
    try:
        asyncio.run(ble_supervisor())
    except Exception as error:
        message = f"{type(error).__name__}: {error}"

        with scanner_lock:
            scanner_state["running"] = False
            scanner_state["status"] = "stopped"
            scanner_state["last_error"] = message

        print(f"BLE worker stopped unexpectedly: {message}")

# ============================================================

# Flask

# ============================================================



app = Flask(__name__)





# ============================================================

# Dashboard HTML

# ============================================================



PAGE = r"""
<!DOCTYPE html>

<html lang="en">

<head>

<meta charset="utf-8">

<meta

    name="viewport"

    content="width=device-width, initial-scale=1">

<meta

    name="theme-color"

    content="#090d14">

<title>VMC Monitor</title>
<style>
html,body{margin:0;min-height:100%;background:#090d14;color:#f3f6fa;font-family:system-ui,-apple-system,sans-serif}
#launch-shell{position:fixed;inset:0;z-index:20;display:grid;place-content:center;justify-items:center;gap:16px;background:radial-gradient(circle at top,#111a28 0,#090d14 48%,#070a10 100%)}
#launch-shell[hidden]{display:none}
#launch-shell-mark{font-size:20px;font-weight:700;letter-spacing:.04em}
#launch-shell-track{width:112px;height:2px;overflow:hidden;background:#202b3a}
#launch-shell-track::after{content:"";display:block;width:40%;height:100%;background:#69a7ff;animation:launch-progress 1.1s ease-in-out infinite alternate}
@keyframes launch-progress{from{transform:translateX(-100%)}to{transform:translateX(250%)}}
@media(prefers-reduced-motion:reduce){ #launch-shell-track::after{animation:none;width:100%}}
</style>

<link rel="manifest" href="{{ url_for('static', filename='manifest.webmanifest') }}">
<link rel="apple-touch-icon" href="{{ url_for('static', filename='icon-192.png') }}">
<link rel="stylesheet" href="{{ url_for('static', filename='dashboard.css') }}">

</head>

<body>

<div id="launch-shell" role="status" aria-label="Loading VMC Monitor">
  <div id="launch-shell-mark">VMC Monitor</div>
  <div id="launch-shell-track"></div>
</div>

<div class="dashboard">

    <div class="header">

        <div class="title-area">

            <div class="logo">

                <span class="logo-wave">⌁</span>

            </div>

            <div>

                <h1 class="title">

                    VMC Monitor

                </h1>

                <div class="subtitle">

                    Environmental sensors

                </div>

            </div>

        </div>

        <div class="history-controls" role="group" aria-label="History time range">
            <button type="button" data-hours="1" aria-pressed="false">1h</button>
            <button type="button" data-hours="12" aria-pressed="false">12h</button>
            <button type="button" data-hours="24" class="active" aria-pressed="true">1d</button>
            <button type="button" data-hours="168" aria-pressed="false">7d</button>
            <button type="button" data-hours="all" aria-pressed="false">All</button>
        </div>

    </div>

    <div

        id="sensor-grid"

        class="sensor-grid">

    </div>
    <div id="sensor-loading" class="loading-note" role="status" hidden>Loading readings…</div>

    <div class="charts">
        <div id="history-loading" class="loading-note" role="status" hidden>Loading chart data…</div>

        <div class="chart-card">

            <div class="chart-heading">

                <div class="chart-title">

                    Temperature

                </div>

                <span class="chart-date"></span>
                <div class="chart-unit">

                    °C

                </div>

            </div>

            <div class="chart-container">

                <canvas

                    id="temperature-chart">

                </canvas>

            </div>

        </div>

        <div class="chart-card">

            <div class="chart-heading">

                <div class="chart-title">

                    Relative Humidity

                </div>

                <span class="chart-date"></span>
                <div class="chart-unit">

                    %

                </div>

            </div>

            <div class="chart-container">

                <canvas

                    id="humidity-chart">

                </canvas>

            </div>

        </div>

    </div>

    <div class="footer">
        <button id="zoom-back" type="button" hidden>Back</button>
        <span id="zoom-label" aria-live="polite">Drag to pan · Double-click or pinch to zoom</span>

        <span class="status-dot"></span>

        <span id="status">

            Waiting for BLE advertisements

        </span>

    </div>

</div>

<dialog id="sensor-details" class="sensor-details" aria-labelledby="sensor-details-title">
    <div class="sensor-details-header">
        <div>
            <p id="sensor-details-id" class="sensor-details-id"></p>
            <h2 id="sensor-details-title"></h2>
        </div>
        <button id="sensor-details-close" type="button" aria-label="Close sensor details" autofocus>×</button>
    </div>
    <div id="sensor-details-body" class="sensor-details-body"></div>
</dialog>
<script src="{{ url_for('static', filename='charts.js') }}" defer></script>
<script src="{{ url_for('static', filename='dashboard.js') }}" defer></script>
<script id="chart-library" src="{{ url_for('static', filename='chart-4.4.7.js') }}" defer></script>

</body>

</html>
"""





# ============================================================

# Flask routes

# ============================================================



# Fingerprint the shell so updates invalidate browser and service-worker caches.
ASSETS = ("dashboard.css", "charts.js", "dashboard.js", "chart-4.4.7.js",
          "manifest.webmanifest", "icon-192.png", "icon-512.png")
asset_bytes = {name: (Path(app.static_folder) / name).read_bytes() for name in ASSETS}
asset_versions = {name: hashlib.sha256(data).hexdigest()[:16] for name, data in asset_bytes.items()}
compressed = {name: gzip.compress(data, mtime=0) for name, data in asset_bytes.items()
              if name.endswith((".css", ".js"))}
worker_source = Path(__file__).with_name("sw.js").read_text()
shell_version = hashlib.sha256((PAGE + worker_source + "".join(asset_versions.values())).encode()).hexdigest()[:16]


@app.url_defaults
def version_assets(endpoint, values):
    if endpoint == "static" and values.get("filename") in asset_versions:
        values.setdefault("v", asset_versions[values["filename"]])


@app.after_request
def cache_assets(response):
    if request.endpoint != "static":
        return response
    name = request.view_args.get("filename")
    if name not in asset_versions or response.status_code not in (200, 304):
        return response
    if name in compressed:
        if request.accept_encodings["gzip"] and response.status_code == 200:
            response.close()
            response = Response(compressed[name], content_type=response.content_type)
            response.headers["Content-Encoding"] = "gzip"
            response.set_etag(asset_versions[name] + "-gzip")
            response.make_conditional(request)
        response.vary.add("Accept-Encoding")
    if request.args.get("v") == asset_versions[name]:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


@app.get("/sw.js")
def service_worker():
    urls = ["/"] + [url_for("static", filename=name) for name in ASSETS]
    # The manifest also resolves its relative icon URLs without a version query.
    urls += ["/static/icon-192.png", "/static/icon-512.png"]
    script = worker_source.replace("__VERSION__", shell_version).replace("__URLS__", json.dumps(urls))
    return Response(script, mimetype="text/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/")

def index():

    return render_template_string(PAGE)





@app.route("/api/sensors")

def api_sensors():

    with data_lock:

        result = {

            str(sensor_id): dict(data)

            for sensor_id, data

            in latest_data.items()

        }



    now = datetime.now().astimezone().timestamp()
    for data in result.values():
        last_full = data.get("last_full_charge")
        data["days_since_full_charge"] = (
            max(0, int((now - datetime.fromisoformat(last_full).timestamp()) // 86400))
            if last_full else None
        )
    return jsonify(result)





@app.route("/api/status")
def api_status():
    with scanner_lock:
        status = dict(scanner_state)

    return jsonify(status)


@app.route("/api/history")

def api_history():

    hours_argument = request.args.get("hours")



    hours = None



    if hours_argument is not None:

        try:

            hours = float(hours_argument)



            if hours <= 0:

                hours = None



        except ValueError:

            hours = None



    return jsonify(

        read_history(hours, aggregate=True)

    )


archive_indexes = {}


def archive_window(sensor, start, end):
    """Index the time bounds of CSV blocks, including out-of-order readings."""
    path = os.path.join(DATA_DIR, sensor["file"])
    samples = []
    with csv_lock, open(path, "rb") as source:
        signature = file_signature(os.fstat(source.fileno()))
        previous, blocks, offset = archive_indexes.get(path, (None, [], 0))
        if previous != signature:
            if not previous or previous[:2] != signature[:2] or signature[2] <= previous[2]:
                blocks = []
                offset = 0
            elif blocks:
                # Reindex the final partial block along with newly appended rows.
                offset = blocks.pop()[0]
            source.seek(offset)
            if not offset:
                source.readline()
            while source.tell() < signature[2]:
                begin = source.tell()
                lines = source.readlines(65536)
                if not lines[-1].endswith(b"\n"):
                    source.seek(-len(lines.pop()), os.SEEK_CUR)
                offset = source.tell()
                if offset == begin:
                    break
                low, high = math.inf, -math.inf
                for line in lines:
                    try:
                        stamp = int(datetime.fromisoformat(line.split(b",", 1)[0].decode()).timestamp() * 1000)
                    except (UnicodeError, ValueError, OverflowError):
                        continue
                    low, high = min(low, stamp), max(high, stamp)
                blocks.append((begin, offset, low, high))
            archive_indexes[path] = signature, blocks, offset
        for begin, stop, low, high in blocks:
            if low > end or high < start:
                continue
            source.seek(begin)
            for line in source.read(stop - begin).splitlines():
                try:
                    # Most rows in boundary blocks lie outside a narrow window.
                    stamp = int(datetime.fromisoformat(line.split(b",", 1)[0].decode()).timestamp() * 1000)
                    if not start <= stamp <= end:
                        continue
                    row = next(csv.DictReader([line.decode()], fieldnames=CSV_HEADER))
                    point = history_point(row)
                    samples.append((stamp, point["temperature"], point["humidity"], 1, 0))
                except (ValueError, TypeError, UnicodeError, csv.Error, StopIteration, OverflowError):
                    continue
    return samples


@app.get("/api/chart-history")
def api_chart_history():
    if "start" in request.args or "end" in request.args:
        try:
            start = int(request.args["start"])
            end = int(request.args["end"])
            span = end - start
            visible = int(request.args.get("visible", span))
            if not 0 < visible <= span <= 2 * visible:
                raise ValueError
        except (KeyError, ValueError):
            return jsonify(error="Specify an increasing time window in milliseconds"), 400
        limit = 1 + ((CHART_POINT_LIMIT - 1) * span // visible)
        if visible > 7 * 86400000:
            return jsonify(read_chart_history(None, (start, end), limit))
        series = [(s, archive_window(s, start, end)) for s in SENSORS.values()]
        period = 0
        if any(len(rows) > limit for _, rows in series):
            period = next(p for p in CHART_PERIODS if p * 1000 * (limit - 1) >= span)
        return jsonify(periodSeconds=period, sensors=[
            dict(name=s["name"], color=s["color"], points=chart_points(rows, period))
            for s, rows in series if rows])
    value = request.args.get("hours", "24")
    if value == "all":
        return jsonify(read_chart_history(None))
    try:
        hours = float(value)
        if not math.isfinite(hours) or hours <= 0:
            raise ValueError
    except ValueError:
        return jsonify(error="hours must be a positive number or 'all'"), 400
    return jsonify(read_chart_history(hours))





# ============================================================

# Main

# ============================================================



def restore_latest_data():
    """Restore exact latest measurements and charge dates from the derived cache."""
    restored = {}
    now = datetime.now().astimezone()
    with history_cache_lock:
        for sensor_id, sensor in SENSORS.items():
            entry = cached_sensor_history(sensor_id, sensor, now)
            if entry["latest"] is None:
                continue
            packet = dict(entry["latest"])
            voltage = packet["battery_mv"] / 1000.0
            packet.update(
                sensor_id=sensor_id, protocol=1, name=sensor["name"], color=sensor["color"],
                battery_voltage=voltage, battery_percent=battery_percent(voltage),
                last_full_charge=entry["last_full_charge"],
            )
            restored[sensor_id] = packet
    with data_lock:
        latest_data.update(restored)


if __name__ == "__main__":



    ensure_data_directory()
    restore_latest_data()



    print()

    print("======================================")

    print(" VMC Environmental Monitor")

    print("======================================")

    print()



    print("CSV data directory:")

    print(f"  {os.path.abspath(DATA_DIR)}")

    print()



    ble_thread = threading.Thread(

        target=run_ble,

        daemon=True,

    )



    ble_thread.start()



    print("Web dashboard:")

    print("  http://localhost")

    print()

    print("From another device on the LAN:")

    print("  http://<computer-ip>")

    print()



    # Port 80 is a privileged port on Linux.

    # Run this script using the venv Python as root:

    #

    # sudo ~/vmc-venv/bin/python vmc_server.py



    app.run(

        host="0.0.0.0",

        port=5000,

        debug=False,

        use_reloader=False,

    )
