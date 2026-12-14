#!/usr/bin/env python3
"""
T16 -- Power sweep: commanded versus delivered battery power.  (CHANGES STATE)

Thesis, Chapter 3, Table 3.1, test T16.

WHAT IT DOES
    Sweeps the battery power setpoint (register 46003) across the range in both
    directions, holds each point for --dwell s and records for each point:
        commanded          the setpoint that was written
        delivered          what the battery actually did
        headroom           what 46018 / 46020 reported as available at that moment
        SoC and voltage    battery state of charge and port voltage
    Then reports the linear region, the points where the power was limited, and
    whether the limits agree with the headroom registers.

    The thesis run: -6 kW to +6 kW in 1 kW steps, 15 s each. The power stayed
    within about +/-5 % of the setpoint up to +/-5 kW; at 6 kW the current limit
    reported by the BMS applied.
    The port voltage followed the battery current: the voltage is set by the battery.

READ THIS BEFORE RUNNING
    * Needs headroom in both directions, so mid SoC (40-70 %).
    * The sweep goes to +/- MAX W. Set --max to something your set-up allows;
      the default is deliberately modest.
    * Watch the first few points. If the inverter does something unexpected,
      press Ctrl-C -- the script restores the settings in a finally block.

RUN
    python3 t16_power_sweep.py <INVERTER_IP> --arm
    python3 t16_power_sweep.py <INVERTER_IP> --arm --max 6000 --step 1000 --dwell 15

Evaluate with analysis/plot_power_sweep.py.
"""

import sys
import time

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "common"))
import mb  # noqa: E402  (common/mb.py logs every read/write automatically)

MAX_DEFAULT = 4000
STEP_DEFAULT = 1000
DWELL_DEFAULT = 15
WATCHDOG = 60


def opt(name, default, cast=str):
    argv = sys.argv[1:]
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return cast(argv[i + 1])
    return default


def settle_mean(client, dwell):
    vals, end = [], time.time() + dwell
    while time.time() < end:
        try:
            vals.append(client.read("bat1_power"))
        except Exception:
            pass
        time.sleep(0.5)
    tail = vals[len(vals) // 2:] if len(vals) > 4 else vals
    return sum(tail) / len(tail) if tail else float("nan")


def main():
    ip, unit = mb.args_or_defaults()
    pmax = int(opt("--max", MAX_DEFAULT, int))
    step = int(opt("--step", STEP_DEFAULT, int))
    dwell = int(opt("--dwell", DWELL_DEFAULT, int))

    ladder = list(range(-pmax, pmax + 1, step))
    ladder.sort(key=lambda v: (abs(v), v))     # start small, work outwards

    mb.rule(f"TEST 16  control envelope sweep  ->  {ip}:{mb.PORT} unit {unit}")
    print(f"  sweep +/-{pmax} W in {step} W steps, {dwell} s each, "
          f"{len(ladder)} points, about {len(ladder)*dwell/60:.0f} min")
    print("  order: smallest magnitude first, so anything alarming shows up early")
    mb.require_arm(f"sweeps the battery setpoint over +/-{pmax} W")

    client = mb.Client(ip, unit)
    saved_ctl = saved_to = None
    rows = []

    try:
        saved_ctl = client.read_int("remote_control")
        saved_to = client.read_int("remote_timeout_set")
        wm = client.read_int("work_mode")
        soc0 = client.read("bms1_soc")
        print(f"\n  work mode {wm} ({mb.WORK_MODES.get(wm, '?')}), SoC {soc0:.0f} %")

        client.write("remote_timeout_set", WATCHDOG)
        client.write("remote_power_cmd", 0)
        client.write_raw_value("remote_control", mb.BIT_ENABLE | mb.TARGET_BATTERY)
        time.sleep(6)

        print(f"\n  {'cmd W':>8}{'delivered W':>13}{'error W':>10}{'err %':>8}"
              f"{'headroom W':>12}{'SoC':>6}{'Vbat':>8}   note")
        for cmd in ladder:
            client.write("remote_power_cmd", cmd)
            client.write("remote_timeout_set", WATCHDOG)
            got = settle_mean(client, dwell)
            head_dis = client.read("bat_max_discharge_w")
            head_chg = client.read("bat_max_charge_w")
            head = head_dis if cmd >= 0 else head_chg
            soc = client.read("bms1_soc")
            vbat = client.read("bat1_voltage")
            err = got - cmd
            pct = (err / cmd * 100) if cmd else 0.0
            note = ""
            if abs(cmd) > 0 and abs(got) < abs(cmd) * 0.7:
                note = "CLAMPED"
                if head and abs(got) <= abs(head) * 1.1:
                    note += " -- matches the headroom register"
                else:
                    note += " -- headroom register did NOT predict this"
            rows.append((cmd, got, head, soc))
            print(f"  {cmd:>+8d}{got:>13.0f}{err:>+10.0f}{pct:>+8.1f}"
                  f"{head:>12.0f}{soc:>6.0f}{vbat:>8.1f}   {note}")

    except mb.ModbusError as exc:
        print(f"\n  WRITE REFUSED: {exc}")
    except KeyboardInterrupt:
        print("\n  interrupted -- disarming")
    finally:
        print("\n  restoring ...")
        try:
            client.write("remote_power_cmd", 0)
            client.write_raw_value("remote_control", saved_ctl if saved_ctl is not None else 0)
            if saved_to is not None:
                client.write("remote_timeout_set", saved_to)
            print("  restored")
        except Exception as exc:
            print(f"  !! restore failed: {exc} -- CHECK THE INVERTER")

    client.close()

    mb.rule("VERDICT")
    linear = [r for r in rows if r[0] and abs(r[1] - r[0]) <= max(50, 0.15 * abs(r[0]))]
    if linear:
        lo = min(r[0] for r in linear)
        hi = max(r[0] for r in linear)
        print(f"  Linear region: {lo:+d} W to {hi:+d} W (within 15 % of command).")
        print("  Inside this band a setpoint is followed by the inverter.")
    clamped = [r for r in rows if r[0] and abs(r[1]) < abs(r[0]) * 0.7]
    if clamped:
        print(f"  Clamped at {len(clamped)} point(s):")
        for cmd, got, head, soc in clamped:
            print(f"    commanded {cmd:+6d} -> delivered {got:+7.0f}, "
                  f"headroom said {head:+7.0f}, SoC {soc:.0f} %")
        print()
        print("  Check whether 46018 / 46020 predicted each limited point. If not, a")
        print("  controller has to close the loop on the measured power instead.")
    else:
        print("  Nothing clamped in this range. Repeat nearer an SoC limit, where it will.")
    print()


if __name__ == "__main__":
    main()
