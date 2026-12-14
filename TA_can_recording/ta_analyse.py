#!/usr/bin/env python3
"""
ta_analyse.py -- turn one T-adapter capture (ta_capture.py) into tables, a figure and a summary.
Read-only: it only reads the run folder and writes into <run>/analysis/.

RUN (Pi or laptop, python3 + matplotlib for the figure)
    python3 ta_analyse.py logs/TA1_normal/20261113_101500_ta_capture
    python3 ta_analyse.py logs/TA3_can_failure/<run> --modbus <other run folder with modbus_wide.csv>

OUTPUT  <run>/analysis/
    summary.txt          the answers, in plain text (also printed)
    catalogue.csv        one row per CAN ID: who sends it, how often, period, payloads, decoded example
    poll_reply.csv       for every poll type of the inverter: which BMS IDs answer, how often, how fast
    poll_cycles.txt      the usual order of polls within one cycle
    voltage_compare.csv  CAN 0x1873 voltage/current/SoC next to Modbus 37609/39227/37610/37612
    events.csv           your marks + all detected events, in time order
    reactions.csv        for every mark (o/i/f/n/x/c): what happened next and after how many seconds
    ta_timeline.png      frames per second, voltages, BMS online / BMS Lost / contactor, with marks

DEFINITIONS (written into summary.txt as well)
    poll       = frame with 29-bit ID 0x1871 (only the inverter sends it)
    poll type  = byte 0 (and byte 4 when byte 0 = 0x01), e.g. 01/b4=00 = bms-info
    answer     = any non-0x1871 frame at most --window s after the latest poll; a frame that continues
                 a burst (<= 15 ms after the previous answer) stays with the poll that started it
    stopped    = no frame of that side for more than --gap s (default 3 s)
"""

import argparse
import collections
import csv
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "common"))
import foxess_protocol as fp    # noqa: E402

BMS_IDS = set(range(0x1872, 0x187A)) | {0x1881, 0x1882, 0x1883} | set(fp.PACK_IDS) \
    | set(range(0x0C1D, 0x0CAA)) | set(range(0x0D21, 0x0D5A))
MARK_KEYS = {"o": "BMS cable OUT", "i": "BMS cable IN", "f": "battery OFF", "n": "battery ON",
             "x": "DC DISCONNECTED", "c": "DC CONNECTED"}


def src_of(cid, ext):
    if ext and cid == fp.POLL_ID:
        return "INV"
    if ext and cid in BMS_IDS:
        return "BMS"
    return "?"


def sig_of(d):
    if not d:
        return "empty"
    if d[0] == 0x01 and len(d) > 4:
        return f"01/b4={d[4]:02X}"
    return f"{d[0]:02X}"


def sig_name(sig):
    names = {"01/b4=00": "bms-info", "01/b4=01": "pack-status", "01/b4=04": "cell-voltages",
             "02": "ack", "03": "timestamp", "05": "serials"}
    return names.get(sig, "UNKNOWN to Battery-Emulator")


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def median(xs):
    return statistics.median(xs) if xs else None


def pct(xs, q):
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def fmt(x, nd=3):
    return "" if x is None else f"{x:.{nd}f}"


