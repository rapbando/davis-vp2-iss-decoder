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

- A Davis Vantage Pro2 **cabled** ISS (e.g. 6152C / 6162C).
- An FTDI **USB-RS485-WE** cable, or any RS-485 receiver that shows up as a
  serial port.

Wiring (FTDI cable to the ISS cable):

| FTDI wire      | Goes to                                          |
|----------------|--------------------------------------------------|
| red (+5 V)     | 1N5817 diode, then ISS + (yellow or black; **measure first**) |
| black (GND)    | ISS −                                            |
| orange (A)     | Davis red                                        |
| yellow (B)     | Davis green                                      |
| brown / green  | not connected (120 Ω terminator, only if needed) |

The ISS is powered from the FTDI +5 V, which turns off when USB suspends.
Keep the port open: the driver and `listen` both do.

> ⚠️ Check the polarity of the ISS supply with a meter before connecting
> power. Wiring it wrong can damage the ISS.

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
