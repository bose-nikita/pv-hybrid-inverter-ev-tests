#!/usr/bin/env python3
"""
ta_capture.py -- T-ADAPTER CAPTURE: record the CAN traffic between the inverter and the REAL
battery BMS, and at the same time the inverter's Modbus view. The Pi NEVER SENDS on CAN.

WHY
    Thesis, Chapter 3, Table 3.1, tests TA1 (normal operation), TA2 (battery start-up) and
    TA3 (CAN failure). With the T-adapter the Pi sits passively on the real link and records
      - every frame of both sides (inverter polls 0x1871, BMS answers 0x1872.. etc.),
      - what the inverter does when the BMS disappears / comes back / the DC is disconnected,
      - the inverter's own registers (BMS online, BMS voltage 37609, terminal voltage 39227,
        faults, alarms) on the same clock.

HOW (on the Pi, in TA_can_recording/, adapter brought up with
     sudo ../common/can_up.sh listen       <- listen-only is CHECKED, the script refuses otherwise)
    python3 ta_capture.py <INVERTER_IP> --label TA1_normal
    python3 ta_capture.py <INVERTER_IP> --label TA3_can_failure
    (TA2 and TA3 with fixed timing: run_ta2_battery_startup.sh, run_ta3_can_failure.sh)

KEYS while running (letter + Enter). Every key is stored with its time in timeline.csv:
    o  BMS cable OUT of the T-adapter        i  BMS cable back IN
    f  battery switched OFF                  n  battery switched ON
    x  battery DC cable DISCONNECTED         c  battery DC cable CONNECTED again
    p  photo of the display taken            d <text>  display shows <text>, e.g. "d BMS Lost"
    m <volts>  meter reading on the DC port, e.g. "m 0.3"
    s  show status now                       q  stop
    anything else = free note

OUTPUT  logs/<label>/<YYYYmmdd_HHMMSS>_ta_capture/
    frames.csv      every CAN frame: time, src (INV/BMS/?), id, data, decoded text  (+ EVT rows)
    candump.log     same frames in can-utils format (canplayer / candump -r compatible)
    modbus_wide.csv Modbus values every --interval s, one row per cycle
    timeline.csv    your marks + automatic events (polls stopped, BMS Lost set, ...)
    modbus_raw.csv, console.txt, meta.json   (from common/mb.py)
  Analyse afterwards:  python3 ta_analyse.py logs/<label>/<run>
"""

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# ------------------------------------------------------------------ arguments first:
# the log folder of common/mb.py is chosen when mb is imported, so set it before.
ap = argparse.ArgumentParser(description="passive T-adapter capture (CAN listen-only + Modbus read-only)")
ap.add_argument("ip", nargs="?", default="INVERTER_IP", help="inverter IP address (Modbus TCP); replace the placeholder")
ap.add_argument("--label", default="capture", help="test name, e.g. TA1_normal; becomes the log folder")
ap.add_argument("--interface", default="socketcan", help="python-can interface: socketcan | virtual")
ap.add_argument("--channel", default="can0", help="CAN interface (default can0)")
ap.add_argument("--interval", type=float, default=1.0, help="Modbus period in s (default 1.0)")
ap.add_argument("--port", type=int, default=502, help="Modbus TCP port")
ap.add_argument("--unit", type=int, default=247)
ap.add_argument("--no-modbus", action="store_true", help="CAN only (when another script uses Modbus)")
ap.add_argument("--minutes", type=float, default=None, help="stop automatically after N minutes")
ap.add_argument("--gap", type=float, default=3.0, help="s without frames before 'stopped' is logged")
ap.add_argument("--status-every", type=float, default=10.0, help="s between status lines")
A = ap.parse_args()

safe_label = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in A.label)
os.environ["MBLOG"] = "1"
os.environ["MBLOG_DIR"] = str(HERE / "logs" / safe_label)

for sub in ("common",):
    p = ROOT / sub
    if not p.is_dir():
        sys.exit(f"  {p} not found. Keep TA_can_recording next to common/.")
    sys.path.insert(0, str(p))

try:
    import can
except ImportError:
    sys.exit("  python-can missing:  sudo apt install python3-can   (or pip install python-can)")

import mb                      # noqa: E402  (creates the run folder + console.txt)
import foxess_protocol as fp   # noqa: E402

RUN = Path(mb.LOG.dir)
T0 = mb.LOG.t0

