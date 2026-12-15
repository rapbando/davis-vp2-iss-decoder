#!/usr/bin/env python3
"""
telegram_wx.py - WeeWX service that mirrors the ISS data to a Telegram chat.

  * /meteo in the chat (also /weather, /wx) -> current readings
  * threshold alerts: strong gust, rain starting, frost, high UV

It uses its own bot (create one with @BotFather) and must be the
only program reading that bot's incoming messages (getUpdates).
Only chats listed in chat_id are answered (a command is answered in the chat
it came from); alerts go to every listed chat. Messages from other chats are
ignored and their chat id is logged, which is how to find a group's id.
Open the bot in Telegram and press Start once, or it cannot message you.

Install (WeeWX 5, deb):
  1. sudo cp telegram_wx.py /etc/weewx/bin/user/
  2. In /etc/weewx/weewx.conf add the service at the end of report_services:
       [Engine]
           [[Services]]
               report_services = weewx.engine.StdPrint, weewx.engine.StdReport, user.telegram_wx.TelegramWX
     and add the section:
       [TelegramWX]
           bot_token = 123456:ABC...        # from @BotFather
           chat_id = 123456789              # your chat with the bot; for a group too:
                                            #   chat_id = 123456789, -1001234567890
           station_name = Davis VP2
           # alert thresholds; leave a value empty to turn that alert off
           gust_kmh = 50                    # 10-minute max gust at or above this
           rain_dry_hours = 3               # rain alert when it starts after this many dry hours
           frost_c = 0.5                    # temperature at or below this
           uv_high = 6                      # UV index at or above this
           cooldown_min = 60                # least time between two alerts of one kind
  3. sudo chmod 640 /etc/weewx/weewx.conf && sudo chgrp weewx /etc/weewx/weewx.conf   (the token is a secret)
  4. sudo systemctl restart weewx
Test the bot settings without WeeWX running:
  sudo PYTHONPATH=/usr/share/weewx python3 /etc/weewx/bin/user/telegram_wx.py --test
"""

import collections
import json
import logging
import queue
import threading
import time
import urllib.request

log = logging.getLogger(__name__)

VERSION = "0.1"
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
GUST_WINDOW_S = 600
STALE_S = 120
KEEP = ("outTemp", "outHumidity", "dewpoint", "windSpeed", "windDir",
        "windGust", "rainRate", "UV", "radiation")


def _opt_float(conf, key, default):
    v = conf.get(key, default)
    if v is None or str(v).strip().lower() in ("", "none", "off"):
        return None
    return float(v)


def compass(deg):
    return None if deg is None else COMPASS[int((deg % 360) / 22.5 + 0.5) % 16]


def fmt(v, nd=1, unit=""):
    return "n/a" if v is None else ("%.*f%s" % (nd, v, unit))


class TelegramAPI(object):
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot%s/" % token

    def call(self, method, params, timeout=15):
        req = urllib.request.Request(self.base + method,
                                     data=json.dumps(params).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))


class Level(object):
    """An alert that fires once when `on` becomes true and re-arms when `off` is true."""

    def __init__(self, on, off, cooldown_s):
        self.on, self.off, self.cooldown_s = on, off, cooldown_s
        self.active = False
        self.last = -1e12

    def update(self, value, now):
        if value is None:
            return False
        if self.active:
            if self.off(value):
                self.active = False
            return False
        if self.on(value) and now - self.last >= self.cooldown_s:
            self.active, self.last = True, now
            return True
        return False


