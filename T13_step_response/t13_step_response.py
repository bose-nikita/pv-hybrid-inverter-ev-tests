#!/usr/bin/env python3
"""
T13 -- Step response of the battery power to a Modbus setpoint.   (CHANGES STATE)

Thesis, Chapter 3, Table 3.1, test T13.

WHAT IT DOES
    Writes power steps to register 46003 (active power command, negative = charge,
    positive = discharge), with register 46001 selecting the battery as target, and
    records how fast the battery power follows. The thesis reports steps of up to
    6 kW (16 steps in 5 runs); the inverter reached each new setpoint within
    0.6-1.7 s.

    Two step profiles:
      default   0 -> +400 -> +900 -> 0 -> -400 -> 0 W
      --big     0 -> +3000 -> +6000 -> 0 W

BEFORE YOU RUN IT
    * Battery SoC between roughly 40 % and 80 % so the BMS is not limiting.
    * Steady conditions; without PV generation the results are cleanest.
    * The original settings of the control block are restored at the end,
      also after Ctrl-C.

RUN
    python3 t13_step_response.py <INVERTER_IP> --arm
    python3 t13_step_response.py <INVERTER_IP> --arm --big

Evaluate with analysis/plot_step_response.py.
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common"))
import mb  # noqa: E402  (common/mb.py logs every read/write automatically)

OBS = "bat1_power"       # observed register (battery power, inverter view)
POLL = 0.25              # s between reads of the observed register
DWELL = 25               # s per step
SETTLE_BAND = 0.10       # settled = within max(50 W, 10 % of the step)
WATCHDOG = 60            # s, remote-control watchdog (46002)


def track(client, write_fn, label, previous):
    """Write one step and record the response for DWELL seconds."""
    t0 = time.time()
    write_fn()
    t_write = time.time()

    samples = []
    while time.time() < t_write + DWELL:
        try:
            value = client.read(OBS)
        except Exception:
            time.sleep(POLL)
            continue
        samples.append((time.time() - t_write, value))
        time.sleep(POLL)
    if not samples:
        return None

    final = samples[-1][1]
    step = final - previous
    t_move = t_63 = t_settle = settle_since = None
    if abs(step) > 40:
        for t, v in samples:
            if t_move is None and abs(v - previous) > 0.10 * abs(step):
                t_move = t
            if t_63 is None and (v - previous) / step >= 0.63:
                t_63 = t
            if abs(v - final) <= max(50.0, SETTLE_BAND * abs(step)):
                settle_since = t if settle_since is None else settle_since
                if t_settle is None and t - settle_since >= 2.0:
                    t_settle = settle_since
            else:
                settle_since = None

    return {"label": label, "from": previous, "final": final, "step": step,
            "t_move": t_move, "t_63": t_63, "t_settle": t_settle,
            "write_ms": (t_write - t0) * 1000}


def fmt(v):
    return f"{v:.2f}" if v is not None else "  --  "


def main():
    ip, unit = mb.args_or_defaults()
    big = "--big" in sys.argv[1:]
    profile = [0, 3000, 6000, 0] if big else [0, 400, 900, 0, -400, 0]

    mb.rule(f"TEST 13  step response  ->  {ip}:{mb.PORT} unit {unit}")
    print(f"  steps {profile} W, observing {OBS} every {POLL:.2f} s, {DWELL} s per step")
    mb.require_arm("writes battery power setpoints to 46003 and restores the control block afterwards")

    client = mb.Client(ip, unit)
    saved = {"ctl": client.read_int("remote_control"),
             "to": client.read_int("remote_timeout_set")}
    print(f"  {'setpoint':<12}{'from':>10}{'final':>10}{'step':>10}"
          f"{'t_move':>9}{'t_63':>8}{'t_settle':>10}{'wr ms':>8}")
    try:
        client.write("remote_timeout_set", WATCHDOG)
        client.write("remote_power_cmd", 0)
        client.write_raw_value("remote_control", mb.BIT_ENABLE | mb.TARGET_BATTERY)
        time.sleep(6)
        current = client.read(OBS)
        for w in profile:
            def write_fn(w=w):
                client.write("remote_power_cmd", w)
                client.write("remote_timeout_set", WATCHDOG)
            m = track(client, write_fn, f"{w:+d} W", current)
            if m is None:
                print(f"  {w:+d} W  no samples")
                continue
            current = m["final"]
            print(f"  {m['label']:<12}{m['from']:>10.0f}{m['final']:>10.0f}{m['step']:>10.0f}"
                  f"{fmt(m['t_move']):>9}{fmt(m['t_63']):>8}{fmt(m['t_settle']):>10}"
                  f"{m['write_ms']:>8.0f}")
    except mb.ModbusError as exc:
        print(f"  REFUSED: {exc}")
    except KeyboardInterrupt:
        print("  interrupted")
    finally:
        try:
            client.write("remote_power_cmd", 0)
            client.write_raw_value("remote_control", saved["ctl"])
            client.write("remote_timeout_set", saved["to"])
            print("  restored")
        except Exception as exc:
            print(f"  !! RESTORE FAILED: {exc} -- CHECK THE INVERTER BEFORE LEAVING")
        client.close()
    print()
    print("  The observed register only updates every ~0.6 s, so all times are upper bounds.")
    print()


if __name__ == "__main__":
    main()
