#!/usr/bin/env python3
"""
plot_step_response.py -- T13 evaluation: step response of the battery power to the Modbus command.

Input: one or more run folders of T13_step_response/t13_step_response.py,
e.g. repeats of the small and of the big steps.
For every write to the command register it finds the step in the observed register and
computes, with exactly the definitions of track() in t13_step_response.py:
    t_move    first sample that left the old level by > 10 % of the step
    t_63      first sample past 63 % of the step
    t_settle  start of the first 2 s window that stays within max(50 W, 10 %) of the final value
all measured from the write. The observed register only updates every ~0.6 s (its median
update interval is computed from the same data and printed), so every time is an upper
bound with that resolution.

Output (next to the first run folder, in analysis_steps/):
    step_metrics.csv                 one row per step and run
    step_summary.csv                 per command: n, mean/min/max of t_63 and t_settle
    fig_step_timeseries.png          command and response over time (first run)
    fig_step_normalized.png          all steps overlaid, normalised 0..1, time from write
    latency.txt                      Modbus read/write latency percentiles

RUN
    python3 plot_step_response.py ../T13_step_response/logs/<run1> [<run2> ...]
    options: --obs bat1_power   --cmd remote_power_cmd   --out <folder>
"""

import argparse
import csv
import os
import statistics
import sys

import rawlog

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    plt = None


