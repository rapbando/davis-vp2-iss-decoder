# davis-vp2-iss-decoder

Read a **cabled Davis Vantage Pro2 ISS** (the outdoor sensor suite) straight
from a PC over RS-485, with no Vantage console, Envoy or WeatherLink logger,
and feed it into [WeeWX](https://weewx.com/) and Telegram.

## Features

- **Verified packet format.** The cabled ISS sends one 8-byte packet every
  ~2.56 s at **4800 baud, 8N1**: 6 data bytes and a CRC-16/CCITT over them.
  That's the wireless ISS packet without its 2 trailing over-the-air bytes.
- **Receive-only.** None of the scripts ever write to the serial port.
- **`iss_probe.py`**: a standalone probe and decoder. It needs only pyserial.
  - `scan` tries baud rates, parities and bit orders, and looks for CRC-valid packets.
  - `raw` prints a timestamped hex dump of every burst.
  - `listen` decodes the packets live and can append them to a CSV file.
  - `selftest` checks the CRC and the decoder without any hardware.
- **`davis_cabled.py`**: a WeeWX 5 driver (`DavisCabledISS`).
  - Sensors: temperature, humidity, wind speed/direction, 10-minute gust,
    rain (bucket tips, rollover-safe), rain rate, UV, solar radiation and the
    transmitter battery flag.
  - Settings: rain bucket size (0.2 mm or 0.01 in) and a wind direction offset.
  - It reopens the port if the ISS goes silent.
- **`telegram_wx.py`**: a WeeWX service that connects the station to a Telegram bot.
  - `/meteo` (also `/weather`, `/wx`) replies with the current temperature,
    today's min/max, humidity, dew point, wind and gust, today's rain and rain
    rate, UV and solar.
  - Automatic alerts for strong gusts, rain starting after a dry spell, frost
    and high UV. Thresholds and cooldown are configurable, with hysteresis so
    an alert doesn't repeat.
  - Works in private chats and groups. Only the chat IDs you list are
    answered; other chats are ignored and logged.
  - Today's totals are seeded from the WeeWX database, so a restart doesn't
    reset them.

## Hardware

| Part | Used here | Notes |
|---|---|---|
| Sensor suite | Davis Vantage Pro2 **cabled** ISS (6152C / 6162C) | A wireless ISS sends by radio only, so this won't work with it. |
| ISS cable | Davis 4-conductor, 26 AWG, RJ-11 plug | 30 m is included, up to 300 m with Davis extensions. **Not a standard phone cable** (see the warning below). Cut the plug off, or use an RJ-11 breakout. |
| USB-RS485 converter | **FTDI USB-RS485-WE-5000-BT** (5 m) | FT232R chip, bare tinned wires, shows up as `/dev/ttyUSB0`. The 1.8 m `USB-RS485-WE-1800-BT` is identical. |
| Diode | 1N5817 Schottky | Reverse-polarity protection on the ISS supply. It drops only ~0.3 V, so the ISS still gets ~4.7 V. |

No console, Envoy or data logger is needed. The FTDI cable powers the ISS
and receives its data.

### FTDI USB-RS485-WE wires

From the FTDI datasheet (DS_USB_RS485_CABLES):

| Colour | Signal | Notes |
|---|---|---|
| red | +5 V out | 250 mA max, **off during USB suspend** |
| black | GND | |
| orange | Data+ (A) | |
| yellow | Data− (B) | |
| brown | 120 Ω terminator, pin 1 | Internal resistor between brown and green |
| green | 120 Ω terminator, pin 2 | |

### Wiring

```
 PC USB ── FTDI USB-RS485-WE                         Davis cabled ISS
                                                     (4-wire RJ-11 cable)
            red    (+5 V) ──►|── 1N5817 ───────────── black   (ISS +)
            black  (GND)  ─────────────────────────── yellow  (ISS −)
            orange (A)    ─────────────────────────── red     (data)
            yellow (B)    ─────────────────────────── green   (data)
            brown, green  ── not connected (see termination below)
```

| FTDI wire | Davis wire | Function |
|---|---|---|
| red (+5 V) | through 1N5817 (band toward the ISS), then **black** | ISS + |
| black (GND) | **yellow** | ISS − (ground) |
| orange (A) | red | RS-485 A |
| yellow (B) | green | RS-485 B |
| brown / green | — | 120 Ω terminator, unused |

On the Davis cable, **black is + and yellow is −**. The colours don't
match across the two cables: FTDI black (GND) goes to Davis *yellow*, and
FTDI yellow (B) goes to Davis *green*.

> ⚠️ **The Davis RJ-11 cable is not a common telephone cable.** It looks like
> one, but its conductors are paired differently from a standard phone cable.
> Don't replace or extend it with an ordinary telephone cord or coupler: the
> power and data pins may not line up, and the RS-485 pair may not be twisted
> together. Use the original Davis cable or a Davis extension cable.

> ⚠️ This was measured on our cable. If yours is an extension or was
> re-crimped, check with a meter before connecting the FTDI +5 V. The diode
> protects against a swap, but measure anyway.

**Notes**

- **A/B swapped?** If `scan` sees bytes but no CRC-valid packets, swap
  orange and yellow. Reversed data lines don't damage anything.
- **Termination:** usually not needed on short runs. For long cables or
  framing errors, connect brown to
  orange and green to yellow. That puts the internal 120 Ω across A/B.
- **USB suspend:** the FTDI +5 V turns off when USB suspends, and that cuts
  power to the ISS. The driver and `listen` keep the port open, which
  prevents suspend. On a headless box you can also disable USB autosuspend.
- **Stable port name:** use `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_…`
  instead of `/dev/ttyUSB0`, so the name doesn't change after a reboot or
  re-plug.

## Quick start

```sh
sudo apt install python3-serial          # or: pip install pyserial
python3 iss_probe.py selftest
python3 iss_probe.py listen --port /dev/ttyUSB0 --baud 4800
```

Example output:

```
15:07:56.422  80 03 2C 21 CB 00 39 D6  type=temperature  ... wind_mph=3  wind_dir_deg=62  temp_f=54.1  temp_c=12.3
15:08:24.595  A0 02 2C 13 3B 00 1E 8B  type=humidity  ... humidity_pct=78.7
15:08:14.332  90 02 2C 05 03 32 5A E9  type=wind_gust  ... gust_mph=5
```

If nothing decodes, run `python3 iss_probe.py scan` and then `raw` at the
baud rate that shows regular bursts.

## WeeWX

Installation steps are in the docstring at the top of each file:

- **Driver:** copy `davis_cabled.py` to the WeeWX `user` directory, set
  `station_type = DavisCabledISS`, and add a `[DavisCabledISS]` section with
  the port. You can test it without WeeWX running:
  `python3 davis_cabled.py --port /dev/ttyUSB0`
- **Telegram:** create a bot with @BotFather, copy `telegram_wx.py` to the
  `user` directory, add `user.telegram_wx.TelegramWX` to `report_services`,
  and add a `[TelegramWX]` section with `bot_token` and `chat_id`. Send a
  test message with `--test`. Keep `weewx.conf` readable only by WeeWX,
  because the token is a secret.

## Status

Verified on hardware: the serial settings, packet framing and CRC.

Not yet checked against a console: the scaling of every field. Temperature,
humidity, wind and gust give plausible values. UV, solar, rain counts and
rain rate are untested. All fields use the published formulas for the wireless ISS
(DeKay / DavisRFM69). Corrections from anyone with a console to compare
against are welcome.

## Credits

The packet layout follows the community reverse-engineering of the wireless
Davis ISS protocol (DeKay's work and the DavisRFM69 project).

## License

[MIT](LICENSE). Not affiliated with or endorsed by Davis Instruments or FTDI.