# ------------------------------------------------------------------ what we log from Modbus (read-only)
FIELDS = [
    "bms1_online", "bms1_voltage", "bms1_current", "bms1_soc", "bms1_max_cell_mv", "bms1_min_cell_mv",
    "bat1_voltage", "bat1_current", "bat1_power", "bat_max_charge_w", "bat_max_discharge_w",
    "sys_power_state", "work_mode", "remote_control", "inv_active_power", "pv1_power",
    "bms1_fault1", "bms1_fault2", "bms1_fault3", "bms1_fault4", "bms1_fault5", "bms1_fault6",
    "alarm1", "alarm2", "alarm3", "bms1_slave_number",
]
# alarm3 bits from FoxESS Modbus V1.05.04.00, alarm table (printed p. 40): No. 42/43
ALARM3_BITS = {9: "Meter Lost", 10: "BMS Lost", 3: "External fan abnormality", 4: "Energy storage reverse connection"}

KEYS = {
    "o": "BMS cable OUT of T-adapter", "i": "BMS cable back IN",
    "f": "battery switched OFF", "n": "battery switched ON",
    "x": "battery DC cable DISCONNECTED", "c": "battery DC cable CONNECTED again",
    "p": "photo of display taken",
}

BMS_IDS = set(range(0x1872, 0x187A)) | {0x1881, 0x1882, 0x1883} | set(fp.PACK_IDS) \
    | set(range(0x0C1D, 0x0CAA)) | set(range(0x0D21, 0x0D5A))


def src_of(can_id, ext):
    if ext and can_id == fp.POLL_ID:
        return "INV"
    if ext and can_id in BMS_IDS:
        return "BMS"
    return "?"


def hhmmss(t=None):
    t = time.time() if t is None else t
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


def alarm_text(name, val):
    try:
        v = int(float(val))
    except (TypeError, ValueError):
        return ""
    if name == "alarm3":
        names = [ALARM3_BITS.get(b, f"bit{b}") for b in range(16) if v >> b & 1]
    else:
        names = [f"bit{b}" for b in range(16) if v >> b & 1]
    return f"0x{v:04X}" + (f" ({', '.join(names)})" if names else "")


def link_info(channel):
    """`ip -details -statistics -json link show <ch>` -> small dict, or None."""
    if not shutil.which("ip"):
        return None
    try:
        out = subprocess.run(["ip", "-details", "-statistics", "-json", "link", "show", channel],
                             capture_output=True, text=True, timeout=3)
        info = json.loads(out.stdout)[0]
    except Exception:
        return None
    li = info.get("linkinfo", {}) or {}
    data = li.get("info_data", {}) or {}
    xst = li.get("info_xstats", {}) or {}
    st = (info.get("stats64") or info.get("stats") or {}).get("rx", {}) or {}
    berr = data.get("berr_counter", {}) or {}
    return {
        "kind": li.get("info_kind"), "up": "UP" in info.get("flags", []),
        "state": data.get("state"), "bitrate": (data.get("bittiming") or {}).get("bitrate"),
        "ctrlmode": data.get("ctrlmode", []), "rx_packets": st.get("packets"), "rx_errors": st.get("errors"),
        "rx_dropped": st.get("dropped"), "berr_tx": berr.get("tx"), "berr_rx": berr.get("rx"),
        "bus_error": xst.get("bus_error"), "error_passive": xst.get("error_passive"),
        "bus_off": xst.get("bus_off"),
    }


# ------------------------------------------------------------------ logging
class Logs:
    def __init__(self):
        self.lock = threading.Lock()
        self.ff = open(RUN / "frames.csv", "w", newline="")
        self.fw = csv.writer(self.ff)
        self.fw.writerow(["t_unix", "t_rel_s", "dir", "id_hex", "ext", "dlc", "data_hex", "decoded", "src"])
        self.dump = open(RUN / "candump.log", "w")
        self.tf = open(RUN / "timeline.csv", "w", newline="")
        self.tw = csv.writer(self.tf)
        self.tw.writerow(["t_unix", "time", "kind", "event"])
        self.n_since_flush = 0

    def frame(self, ts, can_id, ext, data, err=False):
        src = "ERR" if err else src_of(can_id, ext)
        with self.lock:
            self.fw.writerow([f"{ts:.6f}", f"{ts - T0:.3f}", "RX-ERR" if err else "RX", f"{can_id:X}",
                              int(ext), len(data), fp.fmt_data(data),
                              "error frame" if err else fp.decode(can_id, data), src])
            cid = (can_id | 0x20000000) if err else can_id
            idtxt = f"{cid:08X}" if (ext or err) else f"{cid:03X}"
            self.dump.write(f"({ts:.6f}) {A.channel} {idtxt}#{''.join(f'{b:02X}' for b in data)}\n")
            self.n_since_flush += 1
            if self.n_since_flush >= 200:
                self.ff.flush()
                self.dump.flush()
                self.n_since_flush = 0
        return src

    def event(self, kind, text, ts=None, echo=True):
        ts = time.time() if ts is None else ts
        with self.lock:
            self.tw.writerow([f"{ts:.3f}", hhmmss(ts), kind, text])
            self.tf.flush()
            self.fw.writerow([f"{ts:.6f}", f"{ts - T0:.3f}", "EVT", "", "", "", "", f"{kind}: {text}", ""])
            self.ff.flush()
            self.dump.flush()
        if kind == "MODBUS":
            mb.LOG.note(text)
        if echo:
            print(f"  [{hhmmss(ts)}] {kind:<6} {text}", flush=True)

    def close(self):
        with self.lock:
            for f in (self.ff, self.dump, self.tf):
                try:
                    f.close()
                except Exception:
                    pass