# ------------------------------------------------------------------ loading
def load_run(run, modbus_dir=None):
    frames, evts = [], []
    with open(run / "frames.csv", newline="") as f:
        for r in csv.DictReader(f):
            t = float(r["t_unix"])
            if r["dir"] == "EVT":
                evts.append((t, "EVT", r["decoded"]))
                continue
            if r["dir"] not in ("RX", "TX"):
                continue
            cid = int(r["id_hex"], 16)
            ext = r.get("ext", "1") in ("1", "True", "true")
            data = [int(b, 16) for b in r["data_hex"].split()] if r["data_hex"] else []
            frames.append({"t": t, "id": cid, "ext": ext, "d": data, "src": src_of(cid, ext), "dir": r["dir"]})
    frames.sort(key=lambda x: x["t"])
    marks = []
    tl = run / "timeline.csv"
    if tl.exists():
        evts = []
        with open(tl, newline="") as f:
            for r in csv.DictReader(f):
                evts.append((float(r["t_unix"]), r["kind"], r["event"]))
    for t, kind, text in evts:
        if kind == "MARK":
            key = text.split(":")[0].strip() if ":" in text and len(text.split(":")[0].strip()) == 1 else ""
            marks.append((t, key, text))
    mbrows = []
    mbfile = (Path(modbus_dir) if modbus_dir else run) / "modbus_wide.csv"
    if mbfile.exists():
        with open(mbfile, newline="") as f:
            for r in csv.DictReader(f):
                row = {k: fnum(v) for k, v in r.items() if k not in ("time", "note")}
                row["t"] = float(r["t_unix"])
                row["note"] = r.get("note", "")
                mbrows.append(row)
    meta = {}
    if (run / "meta.json").exists():
        try:
            meta = json.loads((run / "meta.json").read_text())
        except Exception:
            pass
    return frames, evts, marks, mbrows, meta


# ------------------------------------------------------------------ analyses
def catalogue(frames):
    by = collections.defaultdict(list)
    for fr in frames:
        by[(fr["id"], fr["ext"])].append(fr)
    rows = []
    for (cid, ext), lst in sorted(by.items(), key=lambda kv: (kv[1][0]["src"] != "INV", kv[0][0])):
        ts = [x["t"] for x in lst]
        gaps = [b - a for a, b in zip(ts, ts[1:]) if b - a < 5.0]
        payloads = collections.Counter(tuple(x["d"]) for x in lst)
        common = list(payloads.most_common(1)[0][0])
        last = lst[-1]["d"]
        span = ts[-1] - ts[0]
        rows.append({
            "id_hex": f"{cid:X}", "ext": int(ext), "src": lst[0]["src"], "count": len(lst),
            "per_s": fmt(len(lst) / span if span > 0 else None, 2),
            "period_median_s": fmt(median(gaps)), "period_p95_s": fmt(pct(gaps, 0.95)),
            "first_rel_s": fmt(ts[0] - frames[0]["t"], 1), "last_rel_s": fmt(ts[-1] - frames[0]["t"], 1),
            "dlc": "/".join(sorted({str(len(x["d"])) for x in lst})), "distinct_payloads": len(payloads),
            "most_common_data": fp.fmt_data(common), "most_common_decoded": fp.decode(cid, common),
            "last_data": fp.fmt_data(last), "last_decoded": fp.decode(cid, last),
        })
    return rows


def attribute_answers(frames, window, burst):
    """Give every non-poll frame an owner poll (index) or None (= sent without being asked).
    Rule: the most recent poll owns it if it is at most `window` s old -- EXCEPT when the frame
    continues a burst (<= `burst` s after the previous BMS frame) that belonged to an earlier
    poll: replies go out in batches 10 ms apart and can run past the next poll (50 ms raster)."""
    owner = {}
    last_poll, last_ans = None, None
    for idx, fr in enumerate(frames):
        if fr["src"] == "INV":
            last_poll = idx
            continue
        own = None
        if last_ans is not None and owner.get(last_ans) is not None and owner[last_ans] != last_poll \
                and fr["t"] - frames[last_ans]["t"] <= burst:
            own = owner[last_ans]
        elif last_poll is not None and fr["t"] - frames[last_poll]["t"] <= window:
            own = last_poll
        owner[idx] = own
        last_ans = idx
    return owner


