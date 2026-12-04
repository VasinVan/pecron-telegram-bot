"""Per-pack telemetry and measured discharge history for Pecron."""

import io
import math
from datetime import datetime


def fields(value):
    if isinstance(value, dict):
        value = value.get('value', value)
    if not isinstance(value, list):
        return value if isinstance(value, dict) else {}
    return {str(entry.get('id')): entry.get('value') for entry in value if isinstance(entry, dict)}


def numeric(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def read_field(values, name, field_id):
    return numeric(values.get(name, values.get(str(field_id))))


def reading(values, names, ids):
    values = fields(values)
    percent, voltage, current, temperature = [read_field(values, name, i) for name, i in zip(names, ids)]
    return {
        'percent': percent if percent is not None and 0 <= percent <= 100 else None,
        'voltage': voltage if voltage is not None and voltage > 0 else None,
        'current': current,
        'temperature': temperature,
    }


def telemetry(data, expansion):
    packs = {}
    if isinstance(data.get('host_packet_data_jdb'), (dict, list)):
        host = reading(data['host_packet_data_jdb'],
                       ('host_packet_electric_percentage', 'host_packet_voltage',
                        'host_packet_current', 'host_packet_temp'), (1, 2, 3, 4))
        if host['voltage'] is not None or host['percent'] is not None:
            packs['main'] = host

    slots = data.get('charging_pack_data_jdb')
    if isinstance(slots, dict):
        slots = slots.get('value')
    if expansion is not False and isinstance(slots, list):
        statuses = []
        for index, slot in enumerate(slots):
            values = fields(slot)
            status = read_field(values, 'charging_pack_status', 2)
            statuses.append(status)
            if status not in {0, 1, 2, 3}:
                continue
            slot_number = read_field(values, 'charging_pack_num', 1)
            key = str(int(slot_number)) if slot_number is not None and slot_number.is_integer() and slot_number >= 0 else str(index)
            if key in packs:
                key = f'{key}/{index}'
            packs[key] = reading(values, ('charging_pack_battery', 'charging_pack_voltage',
                                          'charging_pack_current', 'charging_pack_temp'), (6, 3, 4, 5))
        if any(key != 'main' for key in packs):
            expansion = True
        elif expansion is None and statuses and all(status == 4 for status in statuses):
            expansion = False
    return packs, expansion


def pack_name(slot):
    return 'Встроенная АКБ' if slot == 'main' else f'Доп. АКБ #{slot}'


def reading_text(pack):
    values = [f'{round(pack[key], digits):g}{unit}' for key, unit, digits in
              (('percent', '%', 1), ('voltage', ' В', 1), ('current', ' А', 2), ('temperature', ' °C', 1))
              if pack.get(key) is not None]
    return ' · '.join(values) or 'показаний нет'


class BatteryHistory:
    def __init__(self, db, station, poll_seconds, base_capacity, full_capacity):
        self.db = db
        self.station = station
        self.max_gap = int(poll_seconds * 1.5 + 15)
        self.base_capacity = base_capacity
        self.extra_capacity = (full_capacity - base_capacity if full_capacity and base_capacity else None)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS battery_samples (
                station TEXT, slot TEXT, at INTEGER, percent REAL, voltage REAL,
                current REAL, temperature REAL, PRIMARY KEY(station, slot, at)
            );
            CREATE INDEX IF NOT EXISTS battery_samples_at ON battery_samples(at);
            CREATE TABLE IF NOT EXISTS battery_discharge (
                station TEXT, slot TEXT, start INTEGER, through INTEGER, wh REAL, seconds INTEGER,
                PRIMARY KEY(station, slot)
            );
        ''')

    def name(self, slot, single_extra):
        if self.base_capacity == 3072 and self.extra_capacity == 3840:
            if slot == 'main':
                return 'F3000LFP'
            if single_extra:
                return f'EP3800 (слот #{slot})'
        return pack_name(slot)

    def observe(self, now, sample, previous):
        packs = sample.get('battery_packs', {})
        elapsed = now - previous[0] if previous else 0
        prior_packs = previous[1].get('battery_packs', {}) if 0 < elapsed <= self.max_gap else {}
        for slot, pack in packs.items():
            self.db.execute('INSERT OR IGNORE INTO battery_samples VALUES (?,?,?,?,?,?,?)',
                            (self.station, slot, now, pack['percent'], pack['voltage'],
                             pack['current'], pack['temperature']))
            prior = prior_packs.get(slot)
            if not prior or any(reading.get(key) is None for reading in (prior, pack)
                                for key in ('current', 'voltage')):
                continue
            # Pecron signed current is negative during discharge.
            watts = sum(r['voltage'] * max(0, -r['current']) for r in (prior, pack)) / 2
            self.db.execute('''
                INSERT INTO battery_discharge VALUES (?,?,?,?,?,?)
                ON CONFLICT(station, slot) DO UPDATE SET through=excluded.through,
                    wh=wh+excluded.wh, seconds=seconds+excluded.seconds
                WHERE excluded.through>battery_discharge.through
            ''', (self.station, slot, previous[0], now, watts * elapsed / 3600, elapsed))
        self.db.execute('DELETE FROM battery_samples WHERE at<?', (now-90*86400,))

    def totals(self, label_time):
        rows = list(self.db.execute('''SELECT slot, start, through, wh, seconds FROM battery_discharge
                                     WHERE station=? ORDER BY slot!='main', slot''', (self.station,)))
        if not rows:
            return ['Пока недостаточно замеров тока и напряжения.']
        single_extra = sum(row[0] != 'main' for row in rows) == 1
        lines = ['Разряд и эквивалентные полные циклы · расчёт по телеметрии',
                 'Счётчик BMS не доступен через используемые данные. Пропуски не учитываются.']
        for slot, start, through, wh, seconds in rows:
            capacity = self.base_capacity if slot == 'main' else self.extra_capacity if single_extra else None
            cycles = f' · ≈ {wh/capacity:.3f} экв. цикла' if capacity and capacity > 0 else ''
            coverage = min(100, round(100 * seconds / (through - start))) if through > start else 0
            lines.append(f'{self.name(slot, single_extra)}: {wh/1000:.3f} кВт·ч{cycles}\n'
                         f'С {label_time(start)} по {label_time(through)} · покрытие {coverage}%')
        return lines

    def chart(self, now, zone):
        rows = self.db.execute('''SELECT slot, at, percent, voltage, current, temperature
                                 FROM battery_samples WHERE station=? AND at BETWEEN ? AND ?
                                 ORDER BY slot, at''', (self.station, now-86400, now)).fetchall()
        if not rows:
            return None
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.dates import DateFormatter
        from matplotlib.figure import Figure

        figure = Figure(figsize=(10, 7), dpi=125, layout='constrained')
        FigureCanvasAgg(figure)
        axes = figure.subplots(2, 2, sharex=True).flat
        figure.suptitle('Аккумуляторы · последние 24 часа · местное время')
        slots = sorted({row[0] for row in rows}, key=lambda key: (key != 'main', key))
        single_extra = sum(slot != 'main' for slot in slots) == 1
        for index, (axis, caption) in enumerate(zip(axes, ('Заряд, %', 'Напряжение, В', 'Ток, А', 'Температура, °C')), 2):
            axis.set_title(caption, loc='left')
            axis.grid(alpha=.22)
            axis.xaxis.set_major_formatter(DateFormatter('%H:%M', tz=zone))
            for slot in slots:
                points = [(row[1], row[index]) for row in rows if row[0] == slot]
                if not any(value is not None for _, value in points):
                    continue
                times, values = [], []
                for stamp, value in points:
                    if times and stamp - times[-1].timestamp() > self.max_gap:
                        times.append(datetime.fromtimestamp(stamp, zone))
                        values.append(None)
                    times.append(datetime.fromtimestamp(stamp, zone))
                    values.append(value)
                axis.plot(times, values, '.-', markersize=3, label=self.name(slot, single_extra))
            if axis.lines:
                axis.legend(loc='best', fontsize=8)
        output = io.BytesIO()
        figure.savefig(output, format='png')
        return output.getvalue()