# ------------------------------------------------------------------ CAN side (receive only)
class CanWatch:
    def __init__(self, bus, logs):
        self.bus, self.logs = bus, logs
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.count = {"INV": 0, "BMS": 0, "?": 0, "ERR": 0}
        self.polls = {}
        self.ids_seen = set()
        self.last = {"INV": None, "BMS": None}
        self.stopped = {"INV": False, "BMS": False}
        self.first_frame = None
        self.last_vals = {}       # decoded snapshot for the status line
        self.contactor = None
        self.modules = None
        self.err1877 = None
        self.flag1876 = None

    def rx_loop(self):
        while not self.stop.is_set():
            try:
                msg = self.bus.recv(timeout=0.2)
            except can.CanError as exc:
                self.logs.event("CAN", f"receive error: {exc}")
                time.sleep(0.2)
                continue
            if msg is None:
                continue
            ts = msg.timestamp or time.time()
            data = list(msg.data)
            if msg.is_error_frame:
                with self.lock:
                    self.count["ERR"] += 1
                    n = self.count["ERR"]
                self.logs.frame(ts, msg.arbitration_id, True, data, err=True)
                if n in (1, 10, 100, 1000):
                    self.logs.event("CAN", f"error frame #{n} (id flags 0x{msg.arbitration_id:X})", ts)
                continue
            cid, ext = msg.arbitration_id, msg.is_extended_id
            src = self.logs.frame(ts, cid, ext, data)
            with self.lock:
                self.count[src] = self.count.get(src, 0) + 1
                new_id = (cid, ext) not in self.ids_seen
                self.ids_seen.add((cid, ext))
                first = self.first_frame is None
                if first:
                    self.first_frame = ts
                resumed = None
                if src in self.last:
                    if self.stopped[src]:
                        resumed = ts - (self.last[src] or ts)
                        self.stopped[src] = False
                    self.last[src] = ts
                if src == "INV":
                    k = fp.poll_kind(data)
                    if k.startswith("unknown") and len(data) > 0:
                        k = f"0x{data[0]:02X}"
                    self.polls[k] = self.polls.get(k, 0) + 1
            if first:
                self.logs.event("CAN", f"first frame: {src} 0x{cid:X} {fp.fmt_data(data)}", ts)
            if new_id:
                self.logs.event("CAN", f"new ID 0x{cid:X} ({src}{'' if ext else ', 11-bit'}) "
                                f"{fp.fmt_data(data)}  {fp.decode(cid, data)}", ts,
                                echo=not (src == "BMS" and 0x0C1D <= cid <= 0x0D59 and cid not in fp.PACK_IDS))
            if resumed is not None:
                who = "inverter polls" if src == "INV" else "BMS frames"
                self.logs.event("CAN", f"{who} RESUMED after {resumed:.1f} s silence", ts)
            if src == "BMS":
                self._bms_state(cid, data, ts)

    def _bms_state(self, cid, d, ts):
        if len(d) < 8:
            return
        if cid == 0x1873:
            self.last_vals["V"] = (d[0] | d[1] << 8) / 10
            self.last_vals["I"] = fp.s16(d[2] | d[3] << 8) / 10
            self.last_vals["SoC"] = d[4]
        elif cid == 0x1872:
            self.last_vals["Vmax"] = (d[0] | d[1] << 8) / 10
            self.last_vals["Vmin"] = (d[2] | d[3] << 8) / 10
            self.last_vals["Ichg"] = (d[4] | d[5] << 8) / 10
            self.last_vals["Idis"] = (d[6] | d[7] << 8) / 10
        elif cid == 0x1875:
            if d[4] != self.contactor:
                if self.contactor is not None:
                    self.logs.event("CAN", f"0x1875 byte4 (contactor) {self.contactor} -> {d[4]}", ts)
                else:
                    self.logs.event("CAN", f"0x1875 byte4 (contactor) = {d[4]}, modules byte3 = {d[3]}", ts)
                self.contactor = d[4]
            if d[3] != self.modules:
                if self.modules is not None:
                    self.logs.event("CAN", f"0x1875 byte3 (modules) {self.modules} -> {d[3]}", ts)
                self.modules = d[3]
        elif cid == 0x1877:
            if d[0] != self.err1877:
                if self.err1877 is not None or d[0] != 0:
                    self.logs.event("CAN", f"0x1877 byte0 (error) -> 0x{d[0]:02X}", ts)
                self.err1877 = d[0]
        elif cid == 0x1876:
            if d[0] != self.flag1876:
                if self.flag1876 is not None:
                    self.logs.event("CAN", f"0x1876 byte0 (charge-not-allowed flag) {self.flag1876} -> {d[0]}", ts)
                self.flag1876 = d[0]

    def gap_check(self):
        now = time.time()
        with self.lock:
            out = []
            for src in ("INV", "BMS"):
                t = self.last[src]
                if t is not None and not self.stopped[src] and now - t > A.gap:
                    self.stopped[src] = True
                    out.append((src, t))
        for src, t in out:
            who = "inverter polls" if src == "INV" else "BMS frames"
            self.logs.event("CAN", f"{who} STOPPED (last one at {hhmmss(t)}, no frame for > {A.gap:.0f} s)", t)

    def status(self):
        with self.lock:
            c = dict(self.count)
            p = dict(self.polls)
            lv = dict(self.last_vals)
            ages = {s: (time.time() - t if t else None) for s, t in self.last.items()}
        age = lambda s: "never" if ages[s] is None else f"{ages[s]:.1f} s ago"
        txt = (f"INV {c['INV']} (last {age('INV')}), BMS {c['BMS']} (last {age('BMS')}), "
               f"other {c.get('?', 0)}, err {c['ERR']}")
        if lv.get("V") is not None:
            txt += f" | CAN: {lv['V']:.1f} V {lv['I']:+.1f} A SoC {lv['SoC']} %, contactor {self.contactor}"
        if p:
            txt += "\n           polls " + ", ".join(f"{k} {v}" for k, v in sorted(p.items()))
        return txt