def poll_analysis(frames, window, burst=0.015):
    polls = [i for i, fr in enumerate(frames) if fr["src"] == "INV"]
    owner = attribute_answers(frames, window, burst)
    answers = collections.defaultdict(list)
    unsolicited = collections.Counter()
    for idx, own in owner.items():
        if own is None:
            unsolicited[frames[idx]["id"]] += 1
        else:
            answers[own].append(frames[idx])
    stats = collections.OrderedDict()
    examples = {}
    for k, i in enumerate(polls):
        p = frames[i]
        sig = sig_of(p["d"])
        t_next = frames[polls[k + 1]]["t"] if k + 1 < len(polls) else float("inf")
        ans = answers.get(i, [])
        st = stats.setdefault(sig, {"n": 0, "answered": 0, "lat": [], "ids": collections.Counter(),
                                    "sets": collections.Counter(), "payloads": collections.Counter(),
                                    "next_gap": []})
        st["n"] += 1
        st["payloads"][tuple(p["d"])] += 1
        if t_next != float("inf"):
            st["next_gap"].append(t_next - p["t"])
        if ans:
            st["answered"] += 1
            st["lat"].append(ans[0]["t"] - p["t"])
            ids = tuple(sorted({a["id"] for a in ans}))
            st["sets"][ids] += 1
            for x in ids:
                st["ids"][x] += 1
            examples[(sig, ids)] = [(round((a["t"] - p["t"]) * 1000, 1), a["id"], a["d"]) for a in ans]
    return stats, examples, unsolicited


def poll_cycles(frames, split=0.5):
    cycles, cur, last = [], [], None
    for fr in frames:
        if fr["src"] != "INV":
            continue
        if last is not None and fr["t"] - last > split and cur:
            cycles.append(tuple(s for _, s in cur))
            cur = []
        cur.append((fr["t"], sig_of(fr["d"])))
        last = fr["t"]
    if cur:
        cycles.append(tuple(s for _, s in cur))
    return collections.Counter(cycles)


def can_series(frames):
    s = {"V": [], "lim": [], "status": []}
    for fr in frames:
        d = fr["d"]
        if fr["src"] != "BMS" or len(d) < 8:
            continue
        if fr["id"] == 0x1873:
            s["V"].append((fr["t"], (d[0] | d[1] << 8) / 10, fp.s16(d[2] | d[3] << 8) / 10, d[4]))
        elif fr["id"] == 0x1872:
            s["lim"].append((fr["t"], (d[0] | d[1] << 8) / 10, (d[2] | d[3] << 8) / 10,
                             (d[4] | d[5] << 8) / 10, (d[6] | d[7] << 8) / 10))
        elif fr["id"] == 0x1875:
            s["status"].append((fr["t"], d[3], d[4]))
    return s


def asof(series, t, max_age=5.0):
    """last element of series (sorted by t) with time <= t and not older than max_age."""
    lo, hi = 0, len(series)
    while lo < hi:
        mid = (lo + hi) // 2
        if series[mid][0] <= t:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return None
    e = series[lo - 1]
    return e if t - e[0] <= max_age else None


def voltage_compare(cs, mbrows):
    rows = []
    for r in mbrows:
        if r.get("bms1_voltage") is None:
            continue
        v = asof(cs["V"], r["t"])
        rows.append({
            "t_unix": f"{r['t']:.3f}",
            "can_V": "" if v is None else v[1], "can_I": "" if v is None else v[2],
            "can_SoC": "" if v is None else v[3],
            "mb_37609_bms_V": r.get("bms1_voltage"), "mb_39227_terminal_V": r.get("bat1_voltage"),
            "mb_37610_bms_I": r.get("bms1_current"), "mb_37612_soc": r.get("bms1_soc"),
            "mb_bms_online": r.get("bms1_online"),
            "d_can_minus_37609": "" if v is None else round(v[1] - r["bms1_voltage"], 2),
            "d_can_minus_39227": "" if v is None or r.get("bat1_voltage") is None else round(v[1] - r["bat1_voltage"], 2),
            "d_37609_minus_39227": "" if r.get("bat1_voltage") is None else round(r["bms1_voltage"] - r["bat1_voltage"], 2),
        })
    return rows


