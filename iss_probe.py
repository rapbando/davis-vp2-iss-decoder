#!/usr/bin/env python3
"""
iss_probe.py - probe and decode a CABLED Davis Vantage Pro2 ISS through an
FTDI USB-RS485-WE cable (or any RS-485/RS-422 receiver that shows up as a
serial port).

Wiring (see project notes):
    FTDI red    (+5V)  -> 1N5817 diode -> ISS +  (yellow or black, MEASURE first)
    FTDI black  (GND)  -> ISS -
    FTDI orange (A)    -> Davis red
    FTDI yellow (B)    -> Davis green
    FTDI brown/green   -> not connected (120R terminator, only if needed)

This script NEVER writes to the port, so the cable stays in receive-only mode.
It keeps the port open the whole time so USB does not suspend and cut the
ISS power (the FTDI +5V turns off during USB suspend).

VERIFIED on a cabled ISS: 4800 baud, 8N1, normal bit order, one 8-byte
packet every ~2.56 s = 6 data bytes + CRC-16/CCITT (big-endian) over them.
That is the wireless packet minus its 2 trailing over-the-air bytes.

Install:  sudo apt install python3-serial      (or: pip install pyserial)

Usage:
    python3 iss_probe.py selftest
    python3 iss_probe.py scan   [--port /dev/ttyUSB0] [--secs 6]
    python3 iss_probe.py listen --baud 4800 [--parity N] [--reverse] [--csv log.csv]
    python3 iss_probe.py raw    --baud 4800           (hex dump of every burst)

On Windows use e.g. --port COM5.
"""

import argparse
import csv
import sys
import time
from datetime import datetime

try:
    import serial  # pyserial
except ImportError:  # selftest still works without pyserial
    serial = None

DEFAULT_PORT = "/dev/ttyUSB0" if sys.platform != "win32" else "COM3"
PACKET_LEN = 8  # 6 data bytes + 2 CRC bytes
BURST_GAP_S = 0.05  # silence that ends a burst

SCAN_BAUDS = [1200, 2400, 4800, 9600, 14400, 19200, 28800, 38400, 57600,
              76800, 115200, 230400, 250000, 460800, 500000, 921600, 1000000]
SCAN_PARITIES = ["N", "E", "O"]


# --------------------------------------------------------------------------
# CRC and bit helpers
# --------------------------------------------------------------------------
def crc16_ccitt(data: bytes, crc: int = 0x0000) -> int:
    """CRC-16/CCITT (XMODEM): poly 0x1021, init 0, no reflection.
    This is the CRC used by Davis ISS packets and the Vantage serial protocol."""
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


_REV = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))


def reverse_bits(data: bytes) -> bytes:
    """Reverse bit order in every byte (in case the ISS sends MSB first)."""
    return bytes(_REV[b] for b in data)


def packet_ok(pkt: bytes) -> bool:
    return len(pkt) == PACKET_LEN and any(pkt) and crc16_ccitt(pkt) == 0


def find_packets(buf: bytes):
    """Return list of (offset, packet) for every CRC-valid PACKET_LEN window."""
    out = []
    i = 0
    while i + PACKET_LEN <= len(buf):
        win = buf[i:i + PACKET_LEN]
        if packet_ok(win):
            out.append((i, win))
            i += PACKET_LEN
        else:
            i += 1
    return out


# --------------------------------------------------------------------------
# Decoder - based on the publicly reverse-engineered WIRELESS ISS format
# (DeKay / DavisRFM69). Field formulas are unverified for the cabled ISS.
# --------------------------------------------------------------------------
PACKET_TYPES = {
    0x2: "supercap", 0x4: "uv", 0x5: "rain_rate", 0x6: "solar",
    0x7: "solar_cell", 0x8: "temperature", 0x9: "wind_gust",
    0xA: "humidity", 0xE: "rain", 0xC: "unknown_C",
}


