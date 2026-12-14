#!/usr/bin/env python3
"""
Shared Modbus TCP helper for the inverter tests of Chapter 3 of the thesis.

Lives in common/. Every test script adds this folder to its path and does `import mb`.

AUTOMATIC RAW LOGGING
    As soon as a script imports mb, a run folder is created next to the script:
        <test folder>/logs/<YYYYmmdd_HHMMSS>_<script>/
            console.txt      everything the script prints (no need for `tee`)
            modbus_raw.csv   EVERY read and write: unix time, time since start,
                             op, register name, address, value, raw words, latency
                             in ms, error -- this is the raw data for the plots
            meta.json        script, arguments, start/end, counts, host, port
    The logging does not change the test logic of the scripts.
    MBLOG=0 switches logging off.

Modbus TCP client (stdlib only, MBAP framing, unit 247) with:
  * FC03/FC04  read holding / input registers
  * FC06  write single register
  * FC16  write multiple registers   (needed for the I32 power command)
  * a persistent connection, so a control loop does not open a socket per write
  * typed decode helpers for the FoxESS gain/type conventions

Register facts below come from FoxESS.Modbus.Protocol V1.05.04.00 (2025-12-15).
Nothing here has been verified on the Solarwatt build -- that is the point of
the tests.

Python 3.7+. No third-party packages.
"""

import atexit
import csv
import json
import os
import platform
import socket
import struct
import sys
import threading
import time

PORT = 502   # Modbus TCP port of the inverter

VERSION = "3.0 (25 Oct 2026, raw logging)"


# ----------------------------------------------------------------------------
# automatic run logging
# ----------------------------------------------------------------------------
class _Tee:
    def __init__(self, stream, fileobj):
        self.stream, self.file = stream, fileobj

    def write(self, s):
        self.stream.write(s)
        try:
            self.file.write(s)
        except ValueError:
            pass
        return len(s)

    def flush(self):
        self.stream.flush()
        try:
            self.file.flush()
        except ValueError:
            pass

    def isatty(self):
        return self.stream.isatty()

    def __getattr__(self, name):
        return getattr(self.stream, name)