def derived_events(frames, cs, mbrows, gap, t_end=None):
    ev = []
    for side, label in (("INV", "inverter polls"), ("BMS", "BMS frames")):
        ts = [fr["t"] for fr in frames if fr["src"] == side]
        if not ts:
            continue
        ev.append((ts[0], f"{side}_first", f"{label}: first frame"))
        for a, b in zip(ts, ts[1:]):
            if b - a > gap:
                ev.append((a, f"{side}_stop", f"{label} STOPPED (silent {b - a:.1f} s)"))
                ev.append((b, f"{side}_resume", f"{label} RESUMED after {b - a:.1f} s"))
        t_last = max([frames[-1]["t"]] + ([t_end] if t_end else []))
        if t_last - ts[-1] > gap:
            ev.append((ts[-1], f"{side}_stop", f"{label} STOPPED until end of capture"))
    prev = None
    for t, mods, cont in cs["status"]:
        if prev is None or cont != prev[1]:
            ev.append((t, "contactor_on" if cont else "contactor_off", f"0x1875 contactor byte = {cont}"))
        if prev is not None and mods != prev[0]:
            ev.append((t, "modules", f"0x1875 modules {prev[0]} -> {mods}"))
        prev = (mods, cont)
    last = None
    for r in mbrows:
        if r.get("bms1_online") is None:
            continue
        if last is not None:
            if r["bms1_online"] != last["bms1_online"]:
                ev.append((r["t"], "online_1" if r["bms1_online"] else "online_0",
                           f"Modbus BMS online {last['bms1_online']:.0f} -> {r['bms1_online']:.0f}"))
            a3o, a3n = int(last.get("alarm3") or 0), int(r.get("alarm3") or 0)
            if (a3n >> 10 & 1) != (a3o >> 10 & 1):
                ev.append((r["t"], "bmslost_set" if a3n >> 10 & 1 else "bmslost_clear",
                           f"alarm3 bit10 BMS Lost {'SET' if a3n >> 10 & 1 else 'cleared'} (0x{a3n:04X})"))
            for n in ("alarm1", "alarm2", "alarm3") + tuple(f"bms1_fault{i}" for i in range(1, 7)):
                if r.get(n) != last.get(n) and not (n == "alarm3" and ((int(r[n] or 0) ^ int(last[n] or 0)) == 0x0400)):
                    ev.append((r["t"], "fault_change", f"{n} 0x{int(last.get(n) or 0):04X} -> 0x{int(r.get(n) or 0):04X}"))
            vo, vn = last.get("bat1_voltage"), r.get("bat1_voltage")
            if vo is not None and vn is not None:
                if vo < 50 <= vn:
                    ev.append((r["t"], "terminal_up", f"39227 terminals rise above 50 V ({vo:.1f} -> {vn:.1f} V)"))
                if vo >= 20 > vn:
                    ev.append((r["t"], "terminal_down", f"39227 terminals fall below 20 V ({vo:.1f} -> {vn:.1f} V)"))
        last = r
    ev.sort()
    return ev


def reactions(marks, ev, horizon=600.0):
    rows = []
    timed = [m for m in marks if m[1] in MARK_KEYS]
    for k, (tm, key, text) in enumerate(timed):
        t_until = min(tm + horizon, timed[k + 1][0] if k + 1 < len(timed) else float("inf"))
        firsts = {}
        for t, kind, txt in ev:
            # a 'stopped' event is stamped with the time of the LAST frame -> may lie up to gap s before the mark
            lo = tm - 5.0 if kind.endswith("_stop") else tm
            if lo <= t < t_until and kind not in firsts:
                firsts[kind] = (t, txt)
        for kind, (t, txt) in sorted(firsts.items(), key=lambda kv: kv[1][0]):
            rows.append({"mark_time": f"{tm:.3f}", "mark": f"{key} ({MARK_KEYS[key]})", "event": txt,
                         "kind": kind, "delay_s": round(t - tm, 2)})
    return rows


