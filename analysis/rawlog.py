"""Shared loader for common/mb.py run folders (modbus_raw.csv, meta.json)."""

import csv
import json
import os
import statistics


def load(run_dir):
    rows = []
    with open(os.path.join(run_dir, "modbus_raw.csv"), newline="") as f:
        for r in csv.DictReader(f):
            r["t"] = float(r["t_unix"])
            try:
                r["v"] = float(r["value"]) if r["value"] not in ("", None) else None
            except ValueError:
                r["v"] = None
            rows.append(r)
    meta = {}
    mp = os.path.join(run_dir, "meta.json")
    if os.path.exists(mp):
        with open(mp) as f:
            meta = json.load(f)
    return rows, meta


def series(rows, name):
    """[(t, value)] of successful reads of one register."""
    return [(r["t"], r["v"]) for r in rows if r["op"] == "read" and r["name"] == name
            and not r["error"] and r["v"] is not None]


def writes(rows, name):
    return [(r["t"], r["v"]) for r in rows if r["op"] == "write" and r["name"] == name and not r["error"]]


def update_raster(ser):
    """Median time between changes of the value = the register's own update interval."""
    changes = [ser[i][0] for i in range(1, len(ser)) if ser[i][1] != ser[i - 1][1]]
    gaps = [b - a for a, b in zip(changes, changes[1:])]
    if len(gaps) < 3:
        return None, gaps
    return statistics.median(gaps), gaps


def latency_stats(rows, op="read"):
    lat = [float(r["latency_ms"]) for r in rows if r["op"] == op and not r["error"] and r["latency_ms"]]
    if not lat:
        return None
    lat.sort()
    pct = lambda p: lat[min(len(lat) - 1, int(round(p / 100 * (len(lat) - 1))))]
    return {"n": len(lat), "mean": statistics.mean(lat), "p50": pct(50), "p95": pct(95),
            "p99": pct(99), "max": lat[-1]}
