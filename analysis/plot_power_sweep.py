#!/usr/bin/env python3
"""
plot_power_sweep.py -- T16 evaluation: commanded vs delivered battery power.

Input: run folder(s) of T16_power_sweep/t16_power_sweep.py.
For every command written to 46003 it takes the median of bat1_power over the last half of
the dwell, and the headroom registers 46018/46020 and battery voltage read in that window.
Output (in <first run>/analysis_envelope/): envelope.csv, fig_envelope.png
RUN
    python3 plot_power_sweep.py ../T16_power_sweep/logs/<run>
"""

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


def in_window(ser, a, b):
    return [v for t, v in ser if a <= t < b]


def main():
    runs = sys.argv[1:]
    if not runs:
        sys.exit(__doc__)
    out = os.path.join(runs[0], "analysis_envelope")
    os.makedirs(out, exist_ok=True)
    pts = []
    for run in runs:
        rows, meta = rawlog.load(run)
        obs = rawlog.series(rows, "bat1_power")
        hd = rawlog.series(rows, "bat_max_discharge_w")
        hc = rawlog.series(rows, "bat_max_charge_w")
        vb = rawlog.series(rows, "bat1_voltage")
        soc = rawlog.series(rows, "bms1_soc")
        cmds = rawlog.writes(rows, "remote_power_cmd")
        if len(obs) < 5 or not cmds:
            print(f"  skipped {run}: no usable data (aborted run?)")
            continue
        t_end = obs[-1][0] if obs else 0
        for k, (t, v) in enumerate(cmds):
            t_next = cmds[k + 1][0] if k + 1 < len(cmds) else t_end
            if v == 0 and (k == 0 or k == len(cmds) - 1):
                continue
            mid = t + (t_next - t) / 2
            got = in_window(obs, mid, t_next)
            if len(got) < 2:
                continue
            g = statistics.median(got)
            h = in_window(hd, t, t_next) if v > 0 else in_window(hc, t, t_next)
            pts.append({"run": os.path.basename(run.rstrip("/\\")), "cmd_W": v, "delivered_W": round(g),
                        "error_pct": round(100 * (g - v) / v, 1) if v else None,
                        "headroom_W": round(statistics.median(h)) if h else None,
                        "v_bat": statistics.median(in_window(vb, t, t_next)) if in_window(vb, t, t_next) else None,
                        "soc": statistics.median(in_window(soc, t, t_next)) if in_window(soc, t, t_next) else None})
    with open(os.path.join(out, "envelope.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(pts[0].keys()) if pts else ["cmd_W"])
        w.writeheader()
        w.writerows(pts)
    print(f"  {'cmd W':>8}{'delivered W':>13}{'error %':>9}{'headroom W':>12}{'V_bat':>8}{'SoC':>6}")
    for p in pts:
        err = p["error_pct"] if p["error_pct"] is not None else "--"
        hdr = p["headroom_W"] if p["headroom_W"] is not None else "--"
        vb_s = "%.1f" % p["v_bat"] if p["v_bat"] else "--"
        soc_s = "%.0f" % p["soc"] if p["soc"] else "--"
        print(f"  {p['cmd_W']:>+8.0f}{p['delivered_W']:>+13.0f}{err:>9}{hdr:>12}{vb_s:>8}{soc_s:>6}")
    lin = [abs(p["error_pct"]) for p in pts if p["error_pct"] is not None
           and (p["headroom_W"] is None or abs(p["cmd_W"]) < 0.95 * abs(p["headroom_W"]))]
    if lin:
        print(f"  inside the headroom: max |error| {max(lin):.1f} % over {len(lin)} points")
    if plt is None or not pts:
        return
    fig, ax = plt.subplots(figsize=(5.5, 5))
    c = [p["cmd_W"] for p in pts]
    ax.plot(c, [p["delivered_W"] for p in pts], "o", label="delivered (median, 2nd half of dwell)")
    lim = max(abs(x) for x in c) * 1.1
    ax.plot([-lim, lim], [-lim, lim], "--", color="grey", lw=0.8, label="ideal")
    hp = [(p["cmd_W"], p["headroom_W"] * (1 if p["cmd_W"] > 0 else -1)) for p in pts if p["headroom_W"]]
    if hp:
        ax.plot([h[0] for h in hp], [h[1] for h in hp], "x", color="red", label="headroom 46018/46020")
    ax.set_xlabel("command 46003 [W]  (+ = discharge)")
    ax.set_ylabel("battery power 39230 [W]")
    ax.set_title("Control envelope")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_envelope.png"), dpi=200)
    print(f"  figure and table: {out}")


if __name__ == "__main__":
    main()
