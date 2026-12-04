"""Approximate time-to-empty/full from station telemetry, with clear unknowns."""
import math


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def telemetry(data, sample):
    pack = data.get("host_packet_data_jdb")
    pack = pack if isinstance(pack, dict) else {}
    current = number(pack.get("host_packet_current"))
    charge_status = number(pack.get("host_packet_status"))
    battery = number(sample.get("battery"))
    ac_input = number(sample.get("input")) or 0
    charge_minutes = number(data.get("remain_charging_time"))
    valid_charge_eta = charge_minutes is not None and 0 < charge_minutes <= 43200
    # The host current can be zero while an attached pack is still charging.
    # Prefer the station-wide charging estimate when there is measured AC input.
    if battery is not None and battery < 100 and ac_input > 0 and valid_charge_eta:
        mode = "charge"
    elif (sample.get("ups") is False and (sample.get("load") or 0) > 0
          and ac_input <= 0 and (current is None or current <= 0.2)):
        mode = "discharge"
    elif current is not None:
        mode = "charge" if current > 0.2 else "discharge" if current < -0.2 else "idle"
    elif charge_status == 1:
        mode = "charge"
    elif sample.get("ups") is False and (sample.get("load") or 0) > 0:
        mode = "discharge"
    elif sample.get("ups") is True and ac_input > 0 and (battery or 0) < 100:
        mode = "charge"
    else:
        mode = "unknown"
    if mode in {"idle", "charge"} and battery == 100:
        mode = "full"
    # E1500LFP can also report its active estimate in remain_time.
    minutes = charge_minutes if mode == "charge" and valid_charge_eta else number(data.get("remain_time"))
    if mode not in {"charge", "discharge"} or minutes is None or not 0 < minutes <= 43200:
        minutes = None
    return {"eta_mode": mode, "eta_minutes": minutes}


def duration_text(minutes):
    hours, rest = divmod(minutes, 60)
    if hours:
        return f"{hours} ч {rest} мин" if rest else f"{hours} ч"
    return f"{rest} мин"


def backup_description(capacity_wh, battery_percent, load_watts, *, idle_draw_w=None, on_battery=False):
    capacity, battery, load = map(number, (capacity_wh, battery_percent, load_watts))
    if capacity is None or capacity <= 0 or battery is None or not 0 <= battery <= 100:
        return None
    title = "🔋 Осталось от АКБ:" if on_battery else "🔋 Если свет отключится:"
    if load is None or load < 0:
        return f"{title} для оценки нужна нагрузка."
    if idle_draw_w is None and load < 30:
        return f"{title} нагрузка слишком мала для надёжной оценки."
    # Separate the estimated idle drain from measured output and conversion losses.
    battery_draw = load / 0.85 + (idle_draw_w or 0)
    minutes = capacity * battery / 100 / battery_draw * 60
    conditions = "без нагрузки, с включённым AC" if load == 0 else f"при {load:g} Вт"
    if battery == 0:
        return f"{title} заряд исчерпан."
    if minutes < 1:
        return f"{title} меньше минуты {conditions}."
    if minutes >= 1440:
        days, hours = divmod(int(minutes / 60), 24)
        duration = f"{days} дн {hours} ч" if hours else f"{days} дн"
    else:
        rounded = math.floor(minutes / 5) * 5 if minutes >= 5 else int(minutes)
        duration = duration_text(rounded)
    return f"{title} ≈ {duration} {conditions}."


def describe(mode, minutes, stale=False):
    prefix = "⏳ Последняя оценка: " if stale else "⏳ "
    if mode == "full":
        return prefix+"аккумулятор полностью заряжен."
    if mode not in {"charge", "discharge"} or minutes is None:
        return prefix+"оценка оставшегося времени пока недоступна."
    minutes = number(minutes)
    if minutes is None or minutes < 0:
        return prefix+"оценка оставшегося времени пока недоступна."
    target = "До полного заряда" if mode == "charge" else "До разряда"
    return prefix+f"{target}: ≈ {duration_text(max(1, math.ceil(minutes)))}."
