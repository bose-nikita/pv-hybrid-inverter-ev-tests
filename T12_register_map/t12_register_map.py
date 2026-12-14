#!/usr/bin/env python3
"""
T12 -- Register map: read the relevant Modbus registers of the inverter.   (READ ONLY)

Thesis, Chapter 3, Table 3.1, test T12.

WHAT IT DOES
    Reads the relevant Modbus registers of the hybrid inverter (identity, control
    block, limits, battery values) and prints them grouped, so that they can be
    compared with the register table of the manufacturer (FoxESS Modbus Protocol
    V1.05.04.00).

    Result in the thesis: only a battery power setpoint (in W) and current and SoC
    limits are writable; there is no register for a voltage at the battery port.

RUN
    python3 t12_register_map.py <INVERTER_IP>
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))
import mb  # noqa: E402  (common/mb.py logs every read/write automatically)

GROUPS = [
    ("identity", ["protocol_version", "model_id", "master_version", "slave_version",
                  "manager_version", "rated_power", "max_active_power"]),
    ("control block", ["remote_control", "remote_timeout_set", "remote_power_cmd",
                       "remote_countdown"]),
    ("limits", ["bat_max_chg_current", "bat_max_dis_current",
                "soc_min", "soc_max", "soc_min_ongrid"]),
    ("battery, BMS view", ["bms1_online", "bms1_soc", "bms1_voltage", "bms1_current"]),
    ("battery, inverter view", ["bat1_voltage", "bat1_current", "bat1_power",
                                "bat_max_charge_w", "bat_max_discharge_w"]),
]


def main():
    ip, unit = mb.args_or_defaults()
    client = mb.Client(ip, unit)

    mb.rule("TEST 12  register map")
    print(f"  {time.strftime('%Y-%m-%d %H:%M:%S')}   {ip}:{mb.PORT} unit {unit}")
    snap = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "values": {}}

    print()
    try:
        print(f"  {mb.MODEL_NAME:>5} model_name             {client.read_string(mb.MODEL_NAME)}")
    except Exception as exc:
        print(f"  model name: ERROR {exc}")

    for title, names in GROUPS:
        print()
        print(f"  --- {title} " + "-" * (70 - len(title)))
        for name in names:
            addr, words, typ, gain, unit_s, note = mb.R[name]
            try:
                raw = client.read_int(name)
            except Exception as exc:
                print(f"  {addr:>5} {name:<22} ERROR {exc}")
                continue
            eng = raw / gain
            snap["values"][name] = eng
            extra = ""
            if name.endswith("_version"):
                extra = f"  <- 0x{raw:04X}"
            elif name == "remote_control":
                extra = "  <- " + mb.describe_remote_control(raw)
            print(f"  {addr:>5} {name:<22}{eng:>12.2f} {unit_s:<4}{extra}")

    client.close()

    if mb.LOG.dir:
        with open(os.path.join(mb.LOG.dir, "snapshot.json"), "w") as f:
            json.dump(snap, f, indent=2)
        print(f"\n  machine-readable copy: {os.path.join(mb.LOG.dir, 'snapshot.json')}")
    print()


if __name__ == "__main__":
    main()