def step_metrics(obs, t_w, t_next, value_cmd):
    """Exactly the definitions of track() in t13_step_response.py:
    previous = last value before the write, final = last sample of the dwell,
    t_move = first sample > 10 % of the step away from previous,
    t_63 = first sample at >= 63 % of the step,
    t_settle = start of the first 2 s that stay within max(50 W, 10 % of step) of final.
    Times are measured from the moment the write returned."""
    before = [v for t, v in obs if t < t_w]
    win = [(t, v) for t, v in obs if t_w <= t < t_next]
    if not before or len(win) < 5:
        return None
    start = before[-1]
    final = win[-1][1]
    step = final - start
    if abs(step) <= 40:
        return None
    t_move = t_63 = t_settle = None
    since = None
    for t, v in win:
        rel = t - t_w
        if t_move is None and abs(v - start) > 0.10 * abs(step):
            t_move = rel
        if t_63 is None and (v - start) / step >= 0.63:
            t_63 = rel
        if abs(v - final) <= max(50.0, 0.10 * abs(step)):
            since = rel if since is None else since
            if t_settle is None and rel - since >= 2.0:
                t_settle = since
        else:
            since = None
    slew = step / (t_settle - t_move) if (t_settle and t_move is not None and t_settle > t_move) else None
    return {"cmd": value_cmd, "from": start, "final": final, "step": step, "t_move": t_move,
            "t_63": t_63, "t_settle": t_settle, "slew": slew,
            "error_pct": (100.0 * (final - value_cmd) / value_cmd) if value_cmd else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+")
    ap.add_argument("--obs", default="bat1_power")
    ap.add_argument("--cmd", default="remote_power_cmd")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out = a.out or os.path.join(a.runs[0], "analysis_steps")
    os.makedirs(out, exist_ok=True)

    allm, rasters, first = [], [], None
    for run in a.runs:
        rows, meta = rawlog.load(run)
        obs = rawlog.series(rows, a.obs)
        cmds = rawlog.writes(rows, a.cmd)
        if len(obs) < 10 or not cmds:
            print(f"  skipped {run}: no usable data (aborted run?)")
            continue
        # drop repeated writes of the same value (13 re-writes the watchdog, not the command)
        events = []
        for t, v in cmds:
            if not events or v != events[-1][1]:
                events.append((t, v))
        r, _ = rawlog.update_raster(obs)
        if r:
            rasters.append(r)
        t_end = obs[-1][0] if obs else 0
        for k, (t_w, v) in enumerate(events):
            t_next = events[k + 1][0] if k + 1 < len(events) else t_end
            m = step_metrics(obs, t_w, t_next, v)
            if m and abs(m["step"]) >= 100:
                m["run"] = os.path.basename(run.rstrip("/\\"))
                allm.append(m)
        if first is None and events:
            first = (rows, obs, events, meta, run)
        lat = rawlog.latency_stats(rows, "read")
        latw = rawlog.latency_stats(rows, "write")
        with open(os.path.join(out, "latency.txt"), "a") as f:
            f.write(f"{os.path.basename(run)}  read {lat}\n{os.path.basename(run)}  write {latw}\n")

    raster = statistics.median(rasters) if rasters else None
    fields = ["run", "cmd", "from", "final", "step", "t_move", "t_63", "t_settle", "slew", "error_pct"]
    with open(os.path.join(out, "step_metrics.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for m in allm:
            w.writerow({k: (f"{m[k]:.3f}" if isinstance(m[k], float) else m[k]) for k in fields})

    print(f"  {len(allm)} steps from {len(a.runs)} run(s); observed register {a.obs}")
    print("  register update interval (median of changes): "
          + (f"{raster:.2f} s  -> every time below is an upper bound, resolution about {raster:.1f} s"
             if raster else "not enough changes to tell"))
    groups = {}
    for m in allm:
        groups.setdefault((m["cmd"], round(m["step"] / 100) * 100 > 0), []).append(m)
    print(f"  {'command':>9}{'dir':>3} {'n':>3} {'t_63 mean (min-max)':>24} {'t_settle mean (min-max)':>27} {'error %':>9}")
    with open(os.path.join(out, "step_summary.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["cmd_W", "direction_up", "n", "t63_mean", "t63_min", "t63_max",
                    "tsettle_mean", "tsettle_min", "tsettle_max", "error_pct_mean", "raster_s"])
        for (cmd, up), ms in sorted(groups.items()):
            t63 = [m["t_63"] for m in ms if m["t_63"] is not None]
            ts = [m["t_settle"] for m in ms if m["t_settle"] is not None]
            er = [m["error_pct"] for m in ms if m["error_pct"] is not None]
            s = lambda xs: (statistics.mean(xs), min(xs), max(xs)) if xs else (None, None, None)
            a63, ast, aer = s(t63), s(ts), s(er)
            fmt = lambda t: f"{t[0]:.2f} ({t[1]:.2f}-{t[2]:.2f})" if t[0] is not None else "--"
            print(f"  {cmd:>+9.0f}{'up' if up else 'dn':>3} {len(ms):>3} {fmt(a63):>24} {fmt(ast):>27} "
                  f"{(f'{aer[0]:+.1f}' if aer[0] is not None else '--'):>9}")
            w.writerow([cmd, up, len(ms), *a63, *ast, aer[0], raster])

    if plt is None:
        print("  matplotlib not installed -> no figures (pip install matplotlib)")
        return
    if first is None:
        print("  no usable run -> no figures")
        return
    good_runs = [first[4]] + [r for r in a.runs if r != first[4]]
    rows, obs, events, meta, run = first
    t0 = events[0][0] - 2 if events else obs[0][0]
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.step([t - t0 for t, _ in obs], [v for _, v in obs], where="post", lw=1.2, label=f"{a.obs} (measured)")
    if events:
        ct = [t - t0 for t, _ in events] + [obs[-1][0] - t0]
        cv = [v for _, v in events] + [events[-1][1]]
        ax.step(ct, cv, where="post", ls="--", lw=1, label=f"{a.cmd} (command)")
    ax.set_xlabel("time [s]")
    ax.set_ylabel("battery power [W]  (+ = discharge)")
    ax.set_title(f"Step response via Modbus ({os.path.basename(run)})")
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_step_timeseries.png"), dpi=200)

    fig, ax = plt.subplots(figsize=(7, 4))
    for runp in good_runs:
        rws, _ = rawlog.load(runp)
        ob = rawlog.series(rws, a.obs)
        if len(ob) < 10:
            continue
        ev = []
        for t, v in rawlog.writes(rws, a.cmd):
            if not ev or v != ev[-1][1]:
                ev.append((t, v))
        for k, (t_w, v) in enumerate(ev):
            t_next = ev[k + 1][0] if k + 1 < len(ev) else ob[-1][0]
            m = step_metrics(ob, t_w, t_next, v)
            if not m or abs(m["step"]) < 100:
                continue
            pts = [(t - t_w, (val - m["from"]) / m["step"]) for t, val in ob if t_w - 0.5 <= t < t_next]
            ax.step([p[0] for p in pts], [p[1] for p in pts], where="post", lw=0.8, alpha=0.7)
    ax.axhline(0.63, color="grey", ls=":", lw=0.8)
    ax.axhline(1.0, color="grey", ls="--", lw=0.8)
    ax.set_xlim(-0.5, 6)
    ax.set_xlabel("time since Modbus write [s]")
    ax.set_ylabel("normalised response (0 = old, 1 = new level)")
    ax.set_title("All steps overlaid" + (f" (register updates every ~{raster:.2f} s)" if raster else ""))
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_step_normalized.png"), dpi=200)
    print(f"  figures and tables: {out}")


if __name__ == "__main__":
    sys.exit(main())
