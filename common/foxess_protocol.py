"""
FoxESS BMS CAN protocol -- DECODER ONLY (used by ta_capture.py and ta_analyse.py).

Turns the CAN frames recorded passively between the inverter and the battery BMS into readable text.
It never builds or sends a frame.

Frame layout taken from the community description of the FoxESS HV2600 / ECS4100 BMS protocol:
    Battery-Emulator, Software/src/inverter/FOXESS-CAN.cpp + FOXESS-CAN.h
    https://github.com/dalathegreat/Battery-Emulator (GPL-3.0),
    based on https://github.com/FozzieUK/FoxESS-Canbus-Protocol
    This is NOT a Solarwatt or FoxESS document.

PROTOCOL IN ONE PARAGRAPH
    The inverter is the master. It sends 0x1871 (extended 29-bit ID, 500 kbit/s). Byte 0 says
    what it wants:
        0x01 + byte4 0x00 -> "BMS info"         -> reply 0x1872..0x1879            (every ~1 s)
        0x01 + byte4 0x01 -> "pack status"      -> reply 0x0C05..0x0C0C
        0x01 + byte4 0x04 -> "cell voltages"    -> reply 0x0C1D..0x0CA9 + temps 0x0D21..0x0D59
        0x05              -> "serial numbers"   -> reply 0x1881/82/83 for main BMS + each module
        0x02              -> acknowledge        -> no reply
        0x03              -> date/time (bytes 2-7 = YY MM DD hh mm ss) -> no reply

All multi-byte values are little-endian (low byte first).
"""

POLL_ID = 0x1871
PACK_IDS = [0x0C05, 0x0C06, 0x0C07, 0x0C08, 0x0C09, 0x0C0A, 0x0C0B, 0x0C0C]

FRAME_NAMES = {
    0x1871: "poll (inverter)", 0x1872: "BMS_Limits", 0x1873: "BMS_PackData",
    0x1874: "BMS_CellData", 0x1875: "BMS_Status", 0x1876: "BMS_PackTemps",
    0x1877: "BMS_ErrorsBrand", 0x1878: "BMS_PackStats", 0x1879: "BMS_Flags",
    0x1881: "serial part 1", 0x1882: "serial part 2", 0x1883: "serial part 3",
}
for _i, _id in enumerate(PACK_IDS):
    FRAME_NAMES[_id] = f"pack {_i + 1} status"


# ---------------------------------------------------------------- C-style integer helpers
def u8(x):
    return int(x) & 0xFF


def u16(x):
    return int(x) & 0xFFFF


def s16(x):
    x = int(x) & 0xFFFF
    return x - 0x10000 if x & 0x8000 else x


def cdiv(a, b):
    """C integer division: truncates toward zero (Python // floors)."""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b > 0) else -q


def le16(v):
    v = int(v) & 0xFFFF
    return [v & 0xFF, v >> 8]


def poll_kind(data):
    if not data:
        return "empty"
    if data[0] == 0x01:
        return {0x00: "bms-info", 0x01: "pack-status", 0x04: "cell-voltages"}.get(
            data[4] if len(data) > 4 else -1, f"0x01/b4={data[4]:#04x}" if len(data) > 4 else "0x01/short")
    return {0x02: "ack", 0x03: "timestamp", 0x05: "serials"}.get(data[0], f"unknown {data[0]:#04x}")


# ---------------------------------------------------------------- decoder
def _u(d, i):
    return d[i] | (d[i + 1] << 8)


def _s(d, i):
    return s16(_u(d, i))


def decode(can_id, d):
    """Human-readable decode of one frame. Returns a short string ('' if unknown)."""
    try:
        if can_id == 0x1871:
            k = poll_kind(d)
            if k == "timestamp" and len(d) >= 8:
                return f"poll {k} 20{d[2]:02d}-{d[3]:02d}-{d[4]:02d} {d[5]:02d}:{d[6]:02d}:{d[7]:02d}"
            return f"poll {k}"
        if can_id == 0x1872:
            return (f"limits: Vmax {_u(d,0)/10:.1f} V, Vmin {_u(d,2)/10:.1f} V, "
                    f"Ichg {_u(d,4)/10:.1f} A, Idis {_u(d,6)/10:.1f} A")
        if can_id == 0x1873:
            return f"pack: {_u(d,0)/10:.1f} V, {_s(d,2)/10:+.1f} A, SoC {d[4]} %, remaining {_u(d,6)*10} Wh"
        if can_id == 0x1874:
            return (f"cells: Tmax {_s(d,0)/10:.1f} C, Tmin {_s(d,2)/10:.1f} C, "
                    f"Vcell max {_u(d,4)} mV, min {_u(d,6)} mV")
        if can_id == 0x1875:
            return (f"status: Tavg {_s(d,0)/10:.1f} C, packs-ok {d[2]:08b}, modules {d[3]}, "
                    f"contactor {'ON' if d[4] else 'off'}, cycles {_u(d,6)}")
        if can_id == 0x1876:
            return f"flags: b0 {d[0]:#04x} (1=charge not allowed), Vcell max {_u(d,2)} mV, min {_u(d,6)} mV"
        if can_id == 0x1877:
            who = "main BMS" if d[7] == 0x01 else f"module {d[7] >> 4}"
            return f"error {d[0]:#04x}, type {d[4]:#04x}, fw {d[6]:#04x}, {who}"
        if can_id == 0x1878:
            return f"max AC {_u(d,0)/10:.1f} V, lifetime {d[4] | d[5]<<8 | d[6]<<16 | d[7]<<24} Wh"
        if can_id == 0x1879:
            return f"errors {d[0]:#04x}, state {d[1]:#04x} ({'charging' if d[1]==0x35 else 'discharging' if d[1]==0x2B else '?'})"
        if can_id in (0x1881, 0x1882, 0x1883):
            txt = bytes(x for x in d[1:] if 32 <= x < 127).decode()
            return f"serial pack {d[0]}: '{txt}'"
        if can_id in PACK_IDS:
            return (f"pack {PACK_IDS.index(can_id)+1}: {_s(d,0)/10:+.1f} A, Tmax {d[2]-40} C, "
                    f"Tmin {d[3]-40} C, SoC {d[4]} %, {_u(d,6)/100:.2f} V")
        if 0x0C1D <= can_id <= 0x0CA9:
            return "cell mV " + " ".join(str(_u(d, i)) for i in (0, 2, 4, 6))
        if 0x0D21 <= can_id <= 0x0D59:
            return "cell temps C " + " ".join(str(x - 40) for x in d)
    except (IndexError, ValueError):
        return "(short frame)"
    return ""


def fmt_data(data):
    return " ".join(f"{b:02X}" for b in data)
