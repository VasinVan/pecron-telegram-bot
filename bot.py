import argparse
import io
import json
import logging
import math
import os
import random
import sqlite3
import time
import urllib.request
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError
from branding import STATION_NAME
from ac_recovery import ACRecovery
from battery_monitor import BatteryHistory, reading_text, telemetry as battery_telemetry
from energy_time import telemetry as energy_telemetry, describe as energy_description
from energy_time import backup_description
from interesting_facts import FACTS

ACCESS_DURATIONS = {3600: "1 час", 86400: "1 день", 7*86400: "7 дней",
                    30*86400: "30 дней", 0: "Бессрочно"}
LOW_BATTERY_THRESHOLDS = (15, 10, 5, 2, 1)
POWER_PRESENT = "Свет есть"
POWER_ABSENT = "Света нет, используется станция"
POWER_UNKNOWN = "Статус сети неизвестен"
POWER_WAIT_CHARGE = "Ожидаю полный заряд для включения оповещений"
POWER_ALERTS_OFF = "Оповещения о свете пока отключены"
POWER_WAIT_SAMPLE = "Ожидаю первый замер"
POWER_STATUS_TITLES = {
    "present": POWER_PRESENT,
    "absent": POWER_ABSENT,
    "unknown": POWER_UNKNOWN,
    "wait_charge": POWER_WAIT_CHARGE,
    "alerts_off": POWER_ALERTS_OFF,
    "wait_sample": POWER_WAIT_SAMPLE,
}
POWER_STATUS_KEYS = {title: key for key, title in POWER_STATUS_TITLES.items()}
LINK_REASONS = {
    "offline": "Pecron сообщает, что станция офлайн.",
    "network": "Сетевой запрос к Pecron не прошёл.",
    "empty": "Облако вернуло пустые показания.",
    "api": "Облако Pecron отклонило запрос.",
    "http": "Сервер Pecron вернул ошибку HTTP.",
}

EVENT_LABELS = {
    "power_lost": "Свет отключили",
    "power_restored": "Свет дали",
    "telemetry_lost": f"Нет свежих данных · {STATION_NAME}",
    "telemetry_restored": f"Связь восстановлена · {STATION_NAME}",
    "monitoring_enabled": "Оповещения об электроснабжении включены",
    "ac_restore_command": "Попытка автоматического включения AC",
    "ac_restore_done": "Включение AC подтверждено",
    "ac_restore_failed": "Автовосстановление AC не подтверждено",
    "expansion_lost": "Станция перестала видеть доп. АКБ",
    "expansion_restored": "Станция снова видит доп. АКБ",
    **{f"battery_low_{level}": f"Низкий заряд: {level}% или менее"
       for level in LOW_BATTERY_THRESHOLDS},
}


def flag(value):
    if isinstance(value, (bool, int, str)):
        return {"true": True, "1": True, "on": True, "false": False, "0": False,
                "off": False}.get(str(value).strip().lower())
    return None


def number(value):
    try:
        parsed = float(value)
        return round(parsed, 1) if math.isfinite(parsed) else None
    except (TypeError, ValueError, OverflowError):
        return None


def snapshot(data):
    ac_input, ac_output, dc_input, dc_output = (
        data.get(key) if isinstance(data.get(key), dict) else {}
        for key in ("ac_data_input_hm", "ac_data_output_hm", "dc_data_input_hm", "dc_data_output_hm")
    )
    load = number(data.get("total_output_power"))
    ac_watts = number(ac_output.get("ac_output_power"))
    dc_watts = number(dc_output.get("dc_output_power"))
    if load in (None, 0) and ac_watts is not None and dc_watts is not None:
        load = round(ac_watts + dc_watts, 1)
    input_watts = number(ac_input.get("ac_power"))
    if input_watts is None:
        input_watts = number(ac_input.get("ac_input_power"))
    battery = number(data.get("battery_percentage"))
    result = {
        "ups": flag(data.get("ups_status_hm")),
        "ac": flag(data.get("ac_switch_hm")),
        "battery": battery if battery is not None and 0 <= battery <= 100 else None,
        "load": load,
        "input": input_watts,
        "dc_input": number(dc_input.get("dc_input_power")),
        "ac_voltage": number(ac_output.get("ac_output_voltage")),
    }
    result.update(energy_telemetry(data, result))
    packs, expansion = battery_telemetry(data, flag(data.get("add_bat_status_hm")))
    if packs:
        result["battery_packs"] = packs
    addons = [pack for slot, pack in packs.items() if slot != "main"]
    if len(addons) == 1:
        result["expansion_percent"] = addons[0]["percent"]
    if expansion is not None:
        result["expansion_connected"] = expansion
    return result


class Pecron:
    def __init__(self, config):
        self.config = config
        self.session = {}
        self.preferred_domain = None
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if config.get("direct_reads", True) else None

    def request(self, url, token, stage):
        req = urllib.request.Request(url, headers={"Authorization": token})
        try:
            return self.read_response(req, stage, self.opener.open if self.opener else urllib.request.urlopen)
        except PecronError as error:
            if not self.opener or error.kind != "network":
                raise
            logging.info("Pecron: %s, повтор через прокси", error)
            return self.read_response(req, stage, urllib.request.urlopen)

    @staticmethod
    def read_response(req, stage, open_url):
        try:
            with open_url(req, timeout=8) as response:
                body = json.load(response)
        except HTTPError as error:
            raise PecronError(stage, "http", error.code) from None
        except (OSError, URLError) as error:
            reason = getattr(error, "reason", error)
            raise PecronError(stage, "network", type(reason).__name__) from None
        except ValueError:
            raise PecronError(stage, "invalid_response") from None
        if not isinstance(body, dict) or body.get("code") != 200:
            code = body.get("code") if isinstance(body, dict) else None
            raise PecronError(stage, "api", code if type(code) is int else None)
        data = body.get("data")
        if not isinstance(data, dict):
            raise PecronError(stage, "invalid_response")
        return data

    def online(self, token, region):
        # The upstream getDeviceOnlineStatus endpoint returns HTTP 404 on this
        # account. userDeviceList exposes the actual onlineStatus used by the app.
        page = 1
        while page <= 20:
            url = region["base_url"] + f"/v2/binding/enduserapi/userDeviceList?pageNum={page}&pageSize=100"
            data = self.request(url, token, "online")
            for device in data.get("list", []):
                if (device.get("productKey") == self.config["product_key"] and
                        device.get("deviceKey", "").upper() == self.config["device_key"].upper()):
                    return flag(device.get("onlineStatus"))
            if page >= int(data.get("pages", 1)):
                return None
            page += 1
        return None

    def authenticate(self, region):
        from cloud_api import _do_login, _DOMAIN_RETRY_CODES
        domains = [region]
        if region.get("user_domain_fallback") and region.get("user_domain_secret_fallback"):
            domains.append(dict(region, user_domain=region["user_domain_fallback"],
                                user_domain_secret=region["user_domain_secret_fallback"]))
        domains.sort(key=lambda entry: entry["user_domain"] != self.preferred_domain)
        for index, domain in enumerate(domains):
            try:
                self.session = _do_login(self.config["email"], self.config["password"], domain)
            except RuntimeError as error:
                match = re.search(r"Login failed \(code (\d+)\)", str(error))
                code = int(match[1]) if match else None
                if index + 1 < len(domains) and code in _DOMAIN_RETRY_CODES:
                    continue
                raise PecronError("login", "api", code) from None
            except HTTPError as error:
                raise PecronError("login", "http", error.code) from None
            except OSError as error:
                raise PecronError("login", "network", type(getattr(error, "reason", error)).__name__) from None
            except (ValueError, KeyError, IndexError):
                raise PecronError("login", "invalid_response") from None
            self.preferred_domain = domain["user_domain"]
            return

    def read(self):
        from constants import REGIONS

        cfg = self.config
        region = REGIONS[cfg["region"]]
        if self.session.get("expires_at", 0) <= time.time() + 60:
            self.authenticate(region)
        token = self.session["token"]
        try:
            online = self.online(token, region)
            if online is not True:
                raise PecronError("online", "offline" if online is False else "unknown_device")
            query = urlencode({"pk": cfg["product_key"], "dk": cfg["device_key"]})
            url = region["base_url"] + "/v2/binding/enduserapi/getDeviceBusinessAttributes?" + query
            data = self.request(url, token, "telemetry")
        except PecronError as error:
            if error.detail in {401, 403}:
                self.session = {}
            raise
        properties = {}
        for item in data.get("customizeTslInfo") or []:
            if not isinstance(item, dict) or not item.get("resourceCode"):
                continue
            code = item["resourceCode"]
            value = item.get("resourceValce", item.get("resourceValue"))
            if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                try:
                    value = json.loads(value)
                except ValueError:
                    continue
            properties[code] = value
        result = snapshot(properties)
        if all(result[key] is None for key in ("ups", "ac", "battery", "load", "input")):
            raise PecronError("telemetry", "empty")
        return result

    def enable_ac(self):
        from cloud_api import set_device_property_rest
        from constants import REGIONS
        if not self.session.get("token"):
            raise ValueError("Нет подтверждённой облачной сессии")
        cfg = self.config
        return set_device_property_rest(self.session["token"], REGIONS[cfg["region"]],
                                        cfg["product_key"], cfg["device_key"],
                                        {"ac_switch_hm": True})