def plot(run, frames, cs, mbrows, marks, out):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return "matplotlib not installed -> no figure (sudo apt install python3-matplotlib)"
    if not frames:
        return "no frames -> no figure"
    t0 = min([frames[0]["t"]] + [r["t"] for r in mbrows[:1]])
    fig, ax = plt.subplots(3, 1, figsize=(10, 8), sharex=True, constrained_layout=True)
    for side, col in (("INV", "#1f77b4"), ("BMS", "#ff7f0e")):
        sec = collections.Counter(int(fr["t"] - t0) for fr in frames if fr["src"] == side)
        if sec:
            xs = list(range(0, max(sec) + 1))
            ax[0].step(xs, [sec.get(x, 0) for x in xs], where="post", color=col,
                       label="inverter (0x1871)" if side == "INV" else "BMS")
    ax[0].set_ylabel("frames / s")
    ax[0].legend(loc="upper right", fontsize=8)
    if cs["V"]:
        ax[1].plot([v[0] - t0 for v in cs["V"]], [v[1] for v in cs["V"]], ".", ms=3, label="CAN 0x1873 (BMS)")
    if mbrows:
        xs = [r["t"] - t0 for r in mbrows if r.get("bms1_voltage") is not None]
        ax[1].plot(xs, [r["bms1_voltage"] for r in mbrows if r.get("bms1_voltage") is not None], "-",
                   lw=1, label="Modbus 37609 (BMS view)")
        ax[1].plot(xs, [r["bat1_voltage"] for r in mbrows if r.get("bms1_voltage") is not None], "-",
                   lw=1, label="Modbus 39227 (terminals)")
    ax[1].set_ylabel("V")
    if ax[1].get_legend_handles_labels()[0]:
        ax[1].legend(loc="lower right", fontsize=8)
    if mbrows:
        rr = [r for r in mbrows if r.get("bms1_online") is not None]
        ax[2].step([r["t"] - t0 for r in rr], [r["bms1_online"] for r in rr], where="post", label="BMS online (37002)")
        ax[2].step([r["t"] - t0 for r in rr], [(int(r.get("alarm3") or 0) >> 10 & 1) * 0.9 for r in rr],
                   where="post", label="BMS Lost (alarm3 bit10) x0.9")
    if cs["status"]:
        ax[2].step([s[0] - t0 for s in cs["status"]], [0.8 if s[2] else 0 for s in cs["status"]], where="post",
                   label="0x1875 contactor x0.8")
    ax[2].set_ylim(-0.1, 1.2)
    ax[2].set_ylabel("flag")
    if ax[2].get_legend_handles_labels()[0]:
        ax[2].legend(loc="center right", fontsize=8)
    ax[2].set_xlabel("time since start of capture / s")
    for t, key, text in marks:
        for a in ax:
            a.axvline(t - t0, color="grey", ls="--", lw=0.8)
        ax[0].text(t - t0, ax[0].get_ylim()[1], f" {key or text[:10]}", fontsize=8, va="top")
    fig.suptitle(f"T-adapter capture {run.parent.name}/{run.name}", fontsize=10)
    fig.savefig(out, dpi=130)
    return f"figure: {out}"


