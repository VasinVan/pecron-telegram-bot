"""Opt-in AC recovery after an observed low-battery shutdown.

Only restores a previously running AC output; never touches DC or voltage settings.
Cloud acceptance is not success: a later measurement must confirm AC and voltage.
"""
import time


class ACRecovery:
    MIN_CHARGE = 3
    MIN_INPUT = 20
    MAX_ATTEMPTS = 3
    MAX_JOB_AGE = 86400

    def __init__(self, journal, identity=None):
        self.journal = journal
        if identity is not None:
            with journal.db:
                if journal.get("ac_recovery_device") != identity:
                    if journal.get("ac_recovery_device") is not None:
                        journal.put("ac_recovery_enabled", False)
                    self.clear()
                    journal.put("ac_recovery_last_on", None)
                    journal.put("ac_recovery_device", identity)

    def enabled(self):
        return self.journal.get("ac_recovery_enabled", False) is True

    def clear(self):
        self.journal.put("ac_recovery_job", None)

    def set_enabled(self, enabled, now=None):
        now = int(time.time()) if now is None else now
        j = self.journal
        with j.db:
            j.put("ac_recovery_enabled", bool(enabled))
            if not enabled:
                self.clear()
                j.put("ac_recovery_last_on", None)
            else:
                latest = j.get("latest")
                if latest and 0 <= now-latest[0] <= 600 and latest[1].get("ac") is True:
                    j.put("ac_recovery_last_on", {"at": latest[0], "sample": latest[1]})

    @staticmethod
    def number(value):
        import math
        try:
            value = float(value)
            return value if math.isfinite(value) else None
        except (ValueError, TypeError):
            return None

    def arm(self, now, reason):
        job = {"armed_at": now, "reason": reason, "charging_count": 0,
               "charging_last": 0, "attempts": 0, "last_attempt": 0}
        self.journal.put("ac_recovery_job", job)
        return job

    def fail(self, now, sample):
        self.journal.event("ac_restore_failed", now, sample)
        self.clear()
        self.journal.put("ac_recovery_last_on", None)

    def tick(self, now, sample, turn_on, *, allow_arm=True):
        j = self.journal
        if not self.enabled():
            return
        should_send = False
        with j.db:
            job = j.get("ac_recovery_job")
            remembered = j.get("ac_recovery_last_on")
            recent_low_on = False
            if remembered:
                old = remembered["sample"]
                old_charge = self.number(old.get("battery"))
                recent_low_on = (0 <= now-remembered["at"] <= 600 and old.get("ac") is True
                                 and old.get("ups") is False and old_charge is not None
                                 and 0 <= old_charge <= 10)
            if not job:
                if sample is None:
                    if recent_low_on and allow_arm:
                        job = self.arm(now, "offline_after_low_battery")
                    else:
                        return
                else:
                    battery = self.number(sample.get("battery"))
                    if sample.get("ac") is True:
                        if battery is not None and 0 <= battery <= 100:
                            j.put("ac_recovery_last_on", {"at": now, "sample": sample})
                        return
                    if (sample.get("ac") is False and battery is not None
                            and 0 <= battery <= 1 and recent_low_on):
                        job = self.arm(now, "ac_off_at_empty_battery")
                    else:
                        # An ordinary manual AC-off must never be undone.
                        j.put("ac_recovery_last_on", None)
                        return
            if now-job["armed_at"] > self.MAX_JOB_AGE:
                self.fail(now, sample)
                return
            if sample is None:
                job["charging_count"] = 0
                j.put("ac_recovery_job", job)
                return
            if sample.get("ac") is True:
                voltage = self.number(sample.get("ac_voltage"))
                if not job["attempts"]:
                    # The station recovered itself or never actually shut down.
                    self.clear()
                    j.put("ac_recovery_last_on", {"at": now, "sample": sample})
                elif voltage is not None and 180 <= voltage <= 260:
                    j.event("ac_restore_done", now, sample)
                    self.clear()
                    j.put("ac_recovery_last_on", {"at": now, "sample": sample})
                elif now-job["last_attempt"] >= 600:
                    self.fail(now, sample)
                return
            if job["attempts"] >= self.MAX_ATTEMPTS:
                if now-job["last_attempt"] >= 120:
                    self.fail(now, sample)
                return
            battery = self.number(sample.get("battery"))
            ac_input = self.number(sample.get("input"))
            charging = (sample.get("ac") is False and battery is not None
                        and self.MIN_CHARGE <= battery <= 100 and ac_input is not None
                        and ac_input >= self.MIN_INPUT)
            if not charging:
                job["charging_count"] = 0
                j.put("ac_recovery_job", job)
                return
            if now-job["charging_last"] >= 120:
                count = job["charging_count"] if now-job["charging_last"] <= 450 else 0
                previous_charge = job.get("charging_battery")
                if count == 0 or (previous_charge is not None and battery > previous_charge):
                    job["charging_count"] = count+1
                job["charging_last"] = now
                job["charging_battery"] = battery
            if (job["charging_count"] >= 2 and now-job["last_attempt"] >= 150):
                job["attempts"] += 1
                job["last_attempt"] = now
                # Persist BEFORE the network request: crash/restart cannot cause
                # an unlimited burst of commands. Result is verified next poll.
                j.event("ac_restore_command", now, sample)
                should_send = True
            j.put("ac_recovery_job", job)
        if should_send:
            try:
                accepted = turn_on()
            except Exception as error:
                import logging
                logging.warning("Команда восстановления AC: %s", type(error).__name__)
                accepted = False
            with j.db:
                job = j.get("ac_recovery_job")
                if job:
                    job["cloud_accepted"] = accepted is True
                    j.put("ac_recovery_job", job)