class RunLog:
    """One folder per script run: console.txt, modbus_raw.csv, meta.json."""

    def __init__(self):
        self.enabled = os.environ.get("MBLOG", "1") != "0"
        self.t0 = time.time()
        self.counts = {"read": 0, "write": 0, "error": 0}
        self.lock = threading.Lock()
        self.dir = None
        if not self.enabled:
            return
        main = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else os.path.abspath("x")
        stem = os.path.splitext(os.path.basename(main))[0] or "interactive"
        base = os.environ.get("MBLOG_DIR") or os.path.join(os.path.dirname(main), "logs")
        self.dir = os.path.join(base, time.strftime("%Y%m%d_%H%M%S", time.localtime(self.t0)) + "_" + stem)
        os.makedirs(self.dir, exist_ok=True)
        self._csvf = open(os.path.join(self.dir, "modbus_raw.csv"), "w", newline="")
        self._w = csv.writer(self._csvf)
        self._w.writerow(["t_unix", "t_rel_s", "op", "name", "address", "value", "raw_hex",
                          "latency_ms", "error"])
        self._console = open(os.path.join(self.dir, "console.txt"), "w")
        sys.stdout = _Tee(sys.stdout, self._console)
        sys.stderr = _Tee(sys.stderr, self._console)
        self.meta = {
            "script": main, "argv": sys.argv[1:], "mb_version": VERSION,
            "start_local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.t0)),
            "start_unix": self.t0, "host": platform.node(), "python": platform.python_version(),
            "port": PORT,
        }
        self._write_meta()
        atexit.register(self.close)

    def _write_meta(self):
        with open(os.path.join(self.dir, "meta.json"), "w") as f:
            json.dump(self.meta, f, indent=2)

    def row(self, t_start, op, name, address, value, raw, latency_s, error=""):
        if not self.enabled:
            return
        with self.lock:
            self.counts["error" if error else op] = self.counts.get("error" if error else op, 0) + 1
            raw_hex = raw.hex() if isinstance(raw, (bytes, bytearray)) else (raw or "")
            self._w.writerow([f"{t_start:.4f}", f"{t_start - self.t0:.4f}", op, name, address,
                              "" if value is None else value, raw_hex,
                              f"{latency_s * 1000:.1f}", error])

    def note(self, text):
        """Free-text marker in modbus_raw.csv (op = note)."""
        self.row(time.time(), "note", text, "", None, b"", 0.0)

    def close(self):
        if not self.enabled or self._csvf.closed:
            return
        self.meta["end_local"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.meta["duration_s"] = round(time.time() - self.t0, 1)
        self.meta["counts"] = self.counts
        self._write_meta()
        self._csvf.close()
        try:
            sys.stdout.flush()
        except Exception:
            pass
        if isinstance(sys.stdout, _Tee):
            sys.stdout = sys.stdout.stream
        if isinstance(sys.stderr, _Tee):
            sys.stderr = sys.stderr.stream
        self._console.close()
        print(f"  [mb] raw log: {self.dir}")


LOG = RunLog()

# ----------------------------------------------------------------------------
# connection defaults -- override on the command line of each script
# ----------------------------------------------------------------------------
DEFAULT_IP = "INVERTER_IP"      # placeholder: give the inverter IP as first argument or set it here
DEFAULT_UNIT = 247
TIMEOUT = 8

FC_READ_HOLDING = 0x03
FC_READ_INPUT = 0x04
FC_WRITE_SINGLE = 0x06
FC_WRITE_MULTI = 0x10

EXCEPTIONS = {
    1: "illegal function        -> this function code is not implemented",
    2: "illegal data address    -> register absent or not writable here",
    3: "illegal data value      -> value outside the accepted range",
    4: "slave device failure    -> the inverter refused internally",
    5: "acknowledge             -> accepted, processing takes time",
    6: "slave device busy       -> retry later",
    8: "no permission           -> register exists but is locked",
    10: "gateway path unavailable",
    11: "gateway target failed to respond",
}


class ModbusError(Exception):
    """Inverter answered with an exception frame."""

    def __init__(self, code):
        self.code = code
        super().__init__(f"exception {code} ({EXCEPTIONS.get(code, 'unknown')})")


class Timeout(Exception):
    pass


# ----------------------------------------------------------------------------
# register map -- name: (address, words, type, gain, unit, note)
# ----------------------------------------------------------------------------
# type: U16 U32 I16 I32
R = {
    # --- identity / liveness -------------------------------------------------
    "protocol_version":    (39000, 2, "U32", 1,    "",   "sanity check"),
    "model_id":            (39050, 1, "U16", 1,    "",   ""),
    "bms1_online":         (37002, 1, "U16", 1,    "",   "0 offline / 1 online"),

    # --- battery, as the BMS sees it ----------------------------------------
    "bms1_voltage":        (37609, 1, "U16", 10,   "V",  ""),
    "bms1_current":        (37610, 1, "I16", 10,   "A",  ">0 CHARGING, <0 discharging"),
    "bms1_soc":            (37612, 1, "U16", 1,    "%",  ""),

    # --- battery, as the inverter sees it (OPPOSITE SIGN to bms1_current) ----
    "bat1_voltage":        (39227, 1, "I16", 10,   "V",  ""),
    "bat1_current":        (39228, 2, "I32", 1000, "A",  ">0 DISCHARGE, <0 charge"),
    "bat1_power":          (39230, 2, "I32", 1,    "W",  ">0 DISCHARGE, <0 charge"),

    # --- inverter / grid / loads --------------------------------------------
    "inv_active_power":    (39134, 2, "I32", 1000, "kW", ""),
    "pv1_power":           (39279, 2, "I32", 1,    "W",  ""),

    # --- available charge / discharge power ---------------------------------
    "bat_max_discharge_w": (46018, 2, "I32", 1,    "W",  "Pwr_limit Bat_Up"),
    "bat_max_charge_w":    (46020, 2, "I32", 1,    "W",  "Pwr_limit Bat_Dn"),

    # --- the control block under test ---------------------------------------
    "remote_control":      (46001, 1, "U16", 1,    "",   "bitfield, see below"),
    "remote_timeout_set":  (46002, 1, "U16", 1,    "s",  "watchdog period"),
    "remote_power_cmd":    (46003, 2, "I32", 1,    "W",  "THE setpoint"),
    "remote_countdown":    (46007, 1, "U16", 1,    "s",  "read-only watchdog view"),

    # --- limits (RW, restore after touching) --------------------------------
    "bat_max_chg_current": (46607, 1, "I16", 10,   "A",  "doc range H3 [0,26]"),
    "bat_max_dis_current": (46608, 1, "I16", 10,   "A",  "doc range H3 [0,26]"),
    "soc_min":             (46609, 1, "U16", 1,    "%",  "[10,100]"),
    "soc_max":             (46610, 1, "U16", 1,    "%",  "[10,100]"),
    "soc_min_ongrid":      (46611, 1, "U16", 1,    "%",  "[10,100]"),

    # --- operating context ---------------------------------------------------
    "work_mode":           (49203, 1, "U16", 1,    "",   "1 SelfUse 2 FeedIn 3 BackUp 4 Peak 6 FChg 7 FDis"),
    "sys_power_state":     (49228, 1, "U16", 1,    "",   "0 off / 1 on, RO"),
    "bms1_max_cell_mv":    (37619, 1, "U16", 1,    "mV", ""),
    "bms1_min_cell_mv":    (37620, 1, "U16", 1,    "mV", ""),

    # === identity and battery configuration ===================================
    "master_version":      (36001, 1, "U16", 1,    "",   "inverter master firmware"),
    "slave_version":       (36002, 1, "U16", 1,    "",   "inverter slave firmware"),
    "manager_version":     (36003, 1, "U16", 1,    "",   "inverter manager firmware"),
    "bms1_slave_number":   (37032, 1, "U16", 1,    "",   "number of battery modules [0,32]"),
    "bms1_fault1":         (37626, 1, "U16", 1,    "",   "bitfield"),
    "bms1_fault2":         (37627, 1, "U16", 1,    "",   "bitfield"),
    "bms1_fault3":         (37628, 1, "U16", 1,    "",   "bitfield"),
    "bms1_fault4":         (37629, 1, "U16", 1,    "",   "bitfield"),
    "bms1_fault5":         (37630, 1, "U16", 1,    "",   "bitfield"),
    "bms1_fault6":         (37631, 1, "U16", 1,    "",   "bitfield"),
    "rated_power":         (39053, 2, "I32", 1000, "kW", "Pn"),
    "max_active_power":    (39055, 2, "I32", 1000, "kW", "Pmax"),
    "alarm1":              (39067, 1, "U16", 1,    "",   "bitfield, doc 4.1"),
    "alarm2":              (39068, 1, "U16", 1,    "",   "bitfield, doc 4.1"),
    "alarm3":              (39069, 1, "U16", 1,    "",   "bitfield, doc 4.1"),
}

# model name: ASCII string register (16 words), read with read_string()
MODEL_NAME = 39002

WORK_MODES = {1: "Self Use", 2: "Feed-in Priority", 3: "BackUp",
              4: "Peak Shaving", 6: "Force Charge", 7: "Force Discharge"}

# 46001 Remote Control bitfield
BIT_ENABLE = 0x0001          # bit 0
BIT_POSITIVE_IS_LOAD = 0x0002  # bit 1: 0 = generation-positive, 1 = consumption-positive
TARGET_AC = 0x0000           # bits 3:2 = 00
TARGET_BATTERY = 0x0004      # bits 3:2 = 01
TARGET_GRID = 0x0008         # bits 3:2 = 10
TARGET_AC_GRID_FIRST = 0x000C  # bits 3:2 = 11

TARGET_NAMES = {
    TARGET_AC: "AC",
    TARGET_BATTERY: "Battery",
    TARGET_GRID: "Grid (CT/Meter)",
    TARGET_AC_GRID_FIRST: "AC (grid first)",
}


def describe_remote_control(value):
    parts = ["ENABLED" if value & BIT_ENABLE else "disabled"]
    parts.append("consumption-positive" if value & BIT_POSITIVE_IS_LOAD
                 else "generation-positive")
    parts.append("target=" + TARGET_NAMES.get(value & 0x000C, "?"))
    return f"0x{value:04X} [" + ", ".join(parts) + "]"


# ----------------------------------------------------------------------------
# client
# ----------------------------------------------------------------------------
class Client:
    """One persistent Modbus TCP connection. Reconnects on demand."""

    def __init__(self, ip=DEFAULT_IP, unit=DEFAULT_UNIT, port=PORT, timeout=TIMEOUT):
        self.ip, self.unit, self.port, self.timeout = ip, unit, port, timeout
        self.sock = None
        self.tid = 0

    # -- plumbing ------------------------------------------------------------
    def connect(self):
        if self.sock is None:
            self.sock = socket.create_connection((self.ip, self.port),
                                                 timeout=self.timeout)
            self.sock.settimeout(self.timeout)
        return self.sock

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _txn(self, pdu):
        self.tid = (self.tid + 1) % 0xFFFF
        frame = struct.pack(">HHHB", self.tid, 0, len(pdu) + 1, self.unit) + pdu
        for attempt in (1, 2):
            try:
                sock = self.connect()
                sock.sendall(frame)
                head = self._recv_exact(sock, 6)
                length = struct.unpack(">H", head[4:6])[0]
                body = self._recv_exact(sock, length)
                break
            except (OSError, socket.timeout, ConnectionError) as exc:
                self.close()
                if attempt == 2:
                    raise Timeout(str(exc))
        fc = body[1]
        if fc & 0x80:
            raise ModbusError(body[2])
        return body[2:]

    @staticmethod
    def _recv_exact(sock, n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("peer closed mid-frame")
            buf += chunk
        return buf

    # -- unlogged wire ops ---------------------------------------------------
    def _rr(self, address, count, fc):
        return self._txn(struct.pack(">BHH", fc, address, count))[1:]   # strip byte-count

    def _ws(self, address, word):
        return self._txn(struct.pack(">BHH", FC_WRITE_SINGLE, address, word & 0xFFFF))

    def _wm(self, address, words):
        body = struct.pack(">BHHB", FC_WRITE_MULTI, address, len(words), len(words) * 2)
        body += b"".join(struct.pack(">H", w & 0xFFFF) for w in words)
        return self._txn(body)

    def _logged(self, op, name, address, fn, value_of=None, value=None):
        t = time.time()
        t_m = time.perf_counter()
        try:
            res = fn()
        except Exception as exc:
            LOG.row(t, op, name, address, value, b"", time.perf_counter() - t_m,
                    f"{type(exc).__name__}: {exc}")
            raise
        val = value_of(res) if value_of else value
        LOG.row(t, op, name, address, val, res if op == "read" else value_raw_hex(value, address),
                time.perf_counter() - t_m)
        return res

    # -- raw ops (logged) ----------------------------------------------------
    def read_raw(self, address, count, fc=FC_READ_HOLDING):
        return self._logged("read", f"raw[{count}]", address, lambda: self._rr(address, count, fc))

    def write_single_raw(self, address, word):
        return self._logged("write", "raw", address, lambda: self._ws(address, word), value=word)

    def write_multi_raw(self, address, words):
        return self._logged("write", "raw", address, lambda: self._wm(address, words), value=list(words))

    # -- typed ops (logged with name and engineering value) ------------------
    def read(self, name, fc=FC_READ_HOLDING):
        addr, words, typ, gain, unit, _ = R[name]
        raw = self._logged("read", name, addr, lambda: self._rr(addr, words, fc),
                           value_of=lambda r: _decode(r, typ) / gain)
        return _decode(raw, typ) / gain

    def read_int(self, name, fc=FC_READ_HOLDING):
        addr, words, typ, gain, unit, _ = R[name]
        raw = self._logged("read", name, addr, lambda: self._rr(addr, words, fc),
                           value_of=lambda r: _decode(r, typ) / gain)
        return _decode(raw, typ)

    def _write_words(self, name, raw_value, eng_value):
        addr, words, typ, gain, unit, _ = R[name]
        if words == 1:
            fn = lambda: self._ws(addr, raw_value)
        else:
            hi, lo = struct.unpack(">HH", struct.pack(">i", raw_value))
            fn = lambda: self._wm(addr, [hi, lo])
        self._logged("write", name, addr, fn, value=eng_value)

    def write(self, name, value):
        """value in ENGINEERING units; gain applied here."""
        gain = R[name][3]
        raw_value = int(round(value * gain))
        self._write_words(name, raw_value, value)
        return raw_value

    def write_raw_value(self, name, raw_value):
        """value ALREADY in raw register units (no gain applied)."""
        gain = R[name][3]
        self._write_words(name, raw_value, raw_value / gain)
        return raw_value

    def read_string(self, address, words=16, fc=FC_READ_HOLDING):
        raw = self._logged("read", f"str@{address}", address, lambda: self._rr(address, words, fc))
        # The Solarwatt/FoxESS firmware stores one character per 16-bit register
        # (e.g. b"\0V\0S\0N..."), so splitting at the first null byte would print only "V".
        # Keep every printable ASCII byte instead; the raw bytes stay in modbus_raw.csv.
        return "".join(chr(b) for b in raw if 32 <= b < 127).strip()


def value_raw_hex(value, address):
    """For write rows: the written value as text (kept short)."""
    return "" if value is None else str(value)


def _decode(raw, typ):
    if typ == "U16":
        return struct.unpack(">H", raw[:2])[0]
    if typ == "I16":
        return struct.unpack(">h", raw[:2])[0]
    if typ == "U32":
        return struct.unpack(">I", raw[:4])[0]
    if typ == "I32":
        return struct.unpack(">i", raw[:4])[0]
    raise ValueError(typ)


# ----------------------------------------------------------------------------
# small conveniences shared by the scripts
# ----------------------------------------------------------------------------
BOOLEAN_FLAGS = {"--arm", "--big"}


def args_or_defaults():
    """[ip] [unit] as the first positional arguments. The value after an option
    (e.g. '--label TA1_normal') is no longer taken for the IP or unit."""
    ip = DEFAULT_IP
    unit = DEFAULT_UNIT
    argv = sys.argv[1:]
    positional = []
    for i, a in enumerate(argv):
        if a.startswith("-"):
            continue
        prev = argv[i - 1] if i > 0 else ""
        if prev.startswith("--") and prev not in BOOLEAN_FLAGS:
            continue
        positional.append(a)
    if len(positional) > 0:
        ip = positional[0]
    if len(positional) > 1:
        unit = int(positional[1])
    return ip, unit


def flag(name):
    return name in sys.argv[1:]


def rule(title=""):
    print()
    print("=" * 96)
    if title:
        print(f"  {title}")
        print("=" * 96)


def require_arm(what):
    """Refuse to change inverter state unless the operator explicitly says so."""
    if flag("--arm"):
        return
    print()
    print("!" * 96)
    print(f"  This script CHANGES INVERTER STATE: {what}")
    print("  Re-run with --arm once you are physically at the bench and ready.")
    print("  Nothing was written.")
    print("!" * 96)
    sys.exit(2)