# ------------------------------------------------------------------ main
def analyse(run, a):
    frames, evts, marks, mbrows, meta = load_run(run, a.modbus)
    outd = run / "analysis"
    outd.mkdir(exist_ok=True)
    S = []
    say = S.append
    say(f"T-ADAPTER CAPTURE ANALYSIS  {run}")
    say(f"label {meta.get('label', '?')}, script {Path(meta.get('script', '?')).name}, start {meta.get('start_local', '?')}, "
        f"duration {meta.get('duration_s', '?')} s")
    say(f"definitions: poll = 0x1871 (inverter); answer = non-0x1871 frame <= {a.window} s after a poll (bursts 10 ms apart stay with their poll); "
        f"'stopped' = silent > {a.gap} s")
    say("")
    if not frames:
        say("NO CAN FRAMES in this capture.")
    n_inv = sum(fr["src"] == "INV" for fr in frames)
    n_bms = sum(fr["src"] == "BMS" for fr in frames)
    n_unk = sum(fr["src"] == "?" for fr in frames)
    span = frames[-1]["t"] - frames[0]["t"] if frames else 0
    say(f"1  FRAMES   inverter {n_inv}, BMS {n_bms}, unknown IDs {n_unk}, over {span:.1f} s")
    ext = {fr["ext"] for fr in frames}
    say(f"   ID format: {'29-bit only' if ext == {True} else '11-bit present!' if False in ext else '-'}")

    cat = catalogue(frames)
    with open(outd / "catalogue.csv", "w", newline="") as f:
        if cat:
            w = csv.DictWriter(f, fieldnames=list(cat[0].keys()))
            w.writeheader()
            w.writerows(cat)
    say(f"   distinct IDs: {len(cat)}  (catalogue.csv)")
    for r in cat:
        if r["src"] != "BMS" or not (0x0C1D <= int(r["id_hex"], 16) <= 0x0D59):
            say(f"     {r['id_hex']:>5} {r['src']:<3} n={r['count']:<5} period {r['period_median_s'] or '-':>6} s  "
                f"{r['most_common_data']}  {r['most_common_decoded']}")
    cells = [r for r in cat if r["src"] == "BMS" and 0x0C1D <= int(r["id_hex"], 16) <= 0x0D59]
    if cells:
        say(f"     + {len(cells)} cell-voltage/temperature IDs 0x0C1D..0x0D59 (see catalogue.csv)")
    say("")

    stats, examples, unsolicited = poll_analysis(frames, a.window)
    with open(outd / "poll_reply.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["poll_type", "name", "polls", "answered", "answered_pct", "first_answer_ms_median",
                    "first_answer_ms_p95", "gap_to_next_poll_ms_median", "answer_id", "id_seen_pct"])
        for sig, st in stats.items():
            base = [sig, sig_name(sig), st["n"], st["answered"], round(100 * st["answered"] / st["n"], 1),
                    fmt(median([x * 1000 for x in st["lat"]]), 1), fmt(pct([x * 1000 for x in st["lat"]], 0.95), 1),
                    fmt(median([x * 1000 for x in st["next_gap"]]), 1)]
            if not st["ids"]:
                w.writerow(base + ["", ""])
            for cid, n in sorted(st["ids"].items()):
                w.writerow(base + [f"{cid:X}", round(100 * n / st["n"], 1)])
    say("2  POLLS AND ANSWERS  (poll_reply.csv)")
    for sig, st in stats.items():
        ids = st["sets"].most_common(1)[0][0] if st["sets"] else ()
        lat = median([x * 1000 for x in st["lat"]])
        say(f"   {sig:<9} {sig_name(sig):<28} {st['n']:>5}x  answered {100 * st['answered'] / st['n']:5.1f} %"
            + (f", first answer {lat:.1f} ms" if lat is not None else "")
            + (f"\n             usual answer: {' '.join(f'{i:X}' for i in ids)}" if ids else "  -> NO answer seen"))
    if unsolicited:
        say(f"   BMS frames NOT preceded by a poll (> {a.window} s after it): "
            + ", ".join(f"{i:X} x{n}" for i, n in unsolicited.most_common(10)))
    elif n_bms:
        say("   every BMS frame followed a poll (BMS only talks when asked)")
    else:
        say("   no BMS frames at all in this capture")
    cyc = poll_cycles(frames)
    with open(outd / "poll_cycles.txt", "w") as f:
        for seq, n in cyc.most_common(15):
            f.write(f"{n:5d}x  {'  '.join(seq)}\n")
    if cyc:
        seq, n = cyc.most_common(1)[0]
        say(f"   most common poll cycle ({n}x): {'  '.join(seq)}   (poll_cycles.txt)")
    say("")

    cs = can_series(frames)
    vc = voltage_compare(cs, mbrows)
    with open(outd / "voltage_compare.csv", "w", newline="") as f:
        if vc:
            w = csv.DictWriter(f, fieldnames=list(vc[0].keys()))
            w.writeheader()
            w.writerows(vc)
    say("3  VOLTAGE: CAN (what the BMS tells) vs Modbus (what the inverter shows)  (voltage_compare.csv)")
    if not mbrows:
        say("   no modbus_wide.csv -> only CAN values")
    if cs["V"]:
        vs = [v[1] for v in cs["V"]]
        say(f"   CAN 0x1873: {min(vs):.1f} .. {max(vs):.1f} V, current {min(v[2] for v in cs['V']):+.1f} .. "
            f"{max(v[2] for v in cs['V']):+.1f} A, SoC {min(v[3] for v in cs['V'])} .. {max(v[3] for v in cs['V'])} %")
    if cs["lim"]:
        l0 = cs["lim"][-1]
        say(f"   CAN 0x1872 (last): Vmax {l0[1]:.1f} V, Vmin {l0[2]:.1f} V, Ichg {l0[3]:.1f} A, Idis {l0[4]:.1f} A")
    if cs["status"]:
        say(f"   CAN 0x1875: modules {sorted({s[1] for s in cs['status']})}, contactor byte values "
            f"{sorted({s[2] for s in cs['status']})}")
    both = [r for r in vc if r["can_V"] != "" and (r["mb_bms_online"] or 0) >= 1]
    if both:
        d1 = [abs(r["d_can_minus_37609"]) for r in both]
        d2 = [abs(r["d_can_minus_39227"]) for r in both if r["d_can_minus_39227"] != ""]
        ds = [abs((r["can_SoC"] or 0) - (r["mb_37612_soc"] or 0)) for r in both]
        say(f"   |CAN V - 37609| mean {statistics.mean(d1):.2f} V, max {max(d1):.2f} V   (n={len(d1)})"
            + ("  -> 0x1873 voltage decode CONFIRMED (0.1 V/bit, low byte first)" if statistics.mean(d1) < 1.0
               else "  -> decode does NOT match 37609: check scale/byte order"))
        if d2:
            say(f"   |CAN V - 39227| mean {statistics.mean(d2):.2f} V, max {max(d2):.2f} V   "
                f"(BMS value vs inverter's own terminal measurement)")
        say(f"   |CAN SoC - 37612| mean {statistics.mean(ds):.2f} %")
    say("")

    t_end = max([t for t, _, _ in evts] + [r["t"] for r in mbrows[-1:]], default=None)
    ev = derived_events(frames, cs, mbrows, a.gap, t_end)
    allev = [(t, kind, text) for t, kind, text in evts if kind in ("MARK", "NOTE")] + [(t, k, x) for t, k, x in ev]
    allev.sort()
    t0 = frames[0]["t"] if frames else (mbrows[0]["t"] if mbrows else 0)
    with open(outd / "events.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t_unix", "t_rel_s", "kind", "event"])
        for t, k, x in allev:
            w.writerow([f"{t:.3f}", f"{t - t0:.2f}", k, x])
    say("4  EVENTS IN ORDER  (events.csv; t = s since first frame)")
    for t, k, x in allev:
        say(f"   {t - t0:8.2f}  {k:<14} {x}")
    say("")

    rx = reactions(marks, ev)
    with open(outd / "reactions.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["mark_time", "mark", "event", "kind", "delay_s"])
        w.writeheader()
        w.writerows(rx)
    say("5  REACTIONS TO YOUR MARKS  (reactions.csv; delay = s after you pressed the key)")
    if not rx:
        say("   no o/i/f/n/x/c marks in this run")
    for r in rx:
        say(f"   {r['mark']:<26} {r['delay_s']:+8.2f} s  {r['event']}")
    say("   note: 'STOPPED' is stamped at the last frame, so it can be slightly before the key press.")
    say("")

    say("6  " + plot(run, frames, cs, mbrows, marks, outd / "ta_timeline.png"))
    text = "\n".join(S) + "\n"
    (outd / "summary.txt").write_text(text)
    print(text)
    print(f"  all outputs in {outd}")


def main():
    ap = argparse.ArgumentParser(description="analyse a ta_capture.py run folder")
    ap.add_argument("runs", nargs="+", help="run folder(s) containing frames.csv")
    ap.add_argument("--modbus", default=None, help="folder with modbus_wide.csv if not in the run folder")
    ap.add_argument("--window", type=float, default=0.25, help="max s from poll to answer (default 0.25)")
    ap.add_argument("--gap", type=float, default=3.0, help="s of silence counted as 'stopped' (default 3)")
    a = ap.parse_args()
    for r in a.runs:
        run = Path(r).resolve()
        if not (run / "frames.csv").exists():
            print(f"  {run}: no frames.csv -- skipped")
            continue
        analyse(run, a)


if __name__ == "__main__":
    main()