def decode(pkt: bytes) -> dict:
    b = pkt
    ptype = b[0] >> 4
    d = {
        "type": PACKET_TYPES.get(ptype, f"0x{ptype:X}"),
        "tx_id": (b[0] & 0x07) + 1,
        "battery_low": bool(b[0] & 0x08),
        "wind_mph": b[1],
        "wind_dir_deg": round(b[2] * 360 / 255) if b[2] else None,
    }
    w34 = (b[3] << 8) | b[4]
    if ptype == 0x8:                      # outside temperature
        raw = w34 - 0x10000 if w34 & 0x8000 else w34
        f = raw / 160.0
        d["temp_f"] = round(f, 1)
        d["temp_c"] = round((f - 32) / 1.8, 1)
    elif ptype == 0xA:                    # outside humidity
        d["humidity_pct"] = round((((b[4] >> 4) << 8) | b[3]) / 10.0, 1)
    elif ptype == 0x9:                    # 10-min wind gust
        d["gust_mph"] = b[3]
    elif ptype == 0xE:                    # rain bucket tip counter (rolls over)
        d["rain_tips"] = b[3] & 0x7F
    elif ptype == 0x5:                    # rain rate (raw; formula varies)
        d["rain_rate_raw"] = ((b[4] & 0x30) << 4) | b[3]
    elif ptype == 0x4:                    # UV index
        raw = w34 >> 6
        d["uv_index"] = None if raw == 0x3FF else round(raw / 50.0, 1)
    elif ptype == 0x6:                    # solar radiation
        raw = w34 >> 6
        d["solar_wm2"] = None if raw == 0x3FF else round(raw * 1.757936)
    elif ptype == 0x2:                    # supercap voltage
        d["supercap_v"] = round(((b[3] << 2) | (b[4] >> 6)) / 100.0, 2)
    else:
        d["raw_3_4"] = f"{b[3]:02X} {b[4]:02X}"
    return d


# --------------------------------------------------------------------------
# Serial helpers
# --------------------------------------------------------------------------
def open_port(port: str, baud: int, parity: str = "N"):
    if serial is None:
        sys.exit("pyserial missing: sudo apt install python3-serial")
    par = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
           "O": serial.PARITY_ODD}[parity]
    return serial.Serial(port, baudrate=baud, parity=par, bytesize=8,
                         stopbits=1, timeout=BURST_GAP_S)


def bursts(ser, duration=None):
    """Yield (timestamp, bytes) for each burst separated by >= BURST_GAP_S."""
    end = time.monotonic() + duration if duration else None
    buf = bytearray()
    t0 = None
    while end is None or time.monotonic() < end:
        chunk = ser.read(256)
        if chunk:
            if not buf:
                t0 = time.time()
            buf += chunk
        elif buf:
            yield t0, bytes(buf)
            buf.clear()
    if buf:
        yield t0, bytes(buf)


def hexs(data: bytes) -> str:
    return " ".join(f"{x:02X}" for x in data)