# ------------------------------------------------------------------ Modbus side (read only)
class ModbusWatch:
    def __init__(self, logs):
        self.logs = logs
        self.client = mb.Client(A.ip, A.unit, port=A.port, timeout=2)
        self.stop = threading.Event()
        self.row = {}
        self.ok = None
        self.notes = []
        self.lock = threading.Lock()
        self.f = open(RUN / "modbus_wide.csv", "w", newline="")
        self.w = csv.writer(self.f)
        self.w.writerow(["t_unix", "time"] + FIELDS + ["note"])

    def add_note(self, text):
        with self.lock:
            self.notes.append(text)

    def loop(self):
        while not self.stop.is_set():
            t = time.time()
            row, failed = {}, None
            for name in FIELDS:
                try:
                    row[name] = self.client.read(name)
                except Exception as exc:            # one failure -> skip rest of this cycle
                    failed = f"{name}: {type(exc).__name__} {exc}"
                    break
            with self.lock:
                note = "; ".join(self.notes)
                self.notes.clear()
            if failed:
                if self.ok is not False:
                    self.logs.event("MODBUS", f"read failed ({failed}) -- retrying")
                self.ok = False
                self.w.writerow([f"{t:.3f}", time.strftime("%H:%M:%S", time.localtime(t))]
                                + [""] * len(FIELDS) + [note])
                self.f.flush()
                self.stop.wait(2.0)
                continue
            if self.ok is False:
                self.logs.event("MODBUS", "reads OK again")
            self.ok = True
            self.w.writerow([f"{t:.3f}", time.strftime("%H:%M:%S", time.localtime(t))]
                            + [row[n] for n in FIELDS] + [note])
            self.f.flush()
            self._changes(self.row, row, t)
            self.row = row
            self.stop.wait(max(0.0, A.interval - (time.time() - t)))
        self.client.close()
        self.f.close()

    def _changes(self, old, new, t):
        if not old:
            self.logs.event("MODBUS", f"start: BMS online {new['bms1_online']:.0f}, 37609 BMS {new['bms1_voltage']:.1f} V, "
                            f"39227 terminals {new['bat1_voltage']:.1f} V, SoC {new['bms1_soc']:.0f} %, "
                            f"modules {new['bms1_slave_number']:.0f}, alarm3 {alarm_text('alarm3', new['alarm3'])}", t)
            return
        for n in ("bms1_online", "sys_power_state", "remote_control", "bms1_slave_number"):
            if old[n] != new[n]:
                self.logs.event("MODBUS", f"{n} {old[n]:.0f} -> {new[n]:.0f}", t)
        for n in ("alarm1", "alarm2", "alarm3") + tuple(f"bms1_fault{i}" for i in range(1, 7)):
            if old[n] != new[n]:
                self.logs.event("MODBUS", f"{n} {alarm_text(n, old[n])} -> {alarm_text(n, new[n])}", t)
        for n, tol in (("bat1_voltage", 5.0), ("bms1_voltage", 5.0)):
            if abs(new[n] - old[n]) >= tol:
                self.logs.event("MODBUS", f"{n} {old[n]:.1f} -> {new[n]:.1f} V", t)

    def status(self):
        r = self.row
        if not r:
            return "Modbus: no data yet" if self.ok is not False else "Modbus: NOT reachable"
        return (f"Modbus: online {r['bms1_online']:.0f}, 37609 {r['bms1_voltage']:.1f} V, "
                f"39227 {r['bat1_voltage']:.1f} V, {r['bat1_power']:+.0f} W, SoC {r['bms1_soc']:.0f} %, "
                f"alarm3 {alarm_text('alarm3', r['alarm3'])}"
                + ("" if self.ok else "  [last read FAILED]"))


