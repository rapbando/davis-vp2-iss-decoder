#!/usr/bin/env python3
"""
davis_cabled.py - WeeWX driver for a CABLED Davis Vantage Pro2 ISS read
directly over RS-485 (FTDI USB-RS485-WE cable), with no console or Envoy.

Packet format (verified on hardware): 4800 baud 8N1, one 8-byte packet every
~2.56 s = 6 data bytes + CRC-16/CCITT (big-endian). Same byte layout as the
wireless ISS packet without its 2 trailing over-the-air bytes.

The driver never writes to the port, so the FTDI cable stays receive-only.

Install (WeeWX 5):
  1. Copy this file into the WeeWX user directory:
       deb/rpm install:  /etc/weewx/bin/user/davis_cabled.py
       pip install:      ~/weewx-data/bin/user/davis_cabled.py
  2. In weewx.conf set   [Station] station_type = DavisCabledISS
     and add the section:

       [DavisCabledISS]
           driver = user.davis_cabled
           port = /dev/serial/by-id/usb-FTDI_...-if00-port0
           # 0.2 mm for metric (CEU) rain collectors, 0.01 in for US ones
           rain_bucket_mm = 0.2
           # degrees added to the raw wind direction (calibration)
           wind_dir_offset = 0

  3. Let the weewx service user open the port:  sudo usermod -aG dialout weewx
  4. sudo systemctl restart weewx ; watch: sudo journalctl -u weewx -f

Test without running WeeWX (prints LOOP packets):
  deb:  sudo PYTHONPATH=/usr/share/weewx python3 /etc/weewx/bin/user/davis_cabled.py --port /dev/ttyUSB0
  pip:  python3 ~/weewx-data/bin/user/davis_cabled.py --port /dev/ttyUSB0   (inside the weewx venv)

UNVERIFIED so far: wind direction/speed scaling, UV and solar scaling,
rain counts and rain rate (all use the wireless ISS formulas).
"""

import logging
import time

import weewx
import weewx.drivers

DRIVER_NAME = "DavisCabledISS"
DRIVER_VERSION = "0.1"

log = logging.getLogger(__name__)

PACKET_LEN = 8
MM_PER_INCH = 25.4


def loader(config_dict, _engine):
    return DavisCabledDriver(**config_dict[DRIVER_NAME])


def confeditor_loader():
    return DavisCabledConfEditor()


# --------------------------------------------------------------------------
# Packet helpers
# --------------------------------------------------------------------------
def crc16_ccitt(data, crc=0):
    """CRC-16/CCITT (XMODEM): poly 0x1021, init 0."""
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def packet_ok(pkt):
    return len(pkt) == PACKET_LEN and crc16_ccitt(pkt) == 0 and any(pkt[:6])


def extract_packets(buf):
    """Pull CRC-valid packets out of a bytearray (consumed in place)."""
    out = []
    i = 0
    while i + PACKET_LEN <= len(buf):
        cand = bytes(buf[i:i + PACKET_LEN])
        if packet_ok(cand):
            out.append(cand)
            i += PACKET_LEN
        else:
            i += 1
    del buf[:i]
    return out


