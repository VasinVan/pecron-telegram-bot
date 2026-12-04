import io
import tempfile
import unittest
import json
from datetime import datetime
from unittest.mock import patch, Mock
from pathlib import Path
from bot import Journal, Telegram, TelegramError, Pecron, snapshot, number
from access import Access
from statistics_report import chart, report, summary, totals
from branding import STATION_NAME
from ac_recovery import ACRecovery
from energy_time import telemetry as eta_telemetry
from openpyxl import load_workbook


class BotTests(unittest.TestCase):
    def test_link_notice_filters_short_cloud_failures_and_keeps_offline_notice(self):
        journal = Journal(":memory:", "Europe/Moscow", True)
        sample = {"battery": 70, "ac": True, "ups": True, "load": 220, "input": 500}
        journal.observe(1000, sample, 3)
        journal.observe(1150, None, 3, failure="network")
        journal.observe(1300, None, 3, failure="empty")
        journal.observe(1450, sample, 3)
        self.assertEqual(journal.history(), "Журнал пока пуст.")
        journal.observe(1600, None, 3, failure="offline")
        journal.observe(1750, None, 3, failure="offline")
        journal.observe(1900, sample, 3)
        self.assertIn("станция офлайн", journal.history())
        self.assertEqual([r[0] for r in journal.db.execute("SELECT kind FROM events ORDER BY id")],
                         ["telemetry_lost", "telemetry_restored"])
        journal.db.close()

    def test_transient_cloud_failure_preserves_session(self):
        from bot import PecronError
        station = Pecron({"region": "na", "product_key": "pk", "device_key": "dk"})
        station.session = {"token": "example", "expires_at": 9999999999}
        with patch.object(station, "online", side_effect=PecronError("online", "network")):
            with self.assertRaises(PecronError):
                station.read()
        self.assertEqual(station.session["token"], "example")
        with patch.object(station, "online", side_effect=PecronError("online", "http", 401)):
            with self.assertRaises(PecronError):
                station.read()
        self.assertEqual(station.session, {})

    def test_restoration_summary_exact_seconds_and_midnight(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            on = {"battery": 80, "ac": True, "ups": True, "input": 0, "load": 250}
            start = int(datetime(2026, 11, 27, 23, 55, tzinfo=journal.zone).timestamp())
            journal.observe(start-100, on, 2)
            journal.observe(start, dict(on, ups=False), 2)
            journal.observe(start+3723, on, 2)
            record = journal.get("last_outage_summary")
            self.assertEqual(record["start"], start)
            self.assertEqual(record["end"], start+3723)
            self.assertFalse(record["uncertain"])
            text = journal.history()
            self.assertIn("27.11.2026 23:55:00", text)
            self.assertIn("28.11.2026 00:57:03", text)
            self.assertIn("Света не было: 1 ч 2 мин 3 с", text)
            self.assertIn("Последнее отключение:", journal.status())
            self.assertEqual(journal.elapsed_text(90061), "1 дн 1 ч 1 мин 1 с")
            journal.db.close()

    def test_status_shows_current_outage_start_instead_of_ac_input(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            mains = {"battery": 80, "ac": True, "ups": True, "input": 110, "load": 250}
            journal.observe(1000, mains, 3)
            self.assertIn("AC-вход: 110 Вт", journal.status())
            journal.observe(1150, dict(mains, ups=False, input=0), 3)
            self.assertIn(f"Без света с {journal.label_time(1150)}", journal.status())
            self.assertNotIn("AC-вход", journal.status())
            with journal.db:
                journal.put("outage_observation_gap", True)
            self.assertIn(f"Отключение зафиксировано {journal.label_time(1150)}", journal.status())
            with journal.db:
                journal.put("outage_since", None)
            self.assertIn("Начало отключения не зафиксировано.", journal.status())
            journal.db.close()

    def test_summary_preserves_start_through_shutdown_and_earliest_city_detection(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", True)
            on = {"battery": 50, "ac": True, "ups": True, "input": 0, "load": 250}
            journal.observe(1000, on, 2)
            journal.observe(1150, dict(on, ups=False), 2)
            journal.observe(1900, dict(on, battery=1, ups=False), 2)
            journal.observe(2050, None, 2)
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", True)
            self.assertEqual(journal.get("outage_since"), 1150)
            charging = dict(on, battery=1, ac=False, ups=False, input=700)
            journal.observe(2500, charging, 2)
            journal.observe(2650, dict(charging, battery=3), 2)
            self.assertEqual(journal.get("outage_city_confirmed"), 2500)
            journal.observe(2800, None, 2)
            self.assertEqual(journal.get("outage_city_confirmed"), 2500)
            journal.observe(2950, dict(on, battery=5, input=700), 2)
            closed = journal.get("last_outage_summary")
            self.assertEqual(closed["start"], 1150)
            self.assertEqual(closed["end"], 2500)
            self.assertTrue(closed["uncertain"])
            with journal.db:
                journal.event("ac_restore_done", 2950, on)
            row = journal.db.execute(
                "SELECT id,at,kind,battery,load,duration FROM events WHERE kind='ac_restore_done'").fetchone()
            self.assertIn("0 ч 22 мин 30 с", journal.describe(row))
            self.assertIn(journal.label_time(2500), journal.describe(row))
            # A later outage must not rewrite the older restoration notification.
            journal.observe(3100, dict(on, ups=False), 2)
            self.assertIn(journal.label_time(2500), journal.describe(row))
            journal.db.close()

    def test_existing_outage_start_migrates_from_journal_event(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", True)
            with journal.db:
                journal.event("power_lost", 1000)
                journal.put("grid", False)
                journal.put("outage_since", None)
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", True)
            self.assertEqual(journal.get("outage_since"), 1000)
            self.assertTrue(journal.get("outage_observation_gap"))
            journal.observe(2000, {"battery": 60, "ac": True, "ups": True, "input": 700}, 2)
            self.assertIn("0 ч 16 мин 40 с", journal.history())
            journal.db.close()

    def test_ac_recovery_only_after_low_shutdown_and_confirmed_ac_charging(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:device")
            recovery.set_enabled(True, now=1000)
            turn_on = Mock(return_value=True)
            on = {"battery": 8, "ac": True, "ups": False, "input": 0, "load": 250, "ac_voltage": 230}
            recovery.tick(1000, on, turn_on)
            recovery.tick(1150, None, turn_on)
            self.assertIsNotNone(journal.get("ac_recovery_job"))
            recovery.tick(1300, dict(on, battery=1, ac=False, input=700), turn_on)
            turn_on.assert_not_called()
            recovery.tick(1450, dict(on, battery=3, ac=False, input=700), turn_on)
            turn_on.assert_not_called()
            recovery.tick(1600, dict(on, battery=4, ac=False, input=700), turn_on)
            turn_on.assert_called_once()
            self.assertTrue(journal.get("ac_recovery_job")["cloud_accepted"])
            recovery.tick(1750, dict(on, battery=5, ups=True, input=700), turn_on)
            self.assertIsNone(journal.get("ac_recovery_job"))
            self.assertEqual(list(journal.db.execute("SELECT kind FROM events")),
                             [("ac_restore_command",), ("ac_restore_done",)])
            journal.db.close()

    def test_ac_recovery_does_not_override_normal_manual_off_or_network_gap(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:device")
            recovery.set_enabled(True, now=1000)
            turn_on = Mock()
            on = {"battery": 80, "ac": True, "ups": False, "input": 0}
            recovery.tick(1000, on, turn_on)
            recovery.tick(1150, None, turn_on)
            self.assertIsNone(journal.get("ac_recovery_job"))
            recovery.tick(1300, dict(on, ac=False, input=700), turn_on)
            recovery.tick(1450, dict(on, ac=False, battery=81, input=700), turn_on)
            turn_on.assert_not_called()
            self.assertIsNone(journal.get("ac_recovery_job"))
            journal.db.close()

    def test_ac_recovery_max_attempts_verify_voltage_and_restart(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:device")
            recovery.set_enabled(True, now=1000)
            turn_on = Mock(return_value=False)
            on = {"battery": 5, "ac": True, "ups": False, "input": 0}
            recovery.tick(1000, on, turn_on)
            recovery.tick(1150, None, turn_on)
            for stamp, battery in ((1300, 3), (1450, 4)):
                recovery.tick(stamp, dict(on, ac=False, battery=battery, input=700), turn_on)
            self.assertEqual(turn_on.call_count, 1)
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:device")
            self.assertTrue(recovery.enabled())
            for stamp, battery in ((1600, 5), (1750, 6), (1900, 7), (2050, 8)):
                recovery.tick(stamp, dict(on, ac=False, battery=battery, input=700), turn_on)
            self.assertEqual(turn_on.call_count, 3)
            self.assertIsNone(journal.get("ac_recovery_job"))
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind='ac_restore_failed'").fetchone()[0], 1)
            journal.db.close()

    def test_ac_recovery_requires_growing_charge_and_ac_input_not_dc(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:device")
            recovery.set_enabled(True, now=1000)
            turn_on = Mock()
            on = {"battery": 5, "ac": True, "ups": False, "input": 0}
            recovery.tick(1000, on, turn_on)
            recovery.tick(1150, None, turn_on)
            recovery.tick(1300, dict(on, ac=False, battery=4, input=0), turn_on)
            recovery.tick(1450, dict(on, ac=False, battery=5, input=0), turn_on)
            recovery.tick(1600, dict(on, ac=False, battery=5, input=700), turn_on)
            recovery.tick(1750, dict(on, ac=False, battery=5, input=700), turn_on)
            turn_on.assert_not_called()
            recovery.tick(1900, dict(on, ac=False, battery=6, input=700), turn_on)
            turn_on.assert_called_once()
            recovery.set_enabled(False, now=1950)
            self.assertIsNone(journal.get("ac_recovery_job"))
            recovery.tick(2050, dict(on, ac=False, battery=7, input=700), turn_on)
            self.assertEqual(turn_on.call_count, 1)
            journal.db.close()

    def test_ac_recovery_success_requires_actual_output_voltage(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:device")
            recovery.set_enabled(True, now=1000)
            turn_on = Mock(return_value=True)
            sample = {"battery": 5, "ac": True, "ups": False, "input": 0}
            recovery.tick(1000, sample, turn_on)
            recovery.tick(1150, dict(sample, ac=False, battery=0), turn_on)
            recovery.tick(1300, dict(sample, ac=False, battery=3, input=700), turn_on)
            recovery.tick(1450, dict(sample, ac=False, battery=4, input=700), turn_on)
            recovery.tick(1600, dict(sample, ac=True, battery=5, ac_voltage=0), turn_on)
            self.assertIsNotNone(journal.get("ac_recovery_job"))
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind='ac_restore_done'").fetchone()[0], 0)
            recovery.tick(1750, dict(sample, ac=True, battery=6, ac_voltage=230), turn_on)
            self.assertIsNone(journal.get("ac_recovery_job"))
            journal.db.close()

    def test_ac_recovery_disabled_on_device_change(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            recovery = ACRecovery(journal, "pk:old")
            recovery.set_enabled(True)
            changed = ACRecovery(journal, "pk:new")
            self.assertFalse(changed.enabled())
            self.assertIsNone(journal.get("ac_recovery_job"))
            journal.db.close()

    def test_ac_command_uses_only_ac_switch(self):
        station = Pecron({"region": "na", "product_key": "pk", "device_key": "dk"})
        station.session = {"token": "placeholder"}
        with patch("cloud_api.set_device_property_rest", return_value=True) as command:
            self.assertTrue(station.enable_ac())
        self.assertEqual(command.call_args[0][-1], {"ac_switch_hm": True})

    def test_eta_modes_and_source_times(self):
        data = {"host_packet_data_jdb": {"host_packet_current": -4.5}, "remain_time": 247}
        self.assertEqual(eta_telemetry(data, {"battery": 56}),
                         {"eta_mode": "discharge", "eta_minutes": 247})
        data = {"host_packet_data_jdb": {"host_packet_current": 13},
                "remain_time": 89, "remain_charging_time": 75}
        self.assertEqual(eta_telemetry(data, {"battery": 55}),
                         {"eta_mode": "charge", "eta_minutes": 75})
        self.assertIsNone(eta_telemetry({"remain_time": 65535},
            {"battery": 5, "ups": False, "load": 200})["eta_minutes"])

    def test_eta_tracks_extension_pack_when_builtin_battery_is_idle(self):
        data = {"battery_percentage": 88, "ups_status_hm": True, "ac_switch_hm": True,
                "total_output_power": 175, "ac_data_input_hm": {"ac_power": 349},
                "host_packet_data_jdb": {"host_packet_current": "0", "host_packet_status": "0",
                                        "host_packet_electric_percentage": "100"},
                "remain_charging_time": 130, "remain_time": 0}
        sample = snapshot(data)
        self.assertEqual((sample["battery"], sample["eta_mode"], sample["eta_minutes"]), (88, "charge", 130))

        data.update(ups_status_hm=False, ac_data_input_hm={"ac_power": 0}, remain_time=248)
        sample = snapshot(data)
        self.assertEqual((sample["eta_mode"], sample["eta_minutes"]), ("discharge", 248))

        data.update(battery_percentage=100, ups_status_hm=True, ac_data_input_hm={"ac_power": 175})
        sample = snapshot(data)
        self.assertEqual((sample["eta_mode"], sample["eta_minutes"]), ("full", None))

    def test_status_estimates_backup_at_measured_load_without_using_grid_discharge_eta(self):
        journal = Journal(":memory:", "Europe/Moscow", True, backup_capacity_wh=5376)
        self.addCleanup(journal.db.close)
        mains = {"ups": True, "ac": True, "battery": 88, "input": 349, "load": 175,
                 "eta_mode": "charge", "eta_minutes": 130}
        journal.observe(1000, mains, 3)
        self.assertIn("До полного заряда: ≈ 2 ч 10 мин", journal.status())
        self.assertIn("Если свет отключится: ≈ 22 ч 55 мин при 175 Вт", journal.status())
        journal.observe(1150, dict(mains, load=1, eta_mode="discharge", eta_minutes=40000), 3)
        self.assertIn("нагрузка слишком мала", journal.status())
        self.assertNotIn("До разряда", journal.status())
        journal.observe(1300, dict(mains, ups=False, input=0, eta_mode="discharge", eta_minutes=190), 3)
        self.assertIn("До разряда: ≈ 3 ч 10 мин", journal.status())
        self.assertNotIn("Если свет отключится", journal.status())
        journal.observe(1450, mains, 3)
        journal.set_eta_enabled(False)
        self.assertNotIn("Если свет отключится", journal.status())

    def test_f3000_expansion_percent_and_backup_capacity(self):
        readings = {"battery_percentage": 80, "ac_switch_hm": True, "ups_status_hm": True,
                    "total_output_power": 300, "ac_data_input_hm": {"ac_power": 310},
                    "add_bat_status_hm": True,
                    "charging_pack_data_jdb": [
                        {"id": 0, "value": [{"id": 2, "value": 1}, {"id": 6, "value": 76}]},
                        {"id": 0, "value": [{"id": 2, "value": 4}, {"id": 6, "value": 0}]},
                    ]}
        journal = Journal(":memory:", "Europe/Moscow", True, backup_capacity_wh=6912,
                          backup_base_capacity_wh=3072)
        self.addCleanup(journal.db.close)
        journal.observe(1000, snapshot(readings), 3)
        self.assertIn("Общий заряд: 80%", journal.status())
        self.assertIn("Заряд EP3800: 76%", journal.status())
        self.assertIn("≈ 15 ч 40 мин при 300 Вт", journal.status())
        readings["add_bat_status_hm"] = False
        journal.observe(1150, snapshot(readings), 3)
        self.assertIn("Заряд EP3800: станция не видит блок", journal.status())
        self.assertIn("≈ 6 ч 55 мин при 300 Вт", journal.status())

    def test_battery_pack_history_does_not_count_charge_or_bridge_telemetry_gaps(self):
        readings = {"battery_percentage": 97, "add_bat_status_hm": "true",
                    "host_packet_data_jdb": {"host_packet_electric_percentage": "96",
                                              "host_packet_voltage": "50", "host_packet_current": "-6",
                                              "host_packet_temp": "22"},
                    "charging_pack_data_jdb": [{"value": [{"id": 1, "value": "0"}, {"id": 2, "value": "0"},
                        {"id": 3, "value": "50"}, {"id": 4, "value": "4"}, {"id": 5, "value": "23"},
                        {"id": 6, "value": "98"}]}]}
        sample = snapshot(readings)
        journal = Journal(":memory:", "Europe/Moscow", False, backup_capacity_wh=6912,
                          backup_base_capacity_wh=3072)
        self.addCleanup(journal.db.close)
        journal.observe(1000, sample, 3)
        journal.observe(1150, sample, 3)
        journal.observe(1300, None, 3)
        journal.observe(1450, sample, 3)
        status = journal.status()
        self.assertLess(status.index("Заряд F3000LFP: 96%"), status.index("Заряд EP3800: 98%"))
        self.assertLess(status.index("Заряд EP3800: 98%"), status.index("Общий заряд: 97%"))
        self.assertEqual(journal.db.execute("SELECT slot,wh FROM battery_discharge ORDER BY slot").fetchall(),
                         [("0", 0.0), ("main", 12.5)])
        absent = snapshot(dict(readings, add_bat_status_hm="false"))
        journal.observe(1600, absent, 3)
        journal.observe(1750, absent, 3)
        journal.observe(1900, sample, 3)
        journal.observe(2050, sample, 3)
        self.assertEqual(journal.db.execute("SELECT kind,pending FROM events ORDER BY id").fetchall(),
                         [("expansion_lost", 0), ("expansion_restored", 0)])
        self.assertTrue(journal.batteries.chart(2050, journal.zone).startswith(b"\x89PNG"))

    def test_f3000_estimates_runtime_with_ac_on_and_zero_external_load(self):
        journal = Journal(":memory:", "Europe/Moscow", True, backup_capacity_wh=6912,
                          backup_base_capacity_wh=3072, backup_idle_draw_w=40)
        self.addCleanup(journal.db.close)
        sample = {"battery": 100, "ac": True, "ups": True, "load": 0, "input": 0,
                  "expansion_connected": True, "eta_mode": "full", "eta_minutes": None}
        journal.observe(1000, sample, 3)
        self.assertIn("Если свет отключится: ≈ 7 дн 4 ч без нагрузки", journal.status())
        journal.observe(1150, dict(sample, ups=False, eta_mode="discharge", eta_minutes=6000), 3)
        self.assertIn("Осталось от АКБ: ≈ 7 дн 4 ч без нагрузки", journal.status())
        self.assertNotIn("100 ч", journal.status())

    def test_f3000_uses_output_components_and_same_reserve_in_status_and_alerts(self):
        readings = {"battery_percentage": 98, "ups_status_hm": False, "ac_switch_hm": True,
                    "total_output_power": 0, "ac_data_output_hm": {"ac_output_power": 358, "ac_output_voltage": 220},
                    "dc_data_output_hm": {"dc_output_power": 0}, "dc_data_input_hm": {"dc_input_power": 0},
                    "ac_data_input_hm": {"ac_power": "", "ac_input_power": 0},
                    "add_bat_status_hm": True, "remain_time": 984}
        sample = snapshot(readings)
        self.assertEqual((sample["load"], sample["input"]), (358, 0))
        journal = Journal(":memory:", "Europe/Moscow", True, backup_capacity_wh=6912,
                          backup_base_capacity_wh=3072, backup_idle_draw_w=40)
        self.addCleanup(journal.db.close)
        mains = dict(sample, ups=True, eta_mode="charge", eta_minutes=20)
        journal.observe(1000, mains, 3)
        journal.observe(1150, sample, 3)
        expected = "Осталось от АКБ: ≈ 14 ч 40 мин при 358 Вт"
        self.assertIn(expected, journal.status())
        self.assertIn(expected, journal.history())

        journal.observe(1300, dict(sample, load=0, eta_mode="idle", eta_minutes=None), 3)
        supply = journal.db.execute("SELECT mode FROM sample_supply WHERE at=1300").fetchone()[0]
        self.assertEqual(supply, "battery")
        journal.observe(1450, mains, 3)
        self.assertIn("Света не было: 0 ч 5 мин 0 с", journal.history())
        self.assertIn("Если свет отключится: ≈ 14 ч 40 мин при 358 Вт", journal.history())

    def test_eta_saved_with_event_last_known_and_switch(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", True)
            sample = {"battery": 15, "ac": True, "ups": False, "load": 250,
                      "eta_mode": "discharge", "eta_minutes": 90}
            journal.observe(1000, sample, 2)
            row = journal.db.execute(
                "SELECT id,at,kind,battery,load,duration FROM events WHERE kind='battery_low_15'").fetchone()
            self.assertIn("До разряда: ≈ 1 ч 30 мин", journal.describe(row))
            journal.observe(1150, None, 2)
            journal.observe(1300, None, 2)
            lost = journal.db.execute(
                "SELECT id,at,kind,battery,load,duration FROM events WHERE kind='telemetry_lost'").fetchone()
            self.assertIn("Последняя оценка", journal.describe(lost))
            self.assertIn("1 ч 30 мин", journal.describe(lost))
            journal.set_eta_enabled(False)
            self.assertNotIn("⏳", journal.describe(row))
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", True)
            self.assertFalse(journal.eta_enabled())
            journal.db.close()

    def test_eta_fallback_from_recorded_battery_slope(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            sample = {"battery": 50, "ac": True, "ups": False, "load": 250}
            journal.observe(1000, sample, 2)
            journal.observe(1600, dict(sample, battery=40), 2)
            self.assertAlmostEqual(journal.get("latest")[1]["eta_minutes"], 40)
            journal.db.close()

    def test_recovery_and_eta_switches_only_owner(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            bot = Telegram("test:placeholder", 123)
            access = bot.access(journal)
            access.accept(access.create_invite(), 7, "Guest")
            bot.call = Mock(return_value=True)
            def query(actor, data):
                return {"id": "q", "data": data, "from": {"id": actor},
                        "message": {"chat": {"id": actor, "type": "private"}}}
            bot.callback(query(7, "admin:recovery:on"), journal)
            self.assertFalse(ACRecovery(journal).enabled())
            bot.callback(query(7, "admin:eta:off"), journal)
            self.assertTrue(journal.eta_enabled())
            bot.callback(query(123, "admin:recovery:on"), journal)
            self.assertTrue(ACRecovery(journal).enabled())
            bot.callback(query(123, "admin:eta:off"), journal)
            self.assertFalse(journal.eta_enabled())
            journal.db.close()

    def test_low_battery_thresholds_no_duplicates_and_wording(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            for step, percent in enumerate((16, 15, 15, 14, 10, 10, 5, 2, 1, 1, 0)):
                journal.observe(1000+step*150,
                    {"battery": percent, "ups": False, "ac": True, "load": 220}, 2)
            rows = journal.db.execute(
                "SELECT id,at,kind,battery,load,duration FROM events WHERE kind LIKE 'battery_low_%' ORDER BY id"
            ).fetchall()
            self.assertEqual([row[2] for row in rows],
                ["battery_low_15", "battery_low_10", "battery_low_5", "battery_low_2", "battery_low_1"])
            self.assertIn("Осталось 15%", journal.describe(rows[0]))
            self.assertIn("Остался 1%", journal.describe(rows[-1]))
            self.assertIn(STATION_NAME, journal.describe(rows[-1]))
            workbook = load_workbook(io.BytesIO(journal.export()))
            self.assertEqual(workbook.active.max_row, 6)
            journal.db.close()

    def test_low_battery_jump_persistence_and_telemetry_gap(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            sample = {"battery": 3, "ups": False, "ac": True, "load": 220}
            journal = Journal(path, "Europe/Moscow", True)
            journal.observe(1000, sample, 2)
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", True)
            journal.observe(1150, None, 2)
            journal.observe(1300, sample, 2)
            journal.observe(1450, dict(sample, battery=2), 2)
            rows = journal.db.execute(
                "SELECT kind,battery FROM events WHERE kind LIKE 'battery_low_%' ORDER BY id").fetchall()
            self.assertEqual(rows, [("battery_low_5", 3), ("battery_low_2", 2)])
            journal.db.close()

    def test_low_battery_requires_battery_operation_and_resets_next_cycle(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            full = {"battery": 15, "ups": False, "ac": True, "load": 220}
            for step, invalid in enumerate((dict(full, ups=True), dict(full, ac=False),
                    dict(full, ups=None), dict(full, battery=None), dict(full, battery=-1),
                    dict(full, battery=101), dict(full, battery=float("nan")))):
                journal.observe(1000+step*150, invalid, 2)
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind LIKE 'battery_low_%'").fetchone()[0], 0)
            journal.observe(2200, full, 2)
            journal.observe(2350, dict(full, battery=16), 2)
            journal.observe(2500, full, 2)
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind LIKE 'battery_low_%'").fetchone()[0], 1)
            journal.observe(2650, dict(full, ups=True), 2)
            journal.observe(2800, full, 2)
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind LIKE 'battery_low_%'").fetchone()[0], 2)
            journal.db.close()

    def test_low_battery_switch_persists_and_cancels_pending(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", True)
            sample = {"battery": 15, "ups": False, "ac": True, "load": 220}
            journal.observe(1000, sample, 2)
            journal.set_low_battery_enabled(False)
            self.assertEqual(journal.db.execute(
                "SELECT pending FROM events WHERE kind='battery_low_15'").fetchone()[0], 0)
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", True)
            self.assertFalse(journal.low_battery_enabled())
            journal.observe(1150, dict(sample, battery=10), 2)
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind LIKE 'battery_low_%'").fetchone()[0], 1)
            journal.set_low_battery_enabled(True)
            journal.observe(1300, dict(sample, battery=10), 2)
            self.assertEqual(journal.db.execute(
                "SELECT count(*) FROM events WHERE kind LIKE 'battery_low_%'").fetchone()[0], 2)
            journal.db.close()

    def test_low_battery_setting_only_owner_can_change(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            bot = Telegram("test:placeholder", 123)
            access = bot.access(journal)
            access.accept(access.create_invite(), 7, "Guest")
            calls = []
            bot.call = lambda method, params, document=None: calls.append((method, params))
            def query(actor, action):
                return {"id": "test", "data": action, "from": {"id": actor},
                        "message": {"chat": {"id": actor, "type": "private"}}}
            bot.callback(query(7, "admin:battery:off"), journal)
            self.assertTrue(journal.low_battery_enabled())
            self.assertEqual(calls[-1][0], "answerCallbackQuery")
            bot.callback(query(123, "admin:battery:off"), journal)
            self.assertFalse(journal.low_battery_enabled())
            self.assertIn("выключены", calls[-1][1]["text"])
            bot.callback(query(123, "admin:battery:on"), journal)
            self.assertTrue(journal.low_battery_enabled())
            journal.db.close()

    def test_expired_callback_does_not_block_queue_or_action(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            bot = Telegram("test:placeholder", 123)
            calls = []
            def fake_call(method, params, document=None):
                calls.append((method, params))
                if method == "getUpdates":
                    return [
                        {"update_id": 20, "callback_query": {
                            "id": "expired", "data": "admin:home", "from": {"id": 123},
                            "message": {"chat": {"id": 123, "type": "private"}}}},
                        {"update_id": 21, "message": {
                            "text": "📊 Состояние", "chat": {"id": 123, "type": "private"}}}]
                if method == "answerCallbackQuery":
                    raise TelegramError(method, 400)
            bot.call = fake_call
            bot.updates(journal)
            replies = [params for method, params in calls if method == "sendMessage"]
            self.assertEqual(len(replies), 2)
            self.assertIn("Управление доступом", replies[0]["text"])
            self.assertIn("первый замер", replies[1]["text"])
            self.assertEqual(journal.get("offset"), 22)
            journal.db.close()

    def test_terminal_callback_error_does_not_block_later_messages(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            bot = Telegram("test:placeholder", 123)
            sent = []
            def fake_call(method, params, document=None):
                if method == "getUpdates":
                    return [
                        {"update_id": 20, "callback_query": {
                            "id": "test", "data": "admin:home", "from": {"id": 123},
                            "message": {"chat": {"id": 123, "type": "private"}}}},
                        {"update_id": 21, "message": {
                            "text": "📊 Состояние", "chat": {"id": 123, "type": "private"}}}]
                if method == "sendMessage":
                    sent.append(params)
                    if len(sent) == 1:
                        raise TelegramError(method, 403)
            bot.call = fake_call
            bot.updates(journal)
            self.assertEqual(len(sent), 2)
            self.assertEqual(journal.get("offset"), 22)
            journal.db.close()

    def test_timed_access_expires_and_can_be_changed(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            access = Access(journal.db, 123)
            with patch("access.time.time", return_value=1000):
                token = access.create_invite(access_seconds=3600)
                self.assertTrue(access.accept(token, 7, "Guest"))
                self.assertEqual(access.expiry(7), 4600)
                self.assertTrue(access.allowed(7))
                self.assertTrue(access.subscribed(7))
                self.assertEqual(len(access.members()), 1)
                self.assertTrue(access.set_duration(7, 86400))
                self.assertEqual(access.expiry(7), 87400)
                self.assertFalse(access.set_duration(123, 3600))
            with patch("access.time.time", return_value=87400):
                self.assertFalse(access.allowed(7))
                self.assertFalse(access.subscribed(7))
                self.assertEqual(access.members(), [])
                self.assertFalse(access.set_duration(7, None))
                new_token = access.create_invite()
                self.assertTrue(access.accept(new_token, 7, "Guest"))
                self.assertIsNone(access.expiry(7))
                self.assertTrue(access.allowed(7))
            journal.db.close()

    def test_owner_invite_menu_and_timed_link(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            bot = Telegram("test:placeholder", 123)
            calls = []
            def fake_call(method, params, document=None):
                calls.append((method, params))
                if method == "getMe":
                    return {"username": "ExamplePecronBot"}
            bot.call = fake_call
            query = {"id": "owner-query", "from": {"id": 123},
                     "message": {"chat": {"id": 123, "type": "private"}}}
            bot.callback(dict(query, data="admin:invite"), journal)
            options = calls[-1][1]["reply_markup"]["inline_keyboard"]
            self.assertEqual(options[0][0]["callback_data"], "admin:create:3600")
            bot.callback(dict(query, data="admin:create:3600"), journal)
            self.assertIn("https://t.me/ExamplePecronBot?start=inv_", calls[-1][1]["text"])
            self.assertIn("1 час", calls[-1][1]["text"])
            self.assertEqual(journal.db.execute(
                "SELECT access_seconds FROM invitations").fetchone()[0], 3600)
            journal.db.close()

    def test_recipient_and_mime_for_binary_uploads(self):
        for method, content_type in (("sendPhoto", b"image/png"),
                                    ("sendDocument", b"spreadsheetml.sheet")):
            bot = Telegram("test:placeholder", 123)
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"ok":true,"result":{}}')) as mock:
                bot.call(method, {"chat_id": 7, "caption": "Отчёт"}, b"payload")
            payload = mock.call_args[0][0].data
            self.assertIn(b'name="chat_id"\r\n\r\n7\r\n', payload)
            self.assertIn(content_type, payload)
            self.assertIn(STATION_NAME.encode(), payload)

    def test_fact_is_italic_in_text_rich_messages_and_captions(self):
        from email import policy
        from email.parser import BytesParser

        bot = Telegram("test:placeholder", 123)
        bot._facts = ["Факт для Excel.", "Факт для графика.",
                      "Факт для карточки.", "Факт для сообщения."]
        main_text = "💡 Свет есть"
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(b'{"ok":true,"result":{}}')) as send:
            bot.send(main_text, bold=(0, len(main_text)))
            plain = json.loads(send.call_args[0][0].data)
            self.assertTrue(plain["text"].startswith(main_text+"\n\nИнтересный факт:\n"))
            self.assertEqual([entity["type"] for entity in plain["entities"]], ["bold", "italic"])
            italic = plain["entities"][-1]
            self.assertEqual(italic["type"], "italic")
            raw = plain["text"].encode("utf-16-le")
            self.assertTrue(raw[italic["offset"]*2:].decode("utf-16-le").startswith("Интересный факт:"))

            bot.send(main_text+"\nСвета не было: 7 мин.", power_heading=True, power_emoji=("💡", "123"))
            rich = json.loads(send.call_args[0][0].data)["rich_message"]["blocks"]
            self.assertEqual(rich[0]["text"][0]["type"], "custom_emoji")
            self.assertEqual(rich[-1]["text"], [
                "Света не было: 7 мин.", "\n\n",
                {"type": "italic", "text": "Интересный факт:\nФакт для карточки."},
            ])

            for method in ("sendPhoto", "sendDocument"):
                bot.call(method, {"chat_id": 123, "caption": "📈 Отчёт"}, b"payload")
                request = send.call_args[0][0]
                header = "Content-Type: " + request.get_header("Content-type") + "\r\n\r\n"
                form = BytesParser(policy=policy.default).parsebytes(header.encode()+request.data)
                fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                          for part in form.iter_parts()}
                self.assertIn("\n\nИнтересный факт:\n", fields["caption"].decode())
                entities = json.loads(fields["caption_entities"])
                self.assertEqual([entity["type"] for entity in entities], ["italic"])

    def test_fact_does_not_truncate_full_telegram_caption(self):
        bot = Telegram("test:placeholder", 123)
        caption = {"caption": "x"*1024}
        self.assertEqual(bot._with_fact("sendDocument", caption), caption)

    def test_delivery_retry_does_not_duplicate_successful_recipients(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            bot = Telegram("test:placeholder", 123)
            access = bot.access(journal)
            access.accept(access.create_invite(now=100), 7, "Guest", now=100)
            with journal.db:
                journal.event("power_lost", 200, {"battery": 70, "load": 250})
            calls = []
            def fake_call(method, params, document=None):
                calls.append(params["chat_id"])
                if calls == [123]:
                    raise TelegramError(method, 500)
            bot.call = fake_call
            with patch("bot.time.time", return_value=300):
                bot.deliver(journal)
            self.assertEqual(calls, [123, 7])
            with patch("bot.time.time", return_value=316):
                bot.deliver(journal)
            self.assertEqual(calls, [123, 7, 123])
            self.assertEqual(journal.db.execute("SELECT pending FROM events").fetchone()[0], 0)
            journal.db.close()

    def test_full_charge_auto_enable_persist_and_notify_once(self):
        full = {"battery": 100, "ups": True, "ac": True, "load": 230}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", False, True)
            journal.observe(1000, full, 2)
            journal.observe(1050, full, 2)
            self.assertEqual(journal.get("full_charge_count"), 1)
            journal.observe(1150, full, 2)
            self.assertFalse(journal.alerts)
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", False, True)
            journal.observe(1300, full, 2)
            self.assertTrue(journal.alerts)
            self.assertTrue(journal.get("full_charge_verified"))
            self.assertEqual(list(journal.db.execute("select kind from events")), [("monitoring_enabled",)])
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", False, True)
            self.assertTrue(journal.alerts)
            journal.observe(1450, full, 2)
            journal.observe(1600, dict(full, ups=False, battery=99), 2)
            journal.observe(1750, full, 2)
            self.assertEqual(list(journal.db.execute("select kind from events")),
                             [("monitoring_enabled",), ("power_lost",), ("power_restored",)])
            self.assertIn("🔴 Электроснабжение отключено", journal.history())
            journal.db.close()

    def test_calibration_resets_without_valid_grid_or_data(self):
        full = {"battery": 100, "ups": True, "ac": True, "load": 230}
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False, True)
            for sample in (None, dict(full, ups=False), dict(full, ac=False), dict(full, battery=99)):
                journal.observe(1000, full, 2)
                journal.observe(1150, sample, 2)
                self.assertEqual(journal.get("full_charge_count"), 0)
                self.assertFalse(journal.alerts)
            journal.db.close()

    def test_online_status_from_device_list(self):
        pecron = Pecron({"product_key": "pk", "device_key": "device"})
        body = {"code": 200, "data": {"list": [
            {"productKey": "pk", "deviceKey": "DEVICE", "onlineStatus": 1}
        ]}}
        with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
            self.assertIs(pecron.online("fake-token", {"base_url": "https://example.invalid"}), True)
        body["data"]["list"][0]["onlineStatus"] = 0
        with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
            self.assertIs(pecron.online("fake-token", {"base_url": "https://example.invalid"}), False)
        with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"code":401}')):
            with self.assertRaises(ValueError):
                pecron.online("fake-token", {"base_url": "https://example.invalid"})

    def test_outage_restart_gap_and_excel(self):
        on = snapshot({"ups_status_hm": True, "ac_switch_hm": True,
                       "battery_percentage": 82, "total_output_power": 200})
        off = dict(on, ups=False, battery=75)
        with tempfile.TemporaryDirectory() as work:
            db = Path(work)/"test.sqlite3"
            j = Journal(db, "Europe/Moscow", True)
            j.observe(100, on, 2)
            j.observe(250, off, 2)
            j.observe(300, off, 2)
            j.db.close()
            j = Journal(db, "Europe/Moscow", True)
            j.observe(400, on, 2)
            workbook = load_workbook(io.BytesIO(j.export()))
            sheet = workbook.active
            rows = list(sheet.values)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[2][-1], 150)
            self.assertEqual(rows[1][3], 75)
            self.assertEqual(rows[1][0].hour, 3)
            self.assertEqual(sheet.freeze_panes, "A2")
            self.assertEqual(sheet.auto_filter.ref, "A1:F3")
            j.observe(550, off, 2)
            j.observe(700, None, 2)
            j.observe(850, off, 2)
            j.observe(1000, on, 2)
            self.assertIn("Зафиксированное время без сети: 0 ч 7 мин 30 с", j.history())
            self.assertIn("Был перерыв связи", j.history())
            j.observe(1150, None, 2)
            j.observe(1300, None, 2)
            self.assertIn("Свежие показания недоступны", j.status())
            j.observe(1450, on, 2)
            self.assertIn("Связь со станцией восстановлена", j.history())
            j.db.close()

    def test_export_access_and_disabled_power_alerts(self):
        with tempfile.TemporaryDirectory() as work:
            j = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            j.observe(1, {"ups": True, "ac": True}, 2)
            j.observe(2, {"ups": False, "ac": True}, 2)
            self.assertEqual(j.history(), "Журнал пока пуст.")
            bot = Telegram("test:placeholder", 123)
            calls = []
            def fake_call(method, params, document=None):
                calls.append((method, document))
                if method == "getUpdates":
                    return [
                        {"update_id": 1, "message": {"text": "/export", "chat": {"id": 7, "type": "private"}}},
                        {"update_id": 2, "message": {"text": "/export", "chat": {"id": 123, "type": "group"}}},
                        {"update_id": 3, "message": {"text": "📥 Экспорт Excel", "chat": {"id": 123, "type": "private"}}},
                    ]
            bot.call = fake_call
            bot.updates(j)
            self.assertEqual([method for method, _ in calls], ["getUpdates", "sendMessage", "sendDocument"])
            workbook = load_workbook(io.BytesIO(calls[2][1]))
            self.assertEqual(workbook.active.max_row, 1)
            self.assertEqual(workbook.active["A1"].value, "Дата и время")
            self.assertEqual(j.get("offset"), 4)
            j.db.close()

    def test_buttons_and_help(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            bot = Telegram("test:placeholder", 123)
            calls = []
            def fake_call(method, params, document=None):
                calls.append((method, params))
                if method == "getUpdates":
                    return [{"update_id": i, "message": {"text": text, "chat": {"id": 123, "type": "private"}}}
                            for i, text in enumerate(("/start", "📊 Состояние", "📒 Журнал"), 1)]
            bot.call = fake_call
            bot.updates(journal)
            replies = [params for method, params in calls if method == "sendMessage"]
            self.assertEqual(len(replies), 3)
            self.assertNotIn("/status", replies[0]["text"])
            self.assertIn(["📈 Статистика", "📥 Экспорт Excel"], replies[0]["reply_markup"]["keyboard"])
            self.assertEqual(replies[0]["reply_markup"]["keyboard"][-1], ["⚙️ Админка"])
            self.assertTrue(replies[0]["reply_markup"]["is_persistent"])
            self.assertIn("первый замер", replies[1]["text"])
            self.assertEqual(replies[2]["text"], "Журнал пока пуст.")
            journal.db.close()

    def test_invites_single_use_expiration_revoke_and_persistence(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"test.sqlite3"
            journal = Journal(path, "Europe/Moscow", False)
            access = Access(journal.db, 123)
            token = access.create_invite(now=1000)
            self.assertTrue(access.allowed(123))
            self.assertFalse(access.allowed(7))
            self.assertNotEqual(journal.db.execute("SELECT digest FROM invitations").fetchone()[0], token)
            self.assertFalse(access.accept("wrong", 7, "User", now=1100))
            self.assertTrue(access.accept(token, 7, "User", now=1100))
            self.assertFalse(access.accept(token, 8, "Other", now=1101))
            self.assertTrue(access.allowed(7))
            expired = access.create_invite(now=1000)
            self.assertFalse(access.accept(expired, 8, "Other", now=87400))
            canceled = access.create_invite(now=2000)
            access.cancel_invites()
            self.assertFalse(access.accept(canceled, 8, "Other", now=2100))
            journal.db.close()
            journal = Journal(path, "Europe/Moscow", False)
            access = Access(journal.db, 123)
            self.assertTrue(access.allowed(7))
            self.assertFalse(access.revoke(123))
            self.assertTrue(access.revoke(7))
            self.assertFalse(access.allowed(7))
            self.assertFalse(access.subscribed(7))
            self.assertFalse(access.accept(token, 7, "User", now=2200))
            journal.db.close()

    def test_guest_routes_and_admin_callback_authorization(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", False)
            bot = Telegram("test:placeholder", 123)
            access = bot.access(journal)
            access.accept(access.create_invite(), 7, "Guest")
            calls = []
            def fake_call(method, params, document=None):
                calls.append((method, params, document))
                if method == "getUpdates":
                    return [{"update_id": 1, "message": {"text": "📥 Экспорт Excel",
                             "chat": {"id": 7, "type": "private"}, "from": {"id": 7}}}]
            bot.call = fake_call
            bot.updates(journal)
            self.assertEqual(calls[-1][0], "sendDocument")
            self.assertEqual(calls[-1][1]["chat_id"], 7)
            self.assertTrue(calls[-1][2].startswith(b"PK"))
            calls.clear()
            for actor, chat_type, chat_id in ((7, "private", 7), (8, "private", 8),
                                               (123, "group", 123), (7, "private", 123)):
                bot.callback({"id": "q", "data": "admin:invite", "from": {"id": actor},
                              "message": {"chat": {"id": chat_id, "type": chat_type}}}, journal)
            self.assertTrue(all(method == "answerCallbackQuery" for method, _, _ in calls))
            self.assertEqual(journal.db.execute("SELECT count(*) FROM invitations").fetchone()[0], 1)
            access.revoke(7)
            calls.clear()
            bot.updates(journal)
            self.assertFalse(any(method == "sendDocument" for method, _, _ in calls))
            journal.db.close()

    def test_notification_fanout_blocked_and_revoked_users(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            bot = Telegram("test:placeholder", 123)
            access = bot.access(journal)
            for uid in (7, 8, 9):
                access.accept(access.create_invite(now=100), uid, f"Guest {uid}", now=100)
            access.revoke(9)
            with journal.db:
                journal.event("power_lost", 200, {"battery": 70, "load": 250})
            sent = []
            def fake_call(method, params, document=None):
                sent.append(params["chat_id"])
                if params["chat_id"] == 8:
                    raise TelegramError(method, 403)
            bot.call = fake_call
            bot.deliver(journal)
            self.assertEqual(sent, [123, 7, 8])
            self.assertFalse(access.subscribed(8))
            self.assertEqual(journal.db.execute("SELECT pending FROM events").fetchone()[0], 0)
            bot.deliver(journal)
            self.assertEqual(sent, [123, 7, 8])
            journal.db.close()

    def test_statistics_overlap_samples_and_chart(self):
        # Keep the entire report window after the Unix epoch for Windows.
        start = 1_700_000_000
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            try:
                with journal.db:
                    journal.event("power_lost", start + 1200)
                    journal.event("power_restored", start + 1800, duration=600)
                    journal.db.execute("INSERT INTO samples VALUES (?,?,?,?)", (start + 1400, 75, 0, 200))
                    journal.db.execute("INSERT INTO samples VALUES (?,?,?,?)", (start + 1600, 72, 0, 250))
                report = summary(journal, 1, now=start + 2000)
                self.assertIn("Отключений в периоде: 1", report)
                self.assertIn("0 ч 10 мин", report)
                self.assertIn("Замеров для графиков: 2", report)
                self.assertTrue(chart(journal, 1, now=start + 2000).startswith(b"\x89PNG"))
                self.assertTrue(chart(journal, 7, now=start + 2000).startswith(b"\x89PNG"))
            finally:
                journal.db.close()

    def test_statistics_counts_battery_runtime_separately_from_outage(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            grid = {"ups": True, "ac": True, "ac_voltage": 220, "battery": 100, "input": 0, "load": 250}
            battery = dict(grid, ups=False, battery=70)
            with journal.db:
                journal.event("power_lost", 100)
                journal.event("power_restored", 700, duration=600,
                              outage={"start": 100, "end": 700, "uncertain": True})
                journal.db.executemany("INSERT INTO samples VALUES (?,?,?,?)",
                                       [(100, 90, 0, 230), (250, 80, 0, 0), (400, 80, 0, 0)])
            journal.observe(1000, grid, 3)
            journal.observe(1150, battery, 3)
            journal.observe(1300, battery, 3)
            journal.observe(1450, dict(battery, ac=False, ac_voltage=0, load=0), 3)
            journal.observe(1600, None, 3, failure="offline")
            journal.observe(1900, grid, 3)
            data = report(journal, 1, 2000, 150)
            self.assertEqual(totals(data), 1350)
            self.assertEqual(data.battery_seconds, 450)
            self.assertEqual([(e.battery_seconds, e.estimated) for e in data.episodes],
                             [(150, True), (300, False)])
            journal.db.close()

    def test_non_finite_values(self):
        self.assertIsNone(number(float("nan")))
        self.assertIsNone(number(float("inf")))

    def test_outage_notifications_do_not_mention_poll_interval(self):
        with tempfile.TemporaryDirectory() as work:
            journal = Journal(Path(work)/"test.sqlite3", "Europe/Moscow", True)
            journal.event("power_lost", 1000)
            journal.event("power_restored", 1600, duration=600)
            for kind in ("power_lost", "power_restored"):
                row = journal.db.execute(
                    "SELECT id,at,kind,battery,load,duration FROM events WHERE kind=?", (kind,)).fetchone()
                message = journal.describe(row)
                self.assertNotIn("Время фиксируется по опросу станции", message)
                self.assertNotIn("2,5 минуты", message)
            journal.db.close()


if __name__ == "__main__":
    unittest.main()