# ------------------------------------------------------------------ keyboard / marks
def handle_line(line, logs, mbw, stop, canw):
    line = line.strip()
    if not line:
        return
    key, _, rest = line.partition(" ")
    k = key.lower()
    if k in ("q", "quit"):
        stop.set()
        return
    if k == "s":
        print("  " + canw.status())
        if mbw:
            print("  " + mbw.status())
        return
    if k in KEYS and not rest:
        text = f"{k}: {KEYS[k]}"
        logs.event("MARK", text)
    elif k == "m" and rest:
        text = f"meter {rest.strip()}"            # stored as 'meter <V>'
        logs.event("MARK", text)
    elif k == "d" and rest:
        text = f"display: {rest.strip()}"
        logs.event("MARK", text)
    else:
        text = line
        logs.event("NOTE", text)
    if mbw:
        mbw.add_note(text)


def keyboard(logs, mbw, stop, canw):
    for line in sys.stdin:
        handle_line(line, logs, mbw, stop, canw)
        if stop.is_set():
            return


# ------------------------------------------------------------------ main
def main():
    mb.rule(f"T-ADAPTER CAPTURE  [{A.label}]  CAN {A.interface}:{A.channel} (receive only)"
            + ("" if A.no_modbus else f"  +  Modbus {A.ip}:{A.port} every {A.interval} s (read only)"))
    print(f"  logs: {RUN}")
    mb.LOG.meta.update({"label": A.label, "can": f"{A.interface}:{A.channel}", "modbus": not A.no_modbus,
                        "interval_s": A.interval, "python_can": getattr(can, "__version__", "?")})

    li = None
    if A.interface == "socketcan":
        li = link_info(A.channel)
        if li is None:
            sys.exit(f"  {A.channel} not found. USB2CAN-C plugged in?  Then: sudo ../common/can_up.sh listen")
        print(f"  link: kind {li['kind']}, up {li['up']}, state {li['state']}, bitrate {li['bitrate']}, "
              f"ctrlmode {li['ctrlmode'] or '-'}")
        if not li["up"]:
            sys.exit(f"  {A.channel} is DOWN.  sudo ../common/can_up.sh listen")
        if li["kind"] == "can":
            if "LISTEN-ONLY" not in [m.upper() for m in li["ctrlmode"]]:
                sys.exit("  REFUSED: the adapter is NOT listen-only. On the T-adapter the Pi must be invisible.\n"
                         "  Run:  sudo ../common/can_up.sh listen     and start again.")
            if li["bitrate"] != 500000:
                sys.exit(f"  REFUSED: bitrate {li['bitrate']}, FoxESS uses 500000.  sudo ../common/can_up.sh listen")
    mb.LOG.meta["link_start"] = li
    mb.LOG._write_meta()

    logs = Logs()
    logs.event("START", f"label={A.label} can={A.interface}:{A.channel} link={li} "
                        f"modbus={'off' if A.no_modbus else f'{A.ip}:{A.port}'}", echo=False)

    kwargs = {"interface": A.interface, "channel": A.channel}
    if A.interface == "virtual":
        kwargs["receive_own_messages"] = False
    bus = can.Bus(**kwargs)

    stop = threading.Event()
    canw = CanWatch(bus, logs)
    mbw = None if A.no_modbus else ModbusWatch(logs)


    threads = [threading.Thread(target=canw.rx_loop, daemon=True)]
    if mbw:
        threads.append(threading.Thread(target=mbw.loop, daemon=True))
    for th in threads:
        th.start()

    print()
    print("  KEYS (+ Enter):  o BMS cable OUT   i BMS cable IN   f battery OFF   n battery ON")
    print("                   x DC cable DISCONNECTED   c DC cable CONNECTED   p photo   d <display text>")
    print("                   m <volts> meter reading   s status   q stop   (anything else = note)")
    print()
    if sys.stdin and sys.stdin.isatty():
        threading.Thread(target=keyboard, args=(logs, mbw, stop, canw), daemon=True).start()
    else:
        threading.Thread(target=keyboard, args=(logs, mbw, stop, canw), daemon=True).start()

    end = time.time() + A.minutes * 60 if A.minutes else None
    next_status = time.time() + A.status_every
    next_link = time.time() + 5.0
    last_link = li
    try:
        while not stop.is_set():
            if end and time.time() >= end:
                logs.event("STOP", f"--minutes {A.minutes} reached")
                break
            canw.gap_check()
            now = time.time()
            if now >= next_link and A.interface == "socketcan":
                next_link = now + 5.0
                cur = link_info(A.channel)
                if cur and last_link and any(cur.get(k) != last_link.get(k)
                                             for k in ("state", "berr_tx", "berr_rx", "bus_off", "error_passive", "up")):
                    logs.event("CAN", "controller: " + ", ".join(
                        f"{k} {cur.get(k)}" for k in ("state", "berr_tx", "berr_rx", "bus_error", "error_passive",
                                                      "bus_off", "rx_packets", "rx_dropped")))
                if cur:
                    last_link = cur
            if now >= next_status:
                next_status = now + A.status_every
                print(f"  [{hhmmss()}] {canw.status()}")
                if mbw:
                    print(f"             {mbw.status()}")
            stop.wait(0.25)
    except KeyboardInterrupt:
        print("\n  Ctrl+C")
    finally:
        stop.set()
        canw.stop.set()
        if mbw:
            mbw.stop.set()
        for th in threads:
            th.join(timeout=3)
        logs.event("STOP", "capture ended", echo=False)
        try:
            bus.shutdown()
        except Exception:
            pass
        logs.close()
        li_end = link_info(A.channel) if A.interface == "socketcan" else None
        mb.LOG.meta["link_end"] = li_end
        mb.LOG.meta["can_counts"] = canw.count
        mb.LOG.meta["polls"] = canw.polls
        mb.LOG.meta["ids_seen"] = sorted(f"{i:X}" for i, _ in canw.ids_seen)
        mb.LOG._write_meta()
        mb.rule("CAPTURE SUMMARY")
        print(f"  frames: inverter {canw.count['INV']}, BMS {canw.count['BMS']}, other {canw.count.get('?', 0)}, "
              f"error frames {canw.count['ERR']}")
        print(f"  polls by type: {canw.polls or 'none'}")
        print(f"  IDs seen: {len(canw.ids_seen)}")
        if li_end:
            print(f"  controller at end: state {li_end['state']}, rx {li_end['rx_packets']}, "
                  f"rx errors {li_end['rx_errors']}, dropped {li_end['rx_dropped']}")
        if canw.count["INV"] + canw.count["BMS"] == 0:
            print("  !! NO FRAMES. Check: T-adapter seated, wires 5/4/2 -> CAN_H/CAN_L/GND, jumper OFF,")
            print("     bitrate 500000, battery switched on. Compare with the 19:06 capture of 30 Oct.")
        print(f"  analyse:  python3 ta_analyse.py {RUN}")


if __name__ == "__main__":
    main()