class Decoder(object):
    """Turns ISS packets into WeeWX LOOP fields (weewx.US units)."""

    def __init__(self, rain_bucket_mm=0.2, wind_dir_offset=0.0):
        self.bucket_in = rain_bucket_mm / MM_PER_INCH
        self.wind_dir_offset = wind_dir_offset
        self.last_rain_count = None

    def decode(self, b):
        ptype = b[0] >> 4
        p = {"txBatteryStatus": 1 if b[0] & 0x08 else 0,
             "windSpeed": float(b[1])}
        if b[1] == 0:
            p["windDir"] = None
        else:
            p["windDir"] = (b[2] * 360.0 / 255.0 + self.wind_dir_offset) % 360.0
        w34 = (b[3] << 8) | b[4]

        if ptype == 0x8:                                  # temperature
            raw = w34 - 0x10000 if w34 & 0x8000 else w34
            if raw != -1:                                 # 0xFFFF = no sensor
                p["outTemp"] = raw / 160.0
        elif ptype == 0xA:                                # humidity
            hum = ((((b[4] >> 4) & 0x0F) << 8) | b[3]) / 10.0
            if 0 < hum <= 100:
                p["outHumidity"] = hum
        elif ptype == 0x9:                                # 10-min gust
            p["windGust"] = float(b[3])
        elif ptype == 0x4:                                # UV
            raw = w34 >> 6
            if raw != 0x3FF:
                p["UV"] = raw / 50.0
        elif ptype == 0x6:                                # solar radiation
            raw = w34 >> 6
            if raw != 0x3FF:
                p["radiation"] = raw * 1.757936
        elif ptype == 0xE:                                # rain tip counter
            count = b[3] & 0x7F                           # 7-bit, rolls over
            if self.last_rain_count is not None:
                tips = (count - self.last_rain_count) % 128
                p["rain"] = tips * self.bucket_in
            self.last_rain_count = count
        elif ptype == 0x5:                                # rain rate
            raw = ((b[4] & 0x30) << 4) | b[3]
            if raw == 0x3FF:
                p["rainRate"] = 0.0
            elif raw > 0:
                secs = raw / 16.0 if (b[4] & 0x40) == 0 else float(raw)
                p["rainRate"] = 3600.0 / secs * self.bucket_in   # in/hr
        return p


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------
class DavisCabledDriver(weewx.drivers.AbstractDevice):

    def __init__(self, **stn_dict):
        self.port = stn_dict.get("port", "/dev/ttyUSB0")
        self.baud = int(stn_dict.get("baud", 4800))
        self.max_silence = float(stn_dict.get("max_silence", 30))
        self.decoder = Decoder(float(stn_dict.get("rain_bucket_mm", 0.2)),
                               float(stn_dict.get("wind_dir_offset", 0)))
        self.ser = None
        log.info("driver %s on %s @ %d baud", DRIVER_VERSION, self.port, self.baud)

    @property
    def hardware_name(self):
        return "Davis Vantage Pro2 cabled ISS"

    def _open(self):
        import serial
        try:
            self.ser = serial.Serial(self.port, self.baud, bytesize=8,
                                     parity=serial.PARITY_NONE, stopbits=1,
                                     timeout=1)
        except serial.SerialException as e:
            raise weewx.WeeWxIOError("cannot open %s: %s" % (self.port, e))

    def closePort(self):
        if self.ser is not None:
            try:
                self.ser.close()
            finally:
                self.ser = None

    def genLoopPackets(self):
        if self.ser is None:
            self._open()
        buf = bytearray()
        last_good = time.time()
        while True:
            try:
                chunk = self.ser.read(64)
            except Exception as e:
                self.closePort()
                raise weewx.WeeWxIOError("read error on %s: %s" % (self.port, e))
            if chunk:
                buf.extend(chunk)
                for pkt in extract_packets(buf):
                    last_good = time.time()
                    fields = self.decoder.decode(pkt)
                    fields["dateTime"] = int(last_good + 0.5)
                    fields["usUnits"] = weewx.US
                    yield fields
                if len(buf) > 256:
                    del buf[:-PACKET_LEN]
            if time.time() - last_good > self.max_silence:
                self.closePort()
                raise weewx.WeeWxIOError("no valid ISS packets for %ds" % self.max_silence)


class DavisCabledConfEditor(weewx.drivers.AbstractConfEditor):
    @property
    def default_stanza(self):
        return """
[DavisCabledISS]
    # Cabled Davis Vantage Pro2 ISS via USB-RS485 adapter
    driver = user.davis_cabled
    port = /dev/ttyUSB0
    # 0.2 mm for metric (CEU) rain collectors, 0.254 for 0.01 in
    rain_bucket_mm = 0.2
    wind_dir_offset = 0
"""

    def prompt_for_settings(self):
        print("Serial port of the USB-RS485 adapter, e.g. /dev/ttyUSB0")
        port = self._prompt("port", "/dev/ttyUSB0")
        return {"port": port}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="print LOOP packets from the ISS")
    ap.add_argument("--port", default="/dev/ttyUSB0")
    ap.add_argument("--rain-bucket-mm", default="0.2")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    drv = DavisCabledDriver(port=a.port, rain_bucket_mm=a.rain_bucket_mm)
    try:
        for p in drv.genLoopPackets():
            print(p)
    except KeyboardInterrupt:
        pass
    finally:
        drv.closePort()