class WeatherState(object):
    """Latest readings and today's totals in METRICWX units (C, m/s, mm). No WeeWX imports."""

    def __init__(self, conf, station_name="Weather station"):
        self.station = station_name
        self.lock = threading.Lock()
        self.cur, self.cur_ts = {}, None
        self.day = None
        self.rain_day, self.tmin, self.tmax = 0.0, None, None
        self.gusts = collections.deque()
        self.last_rain_ts = None

        cooldown = (_opt_float(conf, "cooldown_min", 60) or 0) * 60
        self.gust_kmh = _opt_float(conf, "gust_kmh", 50)
        self.rain_dry_s = None
        dry = _opt_float(conf, "rain_dry_hours", 3)
        if dry is not None:
            self.rain_dry_s = dry * 3600
        self.frost_c = _opt_float(conf, "frost_c", 0.5)
        self.uv_high = _opt_float(conf, "uv_high", 6)
        g, f, u = self.gust_kmh, self.frost_c, self.uv_high
        self.levels = {}
        if g is not None:
            self.levels["gust"] = Level(lambda v: v >= g, lambda v: v < 0.8 * g, cooldown)
        if f is not None:
            self.levels["frost"] = Level(lambda v: v <= f, lambda v: v >= f + 1.0, cooldown)
        if u is not None:
            self.levels["uv"] = Level(lambda v: v >= u, lambda v: v < u - 1.0, cooldown)

    # ---- updates -------------------------------------------------------
    def seed_today(self, ts, rain_mm, tmin, tmax, last_rain_ts):
        self.day = time.localtime(ts)[:3]
        self.rain_day = rain_mm or 0.0
        self.tmin, self.tmax, self.last_rain_ts = tmin, tmax, last_rain_ts

    def update(self, p):
        """p: one LOOP packet already in METRICWX units. Returns alert texts."""
        ts = p.get("dateTime") or time.time()
        alerts = []
        with self.lock:
            day = time.localtime(ts)[:3]
            if day != self.day:
                self.day, self.rain_day, self.tmin, self.tmax = day, 0.0, None, None
            for k in KEEP:
                if p.get(k) is not None:
                    self.cur[k] = p[k]
            if "windSpeed" in p and p["windSpeed"] == 0:
                self.cur["windDir"] = None
            self.cur_ts = ts

            t = p.get("outTemp")
            if t is not None:
                self.tmin = t if self.tmin is None else min(self.tmin, t)
                self.tmax = t if self.tmax is None else max(self.tmax, t)

            w = max(v for v in (p.get("windSpeed"), p.get("windGust"), -1) if v is not None)
            if w >= 0:
                self.gusts.append((ts, w * 3.6))
            while self.gusts and self.gusts[0][0] < ts - GUST_WINDOW_S:
                self.gusts.popleft()
            g10 = max(v for _, v in self.gusts) if self.gusts else None

            rain = p.get("rain")
            if rain:
                self.rain_day += rain
                if self.rain_dry_s is not None and (
                        self.last_rain_ts is None or ts - self.last_rain_ts >= self.rain_dry_s):
                    alerts.append("🌧️ Rain started (%s)\nToday %s mm, rate %s mm/h"
                                  % (self.station, fmt(self.rain_day),
                                     fmt(self.cur.get("rainRate"))))
                self.last_rain_ts = ts

            lv = self.levels
            if "gust" in lv and lv["gust"].update(g10, ts):
                alerts.append("💨 Strong wind gust: %s km/h (%s)\nWind now %s km/h %s"
                              % (fmt(g10, 0), self.station,
                                 fmt(self._kmh("windSpeed"), 0), compass(self.cur.get("windDir")) or ""))
            if "frost" in lv and lv["frost"].update(t, ts):
                alerts.append("🥶 Frost: %s °C (%s)" % (fmt(t), self.station))
            if "uv" in lv and lv["uv"].update(p.get("UV"), ts):
                alerts.append("☀️ High UV index: %s (%s)" % (fmt(p.get("UV")), self.station))
        return alerts

    def _kmh(self, key):
        v = self.cur.get(key)
        return None if v is None else v * 3.6

    # ---- report --------------------------------------------------------
    def report(self, now=None):
        now = now or time.time()
        with self.lock:
            if self.cur_ts is None:
                return "No readings from the ISS yet (%s)." % self.station
            c = self.cur
            g10 = max(v for _, v in self.gusts) if self.gusts else None
            d = compass(c.get("windDir"))
            lines = [
                "🌤️ %s, %s" % (self.station, time.strftime("%d/%m %H:%M", time.localtime(self.cur_ts))),
                "Temp %s °C (today %s / %s)" % (fmt(c.get("outTemp")), fmt(self.tmin), fmt(self.tmax)),
                "Humidity %s %%, dew point %s °C" % (fmt(c.get("outHumidity"), 0), fmt(c.get("dewpoint"))),
                "Wind %s km/h%s, gust %s km/h (10 min)" % (fmt(self._kmh("windSpeed"), 0),
                                                         " " + d if d else "", fmt(g10, 0)),
                "Rain today %s mm, rate %s mm/h" % (fmt(self.rain_day), fmt(c.get("rainRate"))),
                "UV %s, solar %s" % (fmt(c.get("UV")), fmt(c.get("radiation"), 0, " W/m²")),
            ]
            age = now - self.cur_ts
            if age > STALE_S:
                lines.append("⚠️ Last reading %d min ago" % (age // 60))
        return "\n".join(lines)


HELP = ("Commands:\n/meteo - current weather from the ISS\n"
        "Alerts are sent automatically for strong gusts, rain starting, frost and high UV.")


class TelegramLink(object):
    """Background threads: one long-polls for commands, one sends the outbox."""

    def __init__(self, token, chat_ids, state):
        self.api, self.chat_ids, self.state = TelegramAPI(token), chat_ids, state
        self.outbox = queue.Queue()
        self.running = True
        for target in (self._poll, self._send_loop):
            threading.Thread(target=target, daemon=True).start()

    def send(self, text):
        """Send to every configured chat (alerts)."""
        for chat in self.chat_ids:
            self.outbox.put((chat, text))

    def reply(self, chat, text):
        self.outbox.put((chat, text))

    def stop(self):
        self.running = False

    def _send_loop(self):
        while self.running:
            chat, text = self.outbox.get()
            for attempt in range(3):
                try:
                    r = self.api.call("sendMessage", {"chat_id": chat, "text": text,
                                                      "disable_web_page_preview": True})
                    if r.get("ok"):
                        break
                    log.warning("telegram send refused: %s", r.get("description"))
                except Exception as e:
                    log.warning("telegram send failed: %s", e)
                time.sleep(5 * (attempt + 1))

    def _poll(self):
        offset, backoff = None, 5
        try:   # skip messages that were waiting before we started
            r = self.api.call("getUpdates", {"offset": -1, "timeout": 0})
            if r.get("result"):
                offset = r["result"][-1]["update_id"] + 1
        except Exception as e:
            log.warning("telegram getUpdates failed: %s", e)
        while self.running:
            try:
                params = {"timeout": 25, "allowed_updates": ["message"]}
                if offset is not None:
                    params["offset"] = offset
                r = self.api.call("getUpdates", params, timeout=35)
                backoff = 5
                for u in r.get("result", []):
                    offset = u["update_id"] + 1
                    self._handle(u.get("message") or {})
            except Exception as e:
                log.warning("telegram getUpdates failed: %s (retry in %ds)", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)

    def _handle(self, m):
        c = m.get("chat") or {}
        chat = str(c.get("id"))
        if chat not in self.chat_ids:
            if m.get("text"):
                log.info("telegram_wx: ignored message from chat %s (%s %r); add it to chat_id to allow it",
                         chat, c.get("type"), c.get("title") or c.get("username"))
            return
        words = (m.get("text") or "").strip().split()
        cmd = words[0].split("@")[0].lower() if words else ""
        if cmd in ("/meteo", "/weather", "/wx"):
            self.reply(chat, self.state.report())
        elif cmd in ("/start", "/help"):
            self.reply(chat, HELP)


def chat_list(value):
    """chat_id from weewx.conf: one id, or a comma-separated list (configobj gives a list)."""
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value or "").split(",")
    return [str(i).strip() for i in items if str(i).strip()]


# --------------------------------------------------------------------------
# WeeWX service (imports WeeWX only here, so the logic above runs without it)
# --------------------------------------------------------------------------
try:
    import weewx
    import weewx.units
    import weewx.xtypes
    from weewx.engine import StdService
    from weeutil.weeutil import TimeSpan, startOfDay
except ImportError:   # running the self-test / --test without WeeWX
    weewx = None
    StdService = object


class TelegramWX(StdService):

    def __init__(self, engine, config_dict):
        super(TelegramWX, self).__init__(engine, config_dict)
        conf = config_dict.get("TelegramWX", {})
        token, chat_ids = conf.get("bot_token"), chat_list(conf.get("chat_id"))
        if not token or not chat_ids:
            log.error("telegram_wx: set bot_token and chat_id in [TelegramWX]; service disabled")
            return
        name = conf.get("station_name") or config_dict.get("Station", {}).get("location", "Weather station")
        self.state = WeatherState(conf, name)
        self._seed(conf.get("data_binding", "wx_binding"))
        self.link = TelegramLink(token, chat_ids, self.state)
        self.bind(weewx.NEW_LOOP_PACKET, self.new_loop_packet)
        log.info("telegram_wx %s: /meteo and alerts on, gust %s km/h, frost %s C, UV %s",
                 VERSION, self.state.gust_kmh, self.state.frost_c, self.state.uv_high)

    def _seed(self, binding):
        """Today's rain and temperature range from the database, so a restart does not reset them."""
        now = time.time()
        try:
            dbm = self.engine.db_binder.get_manager(data_binding=binding, initialize=True)
            span = TimeSpan(startOfDay(now), now)

            def agg(obs, kind, unit):
                vt = weewx.xtypes.get_aggregate(obs, span, kind, dbm)
                return weewx.units.convert(vt, unit)[0] if vt[0] is not None else None

            last_rain = None
            if self.state.rain_dry_s is not None:
                row = dbm.getSql("SELECT MAX(dateTime) FROM %s WHERE rain > 0 AND dateTime > ?"
                                 % dbm.table_name, (now - self.state.rain_dry_s,))
                last_rain = row[0] if row else None
            self.state.seed_today(now, agg("rain", "sum", "mm"),
                                  agg("outTemp", "min", "degree_C"),
                                  agg("outTemp", "max", "degree_C"), last_rain)
        except Exception as e:
            log.warning("telegram_wx: could not read today's data from the database: %s", e)
            self.state.seed_today(now, 0.0, None, None, None)

    def new_loop_packet(self, event):
        try:
            p = weewx.units.to_METRICWX(event.packet)
            for text in self.state.update(p):
                log.info("telegram_wx alert: %s", text.replace("\n", " | "))
                self.link.send(text)
        except Exception as e:
            log.error("telegram_wx: packet skipped: %s", e)

    def shutDown(self):
        if hasattr(self, "link"):
            self.link.stop()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="send one test message with the [TelegramWX] settings")
    ap.add_argument("--test", action="store_true", required=True)
    ap.add_argument("--conf", default="/etc/weewx/weewx.conf")
    a = ap.parse_args()
    import configobj
    c = configobj.ConfigObj(a.conf, encoding="utf-8")["TelegramWX"]
    api = TelegramAPI(c["bot_token"])
    for chat in chat_list(c.get("chat_id")):
        r = api.call("sendMessage", {
            "chat_id": chat,
            "text": "telegram_wx test from %s. Send /meteo for the current weather." % c.get("station_name", "WeeWX")})
        print("chat %s: %s" % (chat, "test message sent" if r.get("ok") else "failed: %s" % r))