class PecronError(ValueError):
    def __init__(self, stage, kind, detail=None):
        self.kind = kind
        self.detail = detail
        super().__init__(f"{stage}/{kind}" + (f"/{detail}" if detail is not None else ""))


class Journal:
    def __init__(self, path, timezone, alerts, auto_enable=False, *, backup_capacity_wh=None,
                 backup_base_capacity_wh=None, backup_idle_draw_w=None, station_id="default",
                 poll_seconds=150):
        self.db = sqlite3.connect(path)
        self.zone = ZoneInfo(timezone)
        self.alerts = alerts
        self.auto_enable = auto_enable
        self.backup_capacity_wh = backup_capacity_wh
        self.backup_base_capacity_wh = backup_base_capacity_wh
        self.backup_idle_draw_w = backup_idle_draw_w
        self.batteries = BatteryHistory(self.db, station_id, poll_seconds, backup_base_capacity_wh,
                                        backup_capacity_wh)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL,
                battery REAL, load REAL, duration INTEGER, pending INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_pending ON events(pending, id);
            CREATE TABLE IF NOT EXISTS samples (
                at INTEGER PRIMARY KEY, battery REAL, input REAL, load REAL
            );
            CREATE TABLE IF NOT EXISTS sample_supply (
                at INTEGER PRIMARY KEY, mode TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(events)")}
        for column, kind in (("eta_mode", "TEXT"), ("eta_minutes", "REAL"), ("eta_at", "INTEGER"),
                             ("outage_start", "INTEGER"), ("outage_end", "INTEGER"),
                             ("outage_uncertain", "INTEGER"), ("link_failure", "TEXT"),
                             ("reserve_text", "TEXT")):
            if column not in columns:
                self.db.execute(f"ALTER TABLE events ADD COLUMN {column} {kind}")
        self.db.commit()
        # Recover a known start erased by older versions after a telemetry gap.
        if self.get("grid") is False and self.get("outage_since") is None:
            lost = self.db.execute("""
                SELECT at FROM events WHERE kind='power_lost'
                AND id>COALESCE((SELECT max(id) FROM events WHERE kind='power_restored'),0)
                ORDER BY id DESC LIMIT 1
            """).fetchone()
            if lost:
                with self.db:
                    self.put("outage_since", lost[0])
                    self.put("outage_observation_gap", True)
        self.alerts = alerts or (auto_enable and self.get("full_charge_verified", False))

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    def event(self, kind, now, sample=None, duration=None, outage=None, *, notify=True):
        sample = sample or {}
        eta_sample = sample
        eta_at = now
        if "eta_mode" not in sample:
            latest = self.get("latest")
            if latest:
                eta_at, eta_sample = latest
        if outage is None and kind == "ac_restore_done":
            closed = self.get("last_outage_summary")
            if closed and 0 <= now-closed.get("closed_at", 0) <= 300:
                outage = closed
        outage = outage or {}
        reserve = self.reserve_for(sample) if kind != "telemetry_lost" else None
        self.db.execute("""
            INSERT INTO events (at, kind, battery, load, duration, pending,eta_mode,eta_minutes,eta_at,
                                outage_start,outage_end,outage_uncertain,link_failure,reserve_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (now, kind, sample.get("battery"), sample.get("load"), duration, int(notify),
              eta_sample.get("eta_mode"), eta_sample.get("eta_minutes"), eta_at,
              outage.get("start"), outage.get("end"), int(bool(outage.get("uncertain"))),
              self.get("link_failure") if kind == "telemetry_lost" else None, reserve))

    def note_city_supply(self, now, sample):
        if self.get("grid") is not False:
            return
        if sample.get("ac") is True and sample.get("ups") is True:
            return
        ac_input = number(sample.get("input"))
        if ac_input is None:
            self.put("outage_city_candidate", None)
            return
        if ac_input < 20:
            self.put("outage_city_candidate", None)
            self.put("outage_city_confirmed", None)
            return
        candidate = self.get("outage_city_candidate")
        if not candidate or not 0 <= now-candidate["last"] <= 450:
            candidate = {"first": now, "last": now, "count": 1}
        elif now-candidate["last"] >= 120:
            candidate["last"] = now
            candidate["count"] += 1
        self.put("outage_city_candidate", candidate)
        if candidate["count"] >= 2:
            self.put("outage_city_confirmed", candidate["first"])

    def clear_city_supply(self):
        self.put("outage_city_candidate", None)
        self.put("outage_city_confirmed", None)

    @staticmethod
    def elapsed_text(seconds):
        days, rest = divmod(max(0, int(seconds)), 86400)
        hours, rest = divmod(rest, 3600)
        minutes, seconds = divmod(rest, 60)
        return (f"{days} дн " if days else "")+f"{hours} ч {minutes} мин {seconds} с"

    def outage_text(self, outage):
        start, end = outage.get("start"), outage.get("end")
        lines = ["🔴 Отключение зафиксировано: "+(self.label_time(start) if start is not None else "начало не зафиксировано"),
                 "🟢 Городская сеть обнаружена: "+(self.label_time(end) if end is not None else "ещё не подтверждена")]
        if start is not None and end is not None:
            label = "Зафиксированное время без сети" if outage.get("uncertain") else "Света не было"
            lines.append(f"⏱ {label}: "+self.elapsed_text(end-start))
        else:
            lines.append("⏱ Время без городской сети не определено.")
        if outage.get("uncertain"):
            lines.append("Был перерыв связи: фактическое возвращение сети могло произойти раньше.")
        return "\n".join(lines)

    def eta_enabled(self):
        return self.get("eta_enabled", True) is True

    def set_eta_enabled(self, enabled):
        with self.db:
            self.put("eta_enabled", bool(enabled))

    def reserve_for(self, sample):
        on_grid = sample.get("ups")
        if sample.get("ac") is not True or on_grid is None:
            return None
        if on_grid is False and self.backup_idle_draw_w is None:
            return None
        capacity = self.backup_capacity_wh
        if self.backup_base_capacity_wh is not None and sample.get("expansion_connected") is not True:
            capacity = self.backup_base_capacity_wh
        return backup_description(capacity, sample.get("battery"), sample.get("load"),
                                  idle_draw_w=self.backup_idle_draw_w, on_battery=on_grid is False)

    @staticmethod
    def estimate_lines(mode, minutes, reserve=None, *, stale=False):
        lines = []
        if reserve is None or mode == "full" or (mode == "charge" and minutes is not None):
            lines.append(energy_description(mode, minutes, stale))
        if reserve:
            lines.append(reserve)
        return lines

    def enrich_eta(self, now, sample):
        sample = dict(sample)
        if sample.get("eta_mode") is None:
            sample.update(energy_telemetry({}, sample))
        mode = sample.get("eta_mode")
        if mode in {"charge", "discharge"} and sample.get("eta_minutes") is None:
            old = self.db.execute("""
                SELECT at,battery FROM samples WHERE at>=? AND at<=? AND battery IS NOT NULL
                ORDER BY at LIMIT 1
            """, (now-1800, now-300)).fetchone()
            battery = number(sample.get("battery"))
            if old and battery is not None:
                delta = battery-old[1]
                if (mode == "charge" and delta >= 1) or (mode == "discharge" and delta <= -1):
                    remaining = 100-battery if mode == "charge" else battery
                    estimate = remaining*(now-old[0])/60/abs(delta)
                    if 0 < estimate <= 43200:
                        sample["eta_minutes"] = estimate
        return sample

    def low_battery_enabled(self):
        return self.get("low_battery_enabled", True) is True

    def set_low_battery_enabled(self, enabled):
        with self.db:
            self.put("low_battery_enabled", bool(enabled))
            if not enabled:
                self.db.execute("UPDATE events SET pending=0 WHERE kind LIKE 'battery_low_%' AND pending=1")

    def observe_low_battery(self, now, sample):
        battery = number(sample.get("battery"))
        if battery is None or not 0 <= battery <= 100:
            return
        if sample.get("ac") is not True:
            return
        if sample.get("ups") is True or battery >= 20:
            self.put("low_battery_seen", [])
            return
        if sample.get("ups") is not False or not self.low_battery_enabled():
            return
        seen = set(self.get("low_battery_seen", []))
        crossed = {level for level in LOW_BATTERY_THRESHOLDS if battery <= level}
        new = crossed-seen
        if new:
            # A large drop produces one current warning, not a burst of obsolete
            # messages. Higher thresholds are considered passed in this cycle.
            self.event(f"battery_low_{min(new)}", now, sample)
            self.put("low_battery_seen", sorted(seen | crossed))

    def observe_batteries(self, now, sample):
        prefix = f"batteries:{self.batteries.station}:"
        pending_key = prefix+"candidate"
        previous_key = prefix+"previous"
        connected = sample.get("expansion_connected") if sample is not None else None
        if sample is not None:
            self.batteries.observe(now, sample, self.get(previous_key))
        self.put(previous_key, [now, {"battery_packs": sample["battery_packs"]}]
                 if sample is not None and sample.get("battery_packs") else None)
        stable_key = prefix+"connected"
        stable = self.get(stable_key)
        if connected is None or connected == stable:
            self.put(pending_key, None)
            return
        candidate = self.get(pending_key)
        if candidate and candidate[0] == connected and 0 < now-candidate[1] <= self.batteries.max_gap:
            self.put(stable_key, connected)
            self.put(pending_key, None)
            if stable is not None:
                self.event("expansion_restored" if connected else "expansion_lost", now, sample, notify=False)
        else:
            self.put(pending_key, [connected, now])

    def observe(self, now, sample, failures_before_notice, *, failure=None):
        with self.db:
            self.observe_batteries(now, sample)
            if sample is None:
                self.put("full_charge_count", 0)
                failures = self.get("failures", 0) + 1
                self.put("failures", failures)
                offline = self.get("offline_checks", 0) + 1 if failure == "offline" else 0
                self.put("offline_checks", offline)
                self.put("link_failure", failure)
                if (failures >= failures_before_notice or offline >= 2) and not self.get("unreachable", False):
                    self.event("telemetry_lost", now)
                    self.put("unreachable", True)
                # Missing samples make the exact endpoints of a transition unknown.
                self.put("gap", True)
                if self.get("grid") is False:
                    self.put("outage_observation_gap", True)
                    self.put("outage_city_candidate", None)
                return

            sample = self.enrich_eta(now, sample)
            self.put("latest", [now, sample])
            self.db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?)",
                            (now, sample.get("battery"), sample.get("input"), sample.get("load")))
            voltage = sample.get("ac_voltage")
            if sample.get("ac") is False or voltage == 0:
                supply = "off"
            elif sample.get("ac") is True and sample.get("ups") is True:
                supply = "grid"
            elif (sample.get("ac") is True and sample.get("ups") is False
                  and ((sample.get("load") or 0) > 0 or
                       (self.backup_idle_draw_w is not None and voltage is not None and voltage > 0))
                  and (sample.get("eta_mode") == "discharge" or
                       (sample.get("input") == 0 and (sample.get("dc_input") or 0) <= 0))):
                supply = "battery" if voltage is not None else "battery_estimate"
            elif sample.get("ac") is True and sample.get("load") == 0:
                supply = "idle"
            else:
                supply = "unknown"
            self.db.execute("INSERT OR REPLACE INTO sample_supply VALUES (?,?)", (now, supply))
            self.db.execute("DELETE FROM samples WHERE at<?", (now-90*86400,))
            self.db.execute("DELETE FROM sample_supply WHERE at<?", (now-90*86400,))
            self.put("failures", 0)
            self.put("offline_checks", 0)
            self.put("link_failure", None)
            if self.get("unreachable", False):
                self.event("telemetry_restored", now, sample)
                self.put("unreachable", False)
            if not self.alerts:
                if self.auto_enable:
                    full = (sample.get("battery") == 100 and sample.get("ups") is True
                            and sample.get("ac") is True)
                    count = self.get("full_charge_count", 0)
                    last = self.get("full_charge_last_sample", 0)
                    if not full:
                        count = 0
                    elif now - last >= 120:
                        count = (count if now - last <= 450 else 0) + 1
                        self.put("full_charge_last_sample", now)
                    self.put("full_charge_count", count)
                    if count >= 3:
                        self.put("full_charge_verified", True)
                        self.put("full_charge_verified_at", now)
                        self.event("monitoring_enabled", now, sample)
                        self.alerts = True
            if not self.alerts:
                self.put("grid", None)
                self.put("outage_since", None)
                self.put("gap", False)
                return

            self.note_city_supply(now, sample)

            candidate = sample["ups"] if sample["ac"] is True else None
            if candidate is None:
                self.put("gap", True)
                if self.get("grid") is False:
                    self.put("outage_observation_gap", True)
                return

            previous = self.get("grid")
            gap = self.get("gap", False)
            if previous is None:
                self.put("outage_since", None)
            elif candidate is not previous:
                since = self.get("outage_since")
                if candidate:
                    end = self.get("outage_city_confirmed") or now
                    outage = {"start": since, "end": end, "closed_at": now,
                              "uncertain": bool(gap or self.get("outage_observation_gap", False))}
                    duration = max(0, end-since) if since is not None else None
                    self.put("last_outage_summary", outage)
                    self.event("power_restored", now, sample, duration, outage=outage)
                    self.put("outage_since", None)
                    self.put("outage_observation_gap", False)
                    self.clear_city_supply()
                else:
                    self.event("power_lost", now, sample)
                    self.put("outage_since", now)
                    self.put("outage_observation_gap", bool(gap))
                    self.clear_city_supply()
            self.put("grid", candidate)
            self.put("gap", False)
            self.observe_low_battery(now, sample)

    def label_time(self, stamp):
        return datetime.fromtimestamp(stamp, self.zone).strftime("%d.%m.%Y %H:%M:%S")

    def describe(self, row):
        _, stamp, kind, battery, load, duration = row
        titles = {
            "power_lost": "🔴 Электроснабжение отключено",
            "power_restored": "🟢 Электроснабжение восстановлено",
            "telemetry_lost": "⚪ Нет свежих показаний станции",
            "telemetry_restored": "🔵 Связь со станцией восстановлена",
            "monitoring_enabled": "🔔 Мониторинг электроснабжения включён",
            "ac_restore_command": "🔄 Попытка восстановления AC-выхода",
            "ac_restore_done": "✅ AC-выход восстановлен",
            "ac_restore_failed": "⚠️ Восстановление AC-выхода не подтверждено",
            "expansion_lost": "🔋 Станция перестала видеть доп. АКБ",
            "expansion_restored": "🔋 Станция снова видит доп. АКБ",
        }
        if kind.startswith("battery_low_"):
            percent = number(battery)
            wording = "Остался" if percent == 1 else "Осталось"
            title = (f"{'🚨' if percent <= 5 else '🪫'} {wording} {percent:g}%"
                     if percent is not None else "🪫 Низкий заряд аккумулятора")
        else:
            title = titles[kind]
        parts = [title, f"☢️ {STATION_NAME}",
                 f"🕒 {self.label_time(stamp)} · {self.zone.key}"]
        if kind.startswith("battery_low_"):
            parts.append("Станция работает от аккумулятора.\n"
                         "Запас энергии заканчивается — сократите нагрузку, если это возможно.")
        if kind == "ac_restore_command":
            parts.append("После разряда обнаружена зарядка от городской сети.\n"
                         "Бот пробует включить AC-выход. Результат проверю по следующим показаниям.")
        if kind == "ac_restore_done":
            parts.append("Включение AC-выхода и напряжение на нём подтверждены показаниями станции.")
        if kind == "ac_restore_failed":
            parts.append("Не удалось подтвердить восстановление AC-выхода.\n"
                         "Автоматические попытки остановлены. Проверьте станцию и её защиту.")
        if kind == "power_lost":
            parts.append("Станция перешла на питание от аккумулятора.")
        if kind == "power_restored":
            outage_row = self.db.execute(
                "SELECT outage_start,outage_end,outage_uncertain FROM events WHERE id=?", (row[0],)).fetchone()
            if outage_row and outage_row[1] is not None:
                parts.append(self.outage_text(dict(zip(("start", "end", "uncertain"), outage_row))))
            elif duration is not None:
                parts.append(self.outage_text({"start": stamp-duration, "end": stamp}))
            else:
                parts.append("⏱ Время без городской сети не определено: нет отметки начала отключения.")
        if kind == "ac_restore_done":
            outage_row = self.db.execute(
                "SELECT outage_start,outage_end,outage_uncertain FROM events WHERE id=?", (row[0],)).fetchone()
            if outage_row and outage_row[1] is not None:
                parts.append(self.outage_text(dict(zip(("start", "end", "uncertain"), outage_row))))
        if kind == "telemetry_lost":
            parts.append("Не удалось получить показания. Состояние электроснабжения неизвестно.")
            result = self.db.execute("SELECT link_failure FROM events WHERE id=?", (row[0],)).fetchone()
            if result and result[0] in LINK_REASONS:
                parts.append(LINK_REASONS[result[0]])
        if kind == "monitoring_enabled":
            parts.append("Полный заряд и питание от сети подтверждены тремя замерами.\n"
                         "Сообщу об отключении и восстановлении электричества.")
        if battery is not None and not kind.startswith("battery_low_"):
            parts.append(f"🔋 Заряд: {battery:g}%")
        if load is not None:
            parts.append(f"⚡ Нагрузка: {load:g} Вт")
        if self.eta_enabled():
            eta = self.db.execute("SELECT eta_mode,eta_minutes,eta_at,reserve_text FROM events WHERE id=?",
                                  (row[0],)).fetchone()
            mode, minutes, asof, reserve = eta if eta else (None, None, None, None)
            parts.extend(self.estimate_lines(mode, minutes, reserve, stale=kind == "telemetry_lost"))
            if kind == "telemetry_lost" and asof is not None:
                parts.append(f"Оценка по данным на {self.label_time(asof)}.")
        return "\n".join(parts)

    def status(self):
        latest = self.get("latest")
        if latest is None:
            return f"{POWER_WAIT_SAMPLE}\n☢️ {STATION_NAME}"
        stamp, sample = latest
        is_stale = self.get("failures", 0) > 0
        if not self.alerts:
            grid = POWER_WAIT_CHARGE if self.auto_enable else POWER_ALERTS_OFF
        elif is_stale or self.get("gap") or self.get("grid") is None:
            grid = POWER_UNKNOWN
        else:
            grid = POWER_PRESENT if self.get("grid") else POWER_ABSENT
        lines = [grid, "", f"☢️ {STATION_NAME}"]
        if grid == POWER_ABSENT:
            since = self.get("outage_since")
            if since is None:
                lines.append("Начало отключения не зафиксировано.")
            elif self.get("outage_observation_gap"):
                lines.append(f"Отключение зафиксировано {self.label_time(since)}")
            else:
                lines.append(f"Без света с {self.label_time(since)}")
        lines.append(f"Получено из облака: {self.label_time(stamp)}")
        if self.auto_enable and not self.alerts:
            lines.append(f"🔔 Проверка при 100%: {self.get('full_charge_count', 0)} из 3 замеров")
        if is_stale:
            lines.append("⚪ Свежие показания недоступны.")
        for key, name, unit in (("battery", "Заряд", "%"), ("input", "AC-вход", " Вт"),
                                ("load", "Нагрузка", " Вт")):
            if key == "input" and grid == POWER_ABSENT:
                continue
            value = sample.get(key)
            if key == "battery" and self.backup_base_capacity_wh is not None:
                lines.extend(self.battery_status_lines(sample))
                continue
            if value is not None:
                lines.append(f"{name}: {value:g}{unit}")
        if self.eta_enabled():
            mode, minutes = sample.get("eta_mode"), sample.get("eta_minutes")
            reserve = self.reserve_for(sample) if grid in {POWER_PRESENT, POWER_ABSENT} else None
            lines.extend(self.estimate_lines(mode, minutes, reserve, stale=is_stale))
        closed = self.get("last_outage_summary")
        if self.get("grid") is True and closed:
            lines.append("\nПоследнее отключение:\n"+self.outage_text(closed))
        return "\n".join(lines)

    def battery_status_lines(self, sample):
        packs = sample.get("battery_packs", {})
        is_f3000 = self.backup_base_capacity_wh == 3072 and self.backup_capacity_wh == 6912
        main_label = "F3000LFP" if is_f3000 else "встроенной АКБ"
        extra_label = "EP3800" if is_f3000 else "доп. АКБ"
        lines = [f"Заряд {main_label}: {reading_text(packs['main']) if 'main' in packs else 'нет данных'}"]
        addons = [(slot, pack) for slot, pack in packs.items() if slot != "main"]
        if addons:
            for slot, pack in addons:
                name = extra_label if len(addons) == 1 else f"доп. АКБ #{slot}"
                lines.append(f"Заряд {name}: {reading_text(pack)}")
        else:
            connected = sample.get("expansion_connected")
            detail = "станция не видит блок" if connected is False else "нет данных"
            lines.append(f"Заряд {extra_label}: {detail}")
        if sample.get("battery") is not None:
            lines.append(f"Общий заряд: {sample['battery']:g}%")
        return lines

    def history(self):
        rows = self.db.execute("""
            SELECT id, at, kind, battery, load, duration FROM events ORDER BY id DESC LIMIT 10
        """)
        messages = []
        for row in rows:
            text = self.describe(row)
            if len("\n\n".join(messages+[text])) > 3850:
                messages.append("… Полная история — в Excel.")
                break
            messages.append(text)
        return "\n\n".join(messages) or "Журнал пока пуст."

    def export(self):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = STATION_NAME
        sheet.append(("Дата и время", "Часовой пояс", "Событие", "Заряд, %",
                      "Нагрузка, Вт", "Длительность отключения, сек."))
        for stamp, kind, battery, load, duration in self.db.execute("""
            SELECT at, kind, battery, load, duration FROM events ORDER BY id
        """):
            sheet.append((datetime.fromtimestamp(stamp, self.zone).replace(tzinfo=None),
                          self.zone.key, EVENT_LABELS[kind], battery, load, duration))
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column, width in enumerate((23, 22, 40, 15, 18, 32), 1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for cell in sheet[1]:
            cell.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="17365D")
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        sheet.row_dimensions[1].height = 34
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.font = Font(name="Calibri", size=11)
                cell.alignment = Alignment(vertical="center")
                if cell.row % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor="EEF3F8")
            row[0].number_format = "dd.mm.yyyy hh:mm:ss"
            for cell in row[3:5]:
                cell.number_format = "0.0"
            row[5].number_format = "0"
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue()


class TelegramError(RuntimeError):
    def __init__(self, method, code):
        self.code = code
        super().__init__(f"Telegram {method}: {code}")


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


class Telegram:
    def __init__(self, token, chat_id, poll_seconds=150):
        self.poll_seconds = poll_seconds
        self.url = f"https://api.telegram.org/bot{token}/"
        self.chat_id = chat_id
        self._access = None
        self._denied = {}
        self.username = None
        self._facts = []

    def _take_fact(self, available):
        if not self._facts:
            self._facts = random.sample(FACTS, len(FACTS))
        for index in range(len(self._facts)-1, -1, -1):
            fact = f"Интересный факт:\n{self._facts[index]}"
            if utf16_length(fact) <= available:
                self._facts.pop(index)
                return fact
        return None

    def _with_fact(self, method, params):
        if method == "sendRichMessage":
            fact = {"type": "italic", "text": self._take_fact(4096)}
            rich = params["rich_message"]
            blocks = list(rich["blocks"])
            if blocks and blocks[-1]["type"] == "paragraph":
                previous = blocks[-1]
                blocks[-1] = {**previous, "text": [previous["text"], "\n\n", fact]}
            else:
                blocks.append({"type": "paragraph", "text": ["\u00a0\n", fact]})
            return {**params, "rich_message": {**rich, "blocks": blocks}}
        if method == "sendMessage":
            field, entities_field, limit = "text", "entities", 4096
        elif method in {"sendPhoto", "sendDocument"}:
            field, entities_field, limit = "caption", "caption_entities", 1024
        else:
            return params

        text = params.get(field, "")
        prefix = text + "\n\n" if text else ""
        offset = utf16_length(prefix)
        fact = self._take_fact(limit-offset)
        if fact is None:
            return params
        italic = {"type": "italic", "offset": offset, "length": utf16_length(fact)}
        entities = [*params.get(entities_field, []), italic]
        return {**params, field: prefix + fact, entities_field: entities}

    def call(self, method, params, document=None, *, filename=None):
        params = self._with_fact(method, params)
        if document is None:
            content_type, body = "application/json", json.dumps(params).encode()
        else:
            boundary = uuid.uuid4().hex
            content_type = f"multipart/form-data; boundary={boundary}"
            fields = dict(params)
            fields.setdefault("chat_id", self.chat_id)
            body = b""
            for key, value in fields.items():
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'
                         f'{value}\r\n').encode()
            if method == "sendPhoto":
                field, filename, mime = "photo", f"{STATION_NAME}.png", "image/png"
            elif filename is not None and filename.endswith(".pdf"):
                field, mime = "document", "application/pdf"
            else:
                field, filename = "document", f"{STATION_NAME}.xlsx"
                mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                     f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n').encode()
            body += document + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(self.url + method, data=body,
                                         headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=2 if method == "answerCallbackQuery" else 8) as response:
                result = json.load(response)
        except (OSError, ValueError) as error:
            # HTTP errors can include the URL, which contains the bot token.
            raise TelegramError(method, getattr(error, "code", type(error).__name__)) from None
        if not result.get("ok"):
            raise TelegramError(method, result.get("error_code", "ошибка"))
        return result["result"]

    def access(self, journal):
        from access import Access
        if self._access is None or self._access.db is not journal.db:
            self._access = Access(journal.db, self.chat_id)
        return self._access

    def send(self, text, chat_id=None, markup=None, *, bold=None, power_heading=False,
             power_emoji=None, silent=False):
        target = self.chat_id if chat_id is None else chat_id
        keyboard = [["📊 Состояние", "📒 Журнал"], ["📈 Статистика", "📥 Экспорт Excel"]]
        keyboard.append(["⚙️ Админка"] if target == self.chat_id else ["🔔 Уведомления"])
        params = {"chat_id": target, "text": text,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": markup if markup is not None else {
                "keyboard": keyboard, "resize_keyboard": True, "is_persistent": True}}
        if silent:
            params["disable_notification"] = True
        if bold:
            start, end = bold
            # Telegram message entities count UTF-16 code units, including emoji.
            params["entities"] = [{"type": "bold",
                                   "offset": utf16_length(text[:start]),
                                   "length": utf16_length(text[start:end])}]
        heading, _, body = text.partition("\n")
        if not power_heading:
            return self.call("sendMessage", params)
        heading_text = heading
        if power_emoji:
            emoji, emoji_id = power_emoji
            heading_text = [{"type": "custom_emoji", "custom_emoji_id": emoji_id,
                             "alternative_text": emoji}, " " + heading]
        blocks = [{"type": "heading", "size": 1, "text": heading_text}]
        if body.strip():
            blocks.append({"type": "paragraph", "text": body.lstrip("\n")})
        try:
            return self.call("sendRichMessage", {
                "chat_id": target, "rich_message": {"blocks": blocks},
                "reply_markup": params["reply_markup"], "disable_notification": silent,
            })
        except TelegramError as error:
            if error.code not in {400, 404}:
                raise
            logging.info("Telegram отклонил формат заголовка статуса: %s", error)
            return self.call("sendMessage", params)

    def send_power_status(self, journal, text, target):
        heading = text.split("\n", 1)[0]
        key = POWER_STATUS_KEYS[heading]
        emoji = journal.get(f"power_{key}_emoji")
        return self.send(text, target, bold=(0, len(heading)),
                         power_heading=bool(emoji) or key in {"present", "absent"},
                         power_emoji=emoji)

    def admin_menu(self):
        self.send("⚙️ Управление доступом и оповещениями\n\nВы — владелец бота. Приглашённые получают "
                  "просмотр, Excel, графики и уведомления.\n"
                  "Ссылка одноразовая и действует 24 часа. Срок доступа выбирается отдельно "
                  "и начинается после принятия приглашения.",
                  markup={"inline_keyboard": [
                      [{"text": "🔗 Создать приглашение", "callback_data": "admin:invite"}],
                      [{"text": "👥 Пользователи", "callback_data": "admin:members:0"}],
                      [{"text": "🪫 Низкий заряд", "callback_data": "admin:battery"}],
                      [{"text": "🔌 Автовосстановление AC", "callback_data": "admin:recovery"}],
                      [{"text": "⏳ Оценка времени", "callback_data": "admin:eta"}],
                      [{"text": "Эмодзи статусов", "callback_data": "admin:status_emoji"}],
                      [{"text": "🗑 Отменить неиспользованные ссылки", "callback_data": "admin:cancel"}]]})

    def status_emoji_menu(self, journal):
        with journal.db:
            journal.put("power_emoji_prompt", None)
            journal.put("power_moon_prompt_until", 0)
        buttons = [[{"text": title, "callback_data": f"admin:status_emoji:{key}"}]
                   for key, title in POWER_STATUS_TITLES.items()]
        buttons.append([{"text": "← Админка", "callback_data": "admin:home"}])
        self.send("Выберите статус, для которого хотите сменить эмодзи.",
                  markup={"inline_keyboard": buttons})

    def save_power_emoji(self, journal, key, emoji_id):
        stickers = self.call("getCustomEmojiStickers", {"custom_emoji_ids": [emoji_id]})
        if not stickers or not stickers[0].get("emoji"):
            self.send("Telegram не нашёл этот значок. Перешлите эмодзи ещё раз.")
            return
        with journal.db:
            journal.put(f"power_{key}_emoji", (stickers[0]["emoji"], emoji_id))
            journal.put("power_emoji_prompt", None)
            journal.put("power_moon_prompt_until", 0)
        self.send_power_status(journal,
                               f"{POWER_STATUS_TITLES[key]}\nПредпросмотр. Значок сохранён.",
                               self.chat_id)

    def low_battery_menu(self, journal):
        enabled = journal.low_battery_enabled()
        self.send("🪫 Предупреждения о низком заряде\n\n"
                  f"Состояние: {'включены' if enabled else 'выключены'}.\n"
                  "Пороги: 15%, 10%, 5%, 2% и 1%.\n"
                  "Только при подтверждённой работе от аккумулятора. "
                  "Каждый порог — один раз за цикл разряда.\n"
                  "При пропуске нескольких порогов придёт одно сообщение с фактическим зарядом.",
                  markup={"inline_keyboard": [
                      [{"text": "🔕 Выключить" if enabled else "🔔 Включить",
                        "callback_data": "admin:battery:off" if enabled else "admin:battery:on"}],
                      [{"text": "⚙️ В админку", "callback_data": "admin:home"}]]})

    def recovery_menu(self, journal):
        recovery = ACRecovery(journal)
        job = journal.get("ac_recovery_job")
        state = ("ожидание возврата питания" if not job.get("attempts") else
                 f"ожидание подтверждения, попыток: {job['attempts']} из 3") if job else "ожидание цикла разряда"
        self.send("🔌 Автовосстановление AC-выхода\n\n"
                  f"Состояние: {'включено' if recovery.enabled() else 'выключено'}.\n"
                  f"Этап: {state}.\n\n"
                  "Только после наблюдавшегося разряда ранее включённого AC-выхода.\n"
                  "Условия: станция вернулась в сеть, заряд ≥3%, "
                  "AC-зарядка ≥20 Вт подтверждена двумя замерами и заряд растёт.\n"
                  "Не больше 3 попыток. Результат — по AC и напряжению на выходе.\n"
                  "DC-выход не изменяется. Отключение опции отменяет ожидание.",
                  markup={"inline_keyboard": [
                      [{"text": "🔕 Выключить" if recovery.enabled() else "🔔 Включить",
                        "callback_data": "admin:recovery:off" if recovery.enabled() else "admin:recovery:on"}],
                      [{"text": "⚙️ В админку", "callback_data": "admin:home"}]]})

    def eta_menu(self, journal):
        enabled = journal.eta_enabled()
        self.send("⏳ Оценка оставшегося времени\n\n"
                  f"Состояние: {'включена' if enabled else 'выключена'}.\n"
                  "В состоянии и уведомлениях о станции показываю время до разряда "
                  "или полного заряда.\n"
                  "При наличии света в состоянии показываю запас автономности при текущей нагрузке.\n"
                  "Источник — показания станции; если их нет, оценка по изменению заряда.\n"
                  "При потере связи показываю последнюю известную оценку. "
                  "Время приблизительное и меняется вместе с нагрузкой.",
                  markup={"inline_keyboard": [
                      [{"text": "🔕 Выключить" if enabled else "🔔 Включить",
                        "callback_data": "admin:eta:off" if enabled else "admin:eta:on"}],
                      [{"text": "⚙️ В админку", "callback_data": "admin:home"}]]})

    def members_menu(self, access, page=0):
        members = access.members()
        page = min(max(0, page), max(0, (len(members)-1)//8))
        buttons = [[{"text": f"👤 {name[:35]} · {uid}", "callback_data": f"admin:member:{uid}"}]
                   for uid, name, _, _, _ in members[page*8:page*8+8]]
        navigation = []
        if page:
            navigation.append({"text": "← Назад", "callback_data": f"admin:members:{page-1}"})
        if (page+1)*8 < len(members):
            navigation.append({"text": "Далее →", "callback_data": f"admin:members:{page+1}"})
        if navigation:
            buttons.append(navigation)
        buttons.append([{"text": "⚙️ В админку", "callback_data": "admin:home"}])
        self.send(f"👥 Допущенные пользователи: {len(members)}\n"
                  "Выберите человека, чтобы изменить срок или отозвать доступ."
                  if members else "👥 Приглашённых пока нет. Ваш доступ владельца сохранён.",
                  markup={"inline_keyboard": buttons})

    def duration_menu(self, user_id=None):
        prefix = "admin:create:" if user_id is None else f"admin:extend:{user_id}:"
        options = [{"text": label, "callback_data": prefix+str(seconds)}
                   for seconds, label in ACCESS_DURATIONS.items()]
        self.send("⏱ На какой срок предоставить доступ?\n"
                  + ("Отсчёт начнётся, когда человек примет приглашение." if user_id is None else
                     "Новый срок отсчитывается от текущего момента."),
                  markup={"inline_keyboard": [options[:2], options[2:4], options[4:]]})

    def statistics_menu(self, target):
        self.send("📈 Статистика\nВыберите период или откройте конкретный день.",
                  target, {"inline_keyboard": [
                      [{"text": "Последние 24 часа", "callback_data": "stats:1"},
                       {"text": "Последние 7 дней", "callback_data": "stats:7"}],
                      [{"text": "Сегодня", "callback_data": "stats:today"},
                       {"text": "Вчера", "callback_data": "stats:yesterday"}],
                      [{"text": "🔋 Аккумуляторы", "callback_data": "stats:batteries"}]]})

    def statistics_callback(self, journal, target, data):
        from statistics_report import bounds, chart, hour_details, outage_details, summary

        now = int(time.time())
        if data == "stats:batteries":
            lines = journal.batteries.totals(journal.label_time)
            if journal.backup_base_capacity_wh == 3072 and journal.backup_capacity_wh == 6912:
                lines.append("Накопленная энергия разряда станции: на экране F3000LFP, TOT → Battery Output. "
                             "Это значение не приходит в используемом облачном опросе.")
            self.send("🔋 Статистика аккумуляторов\n\n"+"\n\n".join(lines), target)
            image = journal.batteries.chart(now, journal.zone)
            if image:
                self.call("sendPhoto", {"chat_id": target,
                                        "caption": "Показания аккумуляторов за 24 часа"}, image)
            return
        today = datetime.fromtimestamp(now, journal.zone).date()
        oldest = today-timedelta(days=90)
        parts = data.split(":")[1:]
        action = parts.pop(0)
        if action not in {"1", "7", "today", "yesterday", "day", "events", "hours", "hour", "pdf"}:
            return
        value = parts[0] if parts else action
        if value in {"1", "7"}:
            period = int(value)
        elif value in {"today", "yesterday"}:
            period = today-timedelta(days=value == "yesterday")
        else:
            try:
                period = date.fromisoformat(value)
            except ValueError:
                return
            if not oldest <= period <= today:
                self.send("Этот день вне доступного периода статистики.", target)
                return

        window_end = now
        if action in {"events", "pdf"} and len(parts) == 2:
            if not re.fullmatch(r"[0-9]{1,10}", parts[1]):
                return
            window_end = int(parts[1])
            if not now-90*86400 <= window_end <= now:
                return

        if action == "pdf":
            start, end, label = bounds(journal, period, window_end)
            start_day = datetime.fromtimestamp(start, journal.zone).date()
            end_day = datetime.fromtimestamp(end, journal.zone).date()
            filename = f"График ПОР {start_day}"
            if start_day != end_day:
                filename += f" — {end_day}"
            self.call("sendDocument", {"chat_id": target, "caption": f"{label}"},
                      chart(journal, period, window_end, poll_seconds=self.poll_seconds, format="pdf"),
                      filename=filename+".pdf")
            return

        if action == "events":
            back = f"stats:{period}" if isinstance(period, int) else f"stats:day:{period}"
            self.send(outage_details(journal, period, window_end, poll_seconds=self.poll_seconds), target,
                      {"inline_keyboard": [[{"text": "← К графику", "callback_data": back}]]})
            return
        if action in {"hours", "hour"}:
            if not isinstance(period, date):
                return
            if action == "hour":
                if len(parts) != 2 or not re.fullmatch(r"(?:[01][0-9]|2[0-3])", parts[1]):
                    return
                self.send(hour_details(journal, period, int(parts[1])), target,
                          {"inline_keyboard": [[{"text": "← К выбору часа", "callback_data": f"stats:hours:{period}"}]]})
                return
            last = datetime.fromtimestamp(now, journal.zone).hour if period == today else 23
            hours = [{"text": f"{hour:02d}:00", "callback_data": f"stats:hour:{period}:{hour:02d}"}
                     for hour in range(last+1)]
            buttons = [hours[i:i+4] for i in range(0, len(hours), 4)]
            buttons.append([{"text": "← К графику дня", "callback_data": f"stats:day:{period}"}])
            self.send(f"Замеры · {period:%d.%m.%Y}\nВыберите час.", target,
                      {"inline_keyboard": buttons})
            return

        buttons = [[{"text": "Сводка отключений", "callback_data": f"stats:events:{period}:{now}"},
                    {"text": "График PDF", "callback_data": f"stats:pdf:{period}:{now}"}]]
        if isinstance(period, date):
            buttons.append([{"text": "Замеры по часу", "callback_data": f"stats:hours:{period}"}])
            nav = []
            if period > oldest:
                nav.append({"text": "← День", "callback_data": f"stats:day:{period-timedelta(days=1)}"})
            if period < today:
                nav.append({"text": "День →", "callback_data": f"stats:day:{period+timedelta(days=1)}"})
            if nav:
                buttons.append(nav)
        else:
            start, _, _ = bounds(journal, period, now)
            first = datetime.fromtimestamp(start, journal.zone).date()
            days = [first+timedelta(days=i) for i in range((today-first).days+1)]
            dates = [{"text": f"{day:%d.%m}", "callback_data": f"stats:day:{day}"} for day in days]
            buttons.extend(dates[i:i+4] for i in range(0, len(dates), 4))
        buttons.append([{"text": "24 часа", "callback_data": "stats:1"},
                        {"text": "7 дней", "callback_data": "stats:7"}])
        self.call("sendPhoto", {"chat_id": target, "caption": summary(journal, period, now,
                                                                    poll_seconds=self.poll_seconds),
                                "reply_markup": {"inline_keyboard": buttons}},
                  chart(journal, period, now, poll_seconds=self.poll_seconds))

    def callback(self, query, journal):
        access = self.access(journal)
        actor = query.get("from", {}).get("id")
        chat = query.get("message", {}).get("chat", {})
        data = query.get("data", "")
        private = chat.get("type") == "private" and chat.get("id") == actor
        permitted = private and access.allowed(actor)
        if data.startswith("admin:"):
            permitted = permitted and actor == self.chat_id
        try:
            self.call("answerCallbackQuery", {"callback_query_id": query["id"],
                      "text": "" if permitted else "Доступ закрыт.", "show_alert": not permitted})
        except RuntimeError as error:
            # This only dismisses the button spinner. Expired callback IDs and
            # network failures here must not block the actual action or offset.
            logging.warning("Не удалось подтвердить нажатие кнопки: %s", error)
        if not permitted:
            return
        if data.startswith("stats:"):
            self.statistics_callback(journal, actor, data)
        elif data == "admin:home":
            self.admin_menu()
        elif data == "admin:status_emoji":
            self.status_emoji_menu(journal)
        elif data == "admin:moon" or data.startswith("admin:status_emoji:"):
            key = "absent" if data == "admin:moon" else data.rsplit(":", 1)[1]
            if key in POWER_STATUS_TITLES:
                self.send(f"Статус «{POWER_STATUS_TITLES[key]}»\n\n"
                          "Отправьте один эмодзи из набора Telegram или перешлите сообщение с ним.",
                          markup={"inline_keyboard": [[{"text": "← Эмодзи статусов",
                                                      "callback_data": "admin:status_emoji"}]]})
                with journal.db:
                    journal.put("power_emoji_prompt", [key, time.time() + 600])
                    journal.put("power_moon_prompt_until", 0)
        elif data == "admin:eta":
            self.eta_menu(journal)
        elif data in {"admin:eta:on", "admin:eta:off"}:
            journal.set_eta_enabled(data.endswith(":on"))
            self.eta_menu(journal)
        elif data == "admin:recovery":
            self.recovery_menu(journal)
        elif data in {"admin:recovery:on", "admin:recovery:off"}:
            ACRecovery(journal).set_enabled(data.endswith(":on"))
            self.recovery_menu(journal)
        elif data == "admin:battery":
            self.low_battery_menu(journal)
        elif data in {"admin:battery:on", "admin:battery:off"}:
            journal.set_low_battery_enabled(data.endswith(":on"))
            self.low_battery_menu(journal)
        elif data == "admin:invite":
            self.duration_menu()
        elif data.startswith("admin:create:") and data.split(":")[-1].isdigit():
            seconds = int(data.split(":")[-1])
            if seconds not in ACCESS_DURATIONS:
                return
            if not self.username:
                self.username = self.call("getMe", {})["username"]
            token = access.create_invite(access_seconds=seconds or None)
            self.send("🔗 Одноразовое приглашение\n\n"
                      f"https://t.me/{self.username}?start=inv_{token}\n\n"
                      f"⏱ Доступ: {ACCESS_DURATIONS[seconds]}.\n"
                      "Действует 24 часа. Передайте ссылку одному человеку: доступ получит "
                      "тот, кто первым нажмёт «Старт» по ней.")
        elif data == "admin:cancel":
            self.send(f"🗑 Неиспользованных приглашений отменено: {access.cancel_invites()}")
        elif data.startswith("admin:members:") and data.split(":")[-1].isdigit():
            self.members_menu(access, int(data.split(":")[-1]))
        elif data.startswith("admin:member:") and data.split(":")[-1].isdigit():
            uid = int(data.split(":")[-1])
            member = next((m for m in access.members() if m[0] == uid), None)
            if member:
                expiry = journal.label_time(member[4])+"" if member[4] else "бессрочно"
                self.send(f"👤 {member[1]} · ID {uid}\nДоступ: {expiry}\n"
                          f"Уведомления: {'включены' if member[3] else 'отключены'}",
                          markup={"inline_keyboard": [
                              [{"text": "⏱ Изменить срок", "callback_data": f"admin:duration:{uid}"}],
                              [{"text": "⛔ Отозвать доступ", "callback_data": f"admin:revoke:{uid}"}],
                              [{"text": "← Пользователи", "callback_data": "admin:members:0"}]]})
            else:
                self.send("Доступ этого человека уже завершён. Для нового доступа создайте приглашение.")
        elif data.startswith("admin:duration:") and data.split(":")[-1].isdigit():
            self.duration_menu(int(data.split(":")[-1]))
        elif data.startswith("admin:extend:"):
            parts = data.split(":")
            if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
                return
            uid, seconds = int(parts[2]), int(parts[3])
            if seconds in ACCESS_DURATIONS:
                changed = access.set_duration(uid, seconds or None)
                self.send(f"✅ Новый срок доступа: {ACCESS_DURATIONS[seconds]}."
                          if changed else "Доступ уже закрыт. Для повторного входа создайте приглашение.")
        elif data.startswith("admin:revoke:") and data.split(":")[-1].isdigit():
            uid = int(data.split(":")[-1])
            member = next((m for m in access.members() if m[0] == uid), None)
            if member:
                self.send(f"Отозвать доступ у {member[1]} (ID {uid})?\n"
                          "Просмотр и уведомления станут недоступны.",
                          markup={"inline_keyboard": [[
                              {"text": "⛔ Отозвать", "callback_data": f"admin:confirm:{uid}"},
                              {"text": "Отмена", "callback_data": "admin:members:0"}]]})
        elif data.startswith("admin:confirm:") and data.split(":")[-1].isdigit():
            uid = int(data.split(":")[-1])
            self.send("✅ Доступ отозван." if access.revoke(uid) else "Доступ уже закрыт.")

    def updates(self, journal):
        updates = self.call("getUpdates", {"offset": journal.get("offset", 0), "timeout": 0,
                                           "allowed_updates": ["message", "callback_query"], "limit": 10})
        access = self.access(journal)
        for update in updates:
            if "callback_query" in update:
                try:
                    self.callback(update["callback_query"], journal)
                except TelegramError as error:
                    if error.code not in {400, 403}:
                        raise
                    logging.warning("Запрос кнопки отклонён без повторной постановки в очередь: %s", error)
                with journal.db:
                    journal.put("offset", update["update_id"] + 1)
                continue
            message = update.get("message", {})
            text = (message.get("text") or "").split()
            chat = message.get("chat", {})
            target = chat.get("id")
            if chat.get("type") == "private" and text:
                command = text[0].split("@", 1)[0].lower()
                entities = message.get("entities", [])
                emoji_prompt = None
                if target == self.chat_id:
                    emoji_prompt = journal.get("power_emoji_prompt") or (
                        "absent", journal.get("power_moon_prompt_until", 0))
                if not access.allowed(target):
                    token = text[1][4:] if command == "/start" and len(text) == 2 and text[1].startswith("inv_") else ""
                    profile = message.get("from", {})
                    if token and access.accept(token, target, profile.get("first_name"), profile.get("username")):
                        expiry = access.expiry(target)
                        term = f"до {journal.label_time(expiry)}" if expiry else "бессрочно"
                        self.send(f"✅ Доступ к «{STATION_NAME}» открыт {term}.\n"
                                  "Выберите действие кнопками внизу.\n"
                                  "Уведомления включены; их можно отключить кнопкой «🔔 Уведомления».", target)
                        self.send(f"👤 По приглашению подключился: {profile.get('first_name', 'Пользователь')[:80]} "
                                  f"(ID {target}).\n⏱ Доступ: {term}.\nУправление доступом — в админке.")
                    else:
                        now = time.time()
                        if now-self._denied.get(target, 0) >= 30:
                            self.call("sendMessage", {"chat_id": target,
                                "text": "🔒 Доступ только по личному приглашению владельца.\n"
                                        "Если ссылка недействительна, попросите новую.",
                                "reply_markup": {"remove_keyboard": True}})
                            if len(self._denied) > 1000:
                                self._denied.clear()
                            self._denied[target] = now
                elif (emoji_prompt and emoji_prompt[1] > time.time()
                      and len(entities) == 1 and entities[0].get("type") == "custom_emoji"
                      and entities[0].get("offset") == 0
                      and entities[0].get("length") == len(message["text"].encode("utf-16-le")) // 2):
                    self.save_power_emoji(journal, emoji_prompt[0], entities[0]["custom_emoji_id"])
                elif command in {"/start", "/help"}:
                    self.send("Выберите действие кнопками внизу:\n"
                              "📊 Состояние — заряд и нагрузка\n"
                              "📒 Журнал — последние события\n"
                              "📥 Экспорт Excel — полный журнал в файле .xlsx\n"
                              "📈 Статистика — сводка и графики", target)
                elif command == "/status" or message.get("text") == "📊 Состояние":
                    self.send_power_status(journal, journal.status(), target)
                elif command == "/history" or message.get("text") == "📒 Журнал":
                    self.send(journal.history(), target)
                elif command == "/export" or message.get("text") in {"📥 Экспорт Excel", "📥 Экспорт CSV"}:
                    self.call("sendDocument", {"chat_id": target}, journal.export())
                elif message.get("text") == "📈 Статистика":
                    self.statistics_menu(target)
                elif message.get("text") == "⚙️ Админка":
                    if target == self.chat_id:
                        self.admin_menu()
                    else:
                        self.send("Управление доступом доступно только владельцу.", target)
                elif message.get("text") == "🔔 Уведомления" and target != self.chat_id:
                    subscribed = access.toggle_notifications(target)
                    self.send("🔔 Уведомления включены." if subscribed else "🔕 Уведомления отключены.", target)
                else:
                    self.send("Выберите действие кнопками внизу.", target)
            with journal.db:
                journal.put("offset", update["update_id"] + 1)

    def deliver(self, journal):
        access = self.access(journal)
        now = int(time.time())
        rows = journal.db.execute("""
            SELECT id, at, kind, battery, load, duration FROM events
            WHERE pending=1 ORDER BY id LIMIT 32
        """).fetchall()
        budget = 10
        for row in rows:
            if row[2].startswith("battery_low_") and not journal.low_battery_enabled():
                with journal.db:
                    journal.db.execute("UPDATE events SET pending=0 WHERE id=?", (row[0],))
                continue
            access.fanout(row[0], row[1])
            recipients = journal.db.execute("""
                SELECT user_id,attempts FROM deliveries
                WHERE event_id=? AND done=0 AND next_attempt<=? ORDER BY user_id= ? DESC,user_id
            """, (row[0], now, self.chat_id)).fetchall()
            for uid, attempts in recipients:
                if not access.subscribed(uid):
                    with journal.db:
                        journal.db.execute("UPDATE deliveries SET done=1 WHERE event_id=? AND user_id=?",
                                           (row[0], uid))
                    continue
                if budget <= 0:
                    break
                budget -= 1
                try:
                    message = journal.describe(row)
                    if row[2] in {"power_lost", "power_restored"}:
                        title = POWER_ABSENT if row[2] == "power_lost" else POWER_PRESENT
                        _, _, body = message.partition("\n")
                        self.send_power_status(journal, f"{title}\n{body}", uid)
                    else:
                        self.send(message, uid)
                except RuntimeError as error:
                    logging.warning("Не удалось отправить уведомление: %s", error)
                    with journal.db:
                        if getattr(error, "code", None) in {400, 403}:
                            journal.db.execute("UPDATE deliveries SET done=1 WHERE event_id=? AND user_id=?",
                                               (row[0], uid))
                            journal.db.execute("UPDATE members SET subscribed=0 WHERE user_id=?", (uid,))
                        else:
                            journal.db.execute("""
                                UPDATE deliveries SET attempts=attempts+1,next_attempt=?
                                WHERE event_id=? AND user_id=?
                            """, (now+min(300, 15*2**min(attempts, 5)), row[0], uid))
                else:
                    with journal.db:
                        journal.db.execute("UPDATE deliveries SET done=1 WHERE event_id=? AND user_id=?",
                                           (row[0], uid))
            with journal.db:
                journal.db.execute("""
                    UPDATE events SET pending=0 WHERE id=? AND NOT EXISTS
                    (SELECT 1 FROM deliveries WHERE event_id=? AND done=0)
                """, (row[0], row[0]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, help="Каталог журнала SQLite")
    parser.add_argument("--check", action="store_true", help="Один запрос показаний без Telegram")
    parser.add_argument("--validate", action="store_true", help="Проверить конфигурацию без сети")
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        parser.error("Не удалось открыть конфигурацию. Проверьте путь и синтаксис JSON.")
    if not isinstance(config, dict) or not isinstance(config.get("pecron"), dict):
        parser.error("Добавьте раздел pecron из config.example.json.")
    device = config["pecron"]
    if device.get("region") not in ("eu", "na", "cn"):
        parser.error("Укажите регион аккаунта Pecron: eu, na или cn.")
    for key in ("email", "password", "product_key", "device_key"):
        if not isinstance(device.get(key), str) or not device[key].strip():
            parser.error(f"Заполните pecron.{key}.")
    timezone = config.get("timezone", "UTC")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        parser.error("Укажите корректный часовой пояс IANA в поле timezone.")
    pecron = Pecron(config["pecron"])
    if args.check:
        try:
            sample = pecron.read()
        except Exception as error:
            parser.exit(1, f"Не удалось прочитать Pecron: {type(error).__name__}\n")
        print(json.dumps(sample, ensure_ascii=False, indent=2))
        return

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    interval = config.get("poll_seconds", 150)
    if type(interval) is not int:
        parser.error("poll_seconds должен быть целым числом секунд.")
    if interval < 150:
        parser.error("poll_seconds должен быть не меньше 150: на цикл приходятся два облачных запроса")
    telegram_config = config.get("telegram")
    if not isinstance(telegram_config, dict):
        parser.error("Добавьте раздел telegram из config.example.json.")
    token = telegram_config.get("token")
    chat_id = telegram_config.get("chat_id")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        parser.error("Укажите токен Telegram от BotFather в telegram.token.")
    if type(chat_id) is not int or chat_id <= 0:
        parser.error("Укажите числовой ID личного чата в telegram.chat_id.")
    backup_capacity = number(config.get("backup_capacity_wh"))
    if "backup_capacity_wh" in config and (backup_capacity is None or backup_capacity <= 0):
        parser.error("backup_capacity_wh должен быть положительным числом в Вт·ч")
    backup_base_capacity = number(config.get("backup_base_capacity_wh"))
    if "backup_base_capacity_wh" in config and (
            backup_capacity is None or backup_base_capacity is None or not 0 < backup_base_capacity <= backup_capacity):
        parser.error("backup_base_capacity_wh должна быть положительной и не превышать общую ёмкость")
    backup_idle_draw = number(config.get("backup_idle_draw_w"))
    if "backup_idle_draw_w" in config and (backup_idle_draw is None or backup_idle_draw <= 0):
        parser.error("backup_idle_draw_w должен быть положительным числом в Вт")
    if args.validate:
        print("Конфигурация корректна")
        return
    state_dir = args.state_dir or Path(os.environ.get("STATE_DIRECTORY", "./state"))
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = Journal(state_dir / "journal.sqlite3",
                      timezone,
                      config.get("power_alerts_enabled") is True,
                      config.get("power_alerts_auto_enable") is True,
                      backup_capacity_wh=backup_capacity, backup_base_capacity_wh=backup_base_capacity,
                      backup_idle_draw_w=backup_idle_draw,
                      station_id=config["pecron"]["device_key"].upper(), poll_seconds=interval)
    telegram = Telegram(token, chat_id, interval)
    recovery = ACRecovery(journal, config["pecron"]["product_key"]+":"+config["pecron"]["device_key"])
    next_pecron = next_telegram = 0.0
    pecron_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pecron-read")
    pecron_fetch = None
    while True:
        if pecron_fetch is not None and pecron_fetch.done():
            failure = None
            try:
                sample = pecron_fetch.result()
            except PecronError as error:
                logging.warning("Данные Pecron недоступны: %s", error)
                sample, failure = None, error.kind
            except Exception as error:
                logging.warning("Данные Pecron недоступны: %s", type(error).__name__)
                sample, failure = None, "unexpected"
            now = int(time.time())
            journal.observe(now, sample, 3, failure=failure)
            if sample is not None:
                sample = journal.get("latest")[1]
            recovery.tick(now, sample, pecron.enable_ac, allow_arm=journal.get("offline_checks", 0) >= 2)
            pecron_fetch = None
            next_pecron = time.monotonic() + interval
        if pecron_fetch is None and time.monotonic() >= next_pecron:
            pecron_fetch = pecron_worker.submit(pecron.read)

        if time.monotonic() >= next_telegram:
            next_telegram = time.monotonic() + 4
            for action in (telegram.deliver, telegram.updates):
                try:
                    action(journal)
                except RuntimeError as error:
                    logging.warning("%s", error)
                    next_telegram = time.monotonic() + 15
        time.sleep(0.5)


if __name__ == "__main__":
    main()