def ts(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
def cmd_scan(a):
    print(f"Scanning {a.port}: {len(SCAN_BAUDS)} baud rates x "
          f"{len(SCAN_PARITIES)} parities, {a.secs}s each "
          f"(~{len(SCAN_BAUDS) * len(SCAN_PARITIES) * a.secs // 60 + 1} min).")
    print("Wind packets come every ~2.5 s, so expect 2+ bursts per setting.\n")
    print(f"{'baud':>8} {'par':>3} {'bytes':>6} {'bursts':>6} "
          f"{'burst lens':<18} {'CRC ok':>6} {'CRC ok rev':>10}")
    results = []
    for baud in SCAN_BAUDS:
        for par in SCAN_PARITIES:
            try:
                ser = open_port(a.port, baud, par)
            except Exception as e:  # some adapters reject odd rates
                print(f"{baud:>8} {par:>3}  cannot open: {e}")
                continue
            ser.reset_input_buffer()
            got = list(bursts(ser, a.secs))
            ser.close()
            data = b"".join(d for _, d in got)
            ok = sum(len(find_packets(d)) for _, d in got)
            okr = sum(len(find_packets(reverse_bits(d))) for _, d in got)
            lens = ",".join(str(len(d)) for _, d in got[:6])
            print(f"{baud:>8} {par:>3} {len(data):>6} {len(got):>6} "
                  f"{lens:<18} {ok:>6} {okr:>10}")
            results.append((ok + okr, ok >= okr, baud, par, got))
    best = max(results, key=lambda r: r[0], default=None)
    print()
    if best and best[0] > 0:
        _, normal, baud, par, got = best
        flag = "" if normal else " --reverse"
        print(f"FOUND valid packets at {baud} baud, parity {par}"
              f"{' (bit-reversed)' if not normal else ''}.")
        print(f"Next: python3 iss_probe.py listen --port {a.port} "
              f"--baud {baud} --parity {par}{flag}")
    else:
        print("No CRC-valid packets found. Check, in order:")
        print("  1. ISS voltage at the ISS (should be ~4.5-5 V).")
        print("  2. Swap orange/yellow (A/B) and scan again.")
        print("  3. Any 'bytes' > 0 above? If bytes appear at one baud with")
        print("     regular burst lengths, run 'raw' there and send me the dump.")
        print("  4. If no bytes at any baud: the link may not be plain UART ->")
        print("     use a logic analyzer (PulseView) on the data pair.")


def cmd_raw(a):
    ser = open_port(a.port, a.baud, a.parity)
    print(f"Raw bursts on {a.port} @ {a.baud} {a.parity}81  (Ctrl+C to stop)")
    last = None
    for t, data in bursts(ser):
        gap = f"+{t - last:5.2f}s" if last else "       "
        last = t
        d = reverse_bits(data) if a.reverse else data
        pk = find_packets(d)
        mark = f"  CRC-OK x{len(pk)}" if pk else ""
        print(f"{ts(t)} {gap} len={len(data):3d}  {hexs(d)}{mark}")


def cmd_listen(a):
    ser = open_port(a.port, a.baud, a.parity)
    writer = None
    if a.csv:
        f = open(a.csv, "a", newline="")
        writer = csv.writer(f)
        if f.tell() == 0:
            writer.writerow(["time", "packet_hex", "decoded"])
    print(f"Listening on {a.port} @ {a.baud} {a.parity}81"
          f"{' (bit-reversed)' if a.reverse else ''}  (Ctrl+C to stop)")
    good = bad = 0
    for t, data in bursts(ser):
        d = reverse_bits(data) if a.reverse else data
        pkts = find_packets(d)
        if not pkts:
            bad += 1
            print(f"{ts(t)}  no valid packet in {len(data)} bytes: {hexs(d)}")
            continue
        for _, p in pkts:
            good += 1
            dec = decode(p)
            fields = "  ".join(f"{k}={v}" for k, v in dec.items())
            print(f"{ts(t)}  {hexs(p)}  {fields}")
            if writer:
                writer.writerow([datetime.fromtimestamp(t).isoformat(),
                                 hexs(p), fields])
                f.flush()
        if (good + bad) % 20 == 0:
            print(f"--- {good} good packets, {bad} bad bursts ---")


def cmd_selftest(_a):
    """Check CRC/decoder with synthetic packets (no hardware needed)."""
    def make(body6):
        c = crc16_ccitt(body6)
        return body6 + bytes([c >> 8, c & 0xFF])

    # temperature 72.5 F -> 72.5*160 = 11600 = 0x2D50; wind 5 mph, dir 128
    t = make(bytes([0x80, 5, 128, 0x2D, 0x50, 0]))
    # humidity 55.3% -> 553 = 0x229 -> b3=0x29, b4 high nibble=0x2
    h = make(bytes([0xA0, 3, 64, 0x29, 0x20, 0]))
    assert packet_ok(t) and packet_ok(h)
    # real packet captured from the cabled ISS (54.2 F)
    real = bytes.fromhex("8002 2021 DB00 DFC6")
    assert packet_ok(real) and decode(real)["temp_f"] == 54.2, decode(real)
    assert decode(t)["temp_f"] == 72.5, decode(t)
    assert decode(h)["humidity_pct"] == 55.3, decode(h)
    stream = b"\x55\x12" + t + b"\xFF" + h
    assert [p for _, p in find_packets(stream)] == [t, h]
    assert find_packets(reverse_bits(reverse_bits(stream))) == find_packets(stream)
    bad = bytearray(t); bad[3] ^= 1
    assert not packet_ok(bytes(bad))
    print("temp packet:", hexs(t), decode(t))
    print("hum  packet:", hexs(h), decode(h))
    print("selftest OK")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, need_baud):
        sp.add_argument("--port", default=DEFAULT_PORT)
        if need_baud:
            sp.add_argument("--baud", type=int, required=True)
            sp.add_argument("--parity", choices="NEO", default="N")
            sp.add_argument("--reverse", action="store_true",
                            help="reverse bit order of each byte")

    s = sub.add_parser("scan", help="try baud rates/parities, look for CRC-valid packets")
    common(s, False)
    s.add_argument("--secs", type=int, default=6)
    r = sub.add_parser("raw", help="hex dump every burst")
    common(r, True)
    l = sub.add_parser("listen", help="decode packets continuously")
    common(l, True)
    l.add_argument("--csv", help="append decoded packets to this CSV file")
    sub.add_parser("selftest", help="test CRC/decoder without hardware")

    a = p.parse_args()
    try:
        {"scan": cmd_scan, "raw": cmd_raw, "listen": cmd_listen,
         "selftest": cmd_selftest}[a.cmd](a)
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
