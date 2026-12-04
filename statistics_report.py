"""Read-only outage and telemetry reports in the station's local time."""
from __future__ import annotations

import io
import os
import time
from dataclasses import dataclass
from datetime import datetime, time as local_time, timedelta
from pathlib import Path

from branding import STATION_NAME


def bounds(journal, period, now):
    if period in (1, 7):
        return now-period*86400, now, "Последние сутки" if period == 1 else "Последние 7 дней"
    start = datetime.combine(period, local_time.min, journal.zone)
    end = datetime.combine(period+timedelta(days=1), local_time.min, journal.zone)
    return int(start.timestamp()), min(now, int(end.timestamp())), period.strftime("%d.%m.%Y")


def outages(journal, start, end):
    """Return overlapping intervals using the observed restoration, when known."""
    intervals = []
    for recorded, duration, lost, restored, uncertain in journal.db.execute("""
        SELECT at,duration,outage_start,outage_end,outage_uncertain FROM events
        WHERE kind='power_restored' AND COALESCE(outage_end,at)>=?
        ORDER BY COALESCE(outage_end,at), id
    """, (start,)):
        restored = recorded if restored is None else restored
        if lost is None and duration is not None:
            lost = restored-duration
        if (lost is None and start <= restored < end) or (lost is not None and lost < end and restored > start):
            intervals.append((lost, restored, recorded, bool(uncertain)))
    lost = journal.get("outage_since")
    if journal.get("grid") is False and lost is not None and lost < end:
        uncertain = bool(journal.get("gap") or journal.get("outage_observation_gap"))
        intervals.append((lost, None, None, uncertain))
    return intervals


def duration_text(seconds):
    if seconds is None:
        return "нет данных"
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return (f"{hours} ч " if hours else "") + f"{minutes} мин" + (f" {seconds} с" if seconds else "")


@dataclass
class Episode:
    lost: int | None
    restored: int | None
    confirmed: int | None
    uncertain: bool
    active_span: tuple | None
    battery_seconds: int | None = None
    estimated: bool = False


@dataclass
class Report:
    start: int
    end: int
    label: str
    episodes: list
    rows: list
    segments: list
    battery_seconds: int | None
    estimated: bool


def report(journal, period, now, poll_seconds):
    start, end, label = bounds(journal, period, now)
    latest = journal.get("latest")
    episodes = []
    for lost, restored, confirmed, uncertain in outages(journal, start, end):
        observed_end = restored
        if restored is None and latest:
            observed_end = journal.get("outage_city_confirmed") or latest[0]
        right = min(end, observed_end) if observed_end is not None else end
        span = (max(start, lost), right) if lost is not None and right > max(start, lost) else None
        episodes.append(Episode(lost, restored, confirmed, uncertain, span))

    rows = journal.db.execute("""
        SELECT samples.at,battery,load,input,sample_supply.mode FROM samples
        LEFT JOIN sample_supply USING (at)
        WHERE samples.at BETWEEN ? AND ? ORDER BY samples.at
    """, (start-poll_seconds*2, min(now, end+poll_seconds*2))).fetchall()
    segments = []
    for (at, _, load, ac_in, mode), (next_at, *_) in zip(rows, rows[1:]):
        left, right = max(at, start), min(next_at, end)
        if right <= left or next_at-at > poll_seconds*1.75:
            continue
        if mode == "battery_estimate":
            segments.append((left, right, "battery", True))
        elif mode is not None:
            segments.append((left, right, mode, False))
        elif ac_in is not None and ac_in > 0:
            segments.append((left, right, "grid", False))
        # Old readings only had aggregate load and AC input. Infer battery
        # supply only inside a recorded outage and flag it as an estimate.
        elif ac_in == 0 and load is not None:
            for episode in episodes:
                if episode.active_span:
                    a, b = episode.active_span
                    if max(a, left) < min(b, right):
                        segments.append((max(a, left), min(b, right),
                                         "battery" if load > 0 else "idle", True))
    for episode in episodes:
        if episode.active_span is not None:
            a, b = episode.active_span
            episode.battery_seconds, episode.estimated = battery_runtime(segments, a, b)
    battery, estimated = battery_runtime(segments, start, end)
    return Report(start, end, label, episodes, [row for row in rows if start <= row[0] < end],
                  segments, battery, estimated)


def battery_runtime(segments, start, end):
    durations = [(min(end, right)-max(start, left), estimated, mode)
                 for left, right, mode, estimated in segments
                 if mode != "unknown" and min(end, right) > max(start, left)]
    return (sum(seconds for seconds, _, mode in durations if mode == "battery") if durations else None,
            any(estimated and mode == "battery" for _, estimated, mode in durations))


def battery_text(seconds, estimated):
    return ("≈ " if estimated else "")+duration_text(seconds)


def totals(data):
    return sum(right-left for left, right in (e.active_span for e in data.episodes if e.active_span))


def episode_times(journal, episode, *, compact=False):
    def local(stamp):
        return datetime.fromtimestamp(stamp, journal.zone).strftime("%d.%m %H:%M:%S") if compact else journal.label_time(stamp)
    return (local(episode.lost) if episode.lost is not None else "начало неизвестно",
            local(episode.restored) if episode.restored is not None else "пока не подтверждено")


def summary(journal, days, now=None, *, poll_seconds=150):
    data = report(journal, days, int(time.time()) if now is None else now, poll_seconds)
    seconds = totals(data)
    # Keep a short caption in Telegram, with full entries available in the report.
    hours, remainder = divmod(seconds, 3600)
    lines = [f"⚡ {data.label} · {journal.zone.key}",
             f"Отключений в периоде: {len(data.episodes)}",
             (f"Без городской сети: {hours} ч {duration_text(remainder)}"
              if data.episodes or data.rows else "Без городской сети: нет данных"),
             f"Работа от аккумулятора: {battery_text(data.battery_seconds, data.estimated)}"]
    if data.rows and data.rows[0][0]-data.start > poll_seconds*1.75:
        lines.append(f"Первые замеры в периоде: {journal.label_time(data.rows[0][0])}.")
    if data.episodes:
        lines.append("\nОтключение → возврат городской сети")
        for episode in reversed(data.episodes[-3:]):
            a, b = episode_times(journal, episode, compact=True)
            duration = duration_text(episode.active_span[1]-episode.active_span[0]) if episode.active_span else "нет данных"
            lines.append(f"{a} → {b}\nБез сети {duration} · АКБ {battery_text(episode.battery_seconds, episode.estimated)}")
        if len(data.episodes) > 3:
            lines.append("Все интервалы — в сводке отключений.")
    if data.estimated or any(e.uncertain for e in data.episodes):
        lines.append("\n≈ — оценка по мощности. При потере связи время может отличаться.")
    if not journal.alerts:
        lines.append("Учёт отключений пока неполный.")
    lines.append(f"Замеров для графиков: {len(data.rows)}")
    return "\n".join(lines)


def outage_details(journal, period, now=None, *, poll_seconds=150):
    data = report(journal, period, int(time.time()) if now is None else now, poll_seconds)
    lines = [f"Отключения · {data.label} · {journal.zone.key}",
             f"Без сети за период: {duration_text(totals(data) if data.episodes or data.rows else None)}",
             f"Работа от АКБ за период: {battery_text(data.battery_seconds, data.estimated)}"]
    if not data.episodes:
        lines.append("\nЗа этот период отключения в журнале не зафиксированы.")
    if len(data.episodes) > 12:
        lines.append("\nПоказаны последние 12. Для детализации откройте нужный день.")
    for number, episode in reversed(list(enumerate(data.episodes, 1))[-12:]):
        a, b = episode_times(journal, episode)
        lines.extend([f"\n#{number}  Отключение — {a}", f"Сеть обнаружена — {b}"])
        if episode.lost is not None and episode.restored is not None:
            lines.append("Длительность отключения — "+duration_text(episode.restored-episode.lost))
        if episode.active_span:
            left, right = episode.active_span
            if left != episode.lost or right != episode.restored:
                lines.append("Без сети в отчётном периоде — "+duration_text(right-left))
        lines.append("От АКБ в отчётном периоде — "+battery_text(episode.battery_seconds, episode.estimated))
        if episode.confirmed is not None and episode.confirmed != episode.restored:
            lines.append("Восстановление подтверждено — "+journal.label_time(episode.confirmed))
        if episode.uncertain:
            lines.append("Был перерыв наблюдения.")
    lines.append("\nДлительность привязана к замерам. ≈ — оценка по мощности, пропуски не учтены.")
    return "\n".join(lines)


def hour_details(journal, day, hour):
    stamp = datetime.combine(day, local_time(hour), journal.zone)
    start = int(stamp.timestamp())
    end = int((stamp+timedelta(hours=1)).timestamp())
    rows = journal.db.execute("""
        SELECT at,battery,load,input FROM samples WHERE at>=? AND at<? ORDER BY at
    """, (start, end)).fetchall()
    lines = [f"Замеры · {day:%d.%m.%Y} · {hour:02d}:00–{hour:02d}:59 · {journal.zone.key}"]
    if not rows:
        return lines[0]+"\n\nЗа этот час замеров нет."
    lines.append("Время · заряд · нагрузка · AC-вход\n")
    for at, battery, load, ac_input in rows:
        readings = " · ".join(f"{value:g}{unit}" if value is not None else "—"
                              for value, unit in ((battery, "%"), (load, " Вт"), (ac_input, " Вт")))
        lines.append(f"{datetime.fromtimestamp(at, journal.zone):%H:%M:%S} · {readings}")
    return "\n".join(lines)


def chart(journal, days, now=None, *, poll_seconds=150, format="png"):
    if os.environ.get("STATE_DIRECTORY"):
        os.environ.setdefault("MPLCONFIGDIR", str(Path(os.environ["STATE_DIRECTORY"])/"matplotlib"))
    from matplotlib import dates as mdates, rc_context
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import FancyBboxPatch

    data = report(journal, days, int(time.time()) if now is None else now, poll_seconds)
    pdf = format == "pdf"
    width = (17 if days == 7 else 14) if pdf else 9.6
    ink, muted, bg = "#142b46", "#50637a", "#f4f7fb"
    red, green, teal = "#b74c29", "#137345", "#146e80"
    figure = Figure(figsize=(width, 11.8), dpi=144, facecolor=bg)
    FigureCanvasAgg(figure)

    def local(stamp):
        return datetime.fromtimestamp(stamp, journal.zone)

    figure.text(.075, .963, "Питание и отключения", fontsize=24, fontweight="bold", color=ink)
    figure.text(.075, .934, f"{STATION_NAME} · {data.label} · {journal.zone.key}", fontsize=12, color=ink)
    figure.text(.075, .908, f"С {local(data.start):%d.%m.%Y %H:%M} до {local(data.end):%d.%m.%Y %H:%M}",
                fontsize=10, color=muted)
    for x, title, value, color in (
        (.075, "Отключений в периоде", str(len(data.episodes)), ink),
        (.371, "Без городской сети", duration_text(totals(data) if data.episodes or data.rows else None), red),
        (.667, "Работа от АКБ", battery_text(data.battery_seconds, data.estimated), teal),
    ):
        figure.add_artist(FancyBboxPatch((x, .822), .258, .062, boxstyle="round,pad=.008",
                                        transform=figure.transFigure, facecolor="white", edgecolor="#dfe7f0"))
        figure.text(x+.008, .861, title, fontsize=10, color=muted)
        figure.text(x+.008, .832, value, fontsize=17 if len(value) < 15 else 14,
                    color=color, fontweight="bold")

    figure.text(.075, .792, "Отключения по журналу", fontsize=14, fontweight="bold", color=ink)
    recent = list(enumerate(data.episodes, 1))[-6:][::-1]
    if recent:
        for x, title in ((.075, "№"), (.129, "Сеть пропала"), (.384, "Сеть вернулась"),
                         (.662, "Без сети¹"), (.805, "От АКБ¹")):
            figure.text(x, .761, title, fontsize=9.5, color=muted)
    else:
        figure.text(.075, .753, "За выбранный период отключения не зафиксированы.", fontsize=11, color=muted)
    for row, (number, episode) in enumerate(recent):
        y = .732-row*.028
        figure.add_artist(FancyBboxPatch((.07, y-.006), .863, .024, boxstyle="round,pad=.001",
                                        transform=figure.transFigure, facecolor="white", edgecolor="none"))
        a, b = episode_times(journal, episode, compact=True)
        span = episode.active_span
        outage = duration_text(span[1]-span[0]) if span else "нет данных"
        figure.text(.075, y, f"{number}{'*' if episode.uncertain else ''}", fontsize=10,
                    color=red, fontweight="bold")
        figure.text(.129, y, a, fontsize=10.5, color=ink)
        figure.text(.384, y, b, fontsize=10.5, color=ink)
        figure.text(.662, y, outage, fontsize=9.4, color=red)
        figure.text(.805, y, battery_text(episode.battery_seconds, episode.estimated), fontsize=9.4, color=teal)
    table_bottom = .728-max(1, len(recent))*.028
    coverage_note = "¹ В пределах выбранного периода.  ≈ Оценка по мощности.  * Был перерыв наблюдения."
    if len(data.episodes) > len(recent):
        coverage_note += "  Остальные интервалы в сводке."
    figure.text(.075, table_bottom, coverage_note, fontsize=8.5, color=muted)

    anchors = [stamp for e in data.episodes for stamp in (e.lost, e.restored)
               if stamp is not None and data.start <= stamp < data.end]
    if data.rows:
        anchors.append(data.rows[0][0])
    visible_start = max(data.start, min(anchors)-poll_seconds*2) if anchors else data.start
    visible_start = min(visible_start, data.end-1800) if data.end-data.start > 1800 else data.start
    visible_end = max(data.end, visible_start+60)
    timeline_top = table_bottom-.046
    timeline = figure.add_axes([.14, timeline_top-.065, .79, .065])
    figure.text(.075, timeline_top+.012, "Шкала питания", fontsize=13, fontweight="bold", color=ink)
    if visible_start > data.start:
        figure.text(.931, timeline_top+.012, f"Записи с {local(min(anchors)):%d.%m %H:%M}",
                    ha="right", fontsize=9, color=muted)

    timeline.set_facecolor("white")
    timeline.set_ylim(0, 2)
    timeline.set_yticks([1.50, .49], labels=["Город", "АКБ"])
    timeline.tick_params(axis="y", length=0, pad=7, labelsize=10, colors=muted)
    timeline.tick_params(axis="x", labelbottom=True, length=0, labelsize=8, colors=muted, pad=4)
    for y in (.27, 1.29):
        timeline.axhspan(y, y+.41, color="#e5ebf3", zorder=0)

    def band(left, right, bottom, color, **style):
        if right > left:
            timeline.fill_between([local(left), local(right)], bottom, bottom+.40, facecolor=color, **style)

    combined = []
    for left, right, mode, estimated in data.segments:
        if combined and combined[-1][1:] == (left, mode, estimated):
            combined[-1] = (combined[-1][0], right, mode, estimated)
        else:
            combined.append((left, right, mode, estimated))
    for left, right, mode, estimated in combined:
        if mode == "grid":
            band(left, right, 1.29, "#87bd9c")
        elif mode == "battery":
            band(left, right, .27, "#86c7d2" if estimated else teal, linewidth=0)
        elif mode in {"off", "idle"}:
            band(left, right, .27, "#c1cbd9", linewidth=0)

    marker_at = None
    for number, e in enumerate(data.episodes, 1):
        if e.active_span:
            left, right = e.active_span
            band(left, right, 1.29, "#e9916a", hatch="///" if e.uncertain else None,
                 edgecolor=red if e.uncertain else "#e9916a", linewidth=0, zorder=3)
        for stamp, color, marker in ((e.lost, red, "v"), (e.restored, green, "^")):
            if stamp is not None and visible_start <= stamp <= visible_end:
                timeline.scatter(local(stamp), 1.70, s=38, c=color, marker=marker,
                                 edgecolor="white", linewidth=.5, zorder=5, clip_on=False)
        if e.lost is not None and visible_start <= e.lost < visible_end:
            if marker_at is None or e.lost-marker_at >= (visible_end-visible_start)*.025:
                timeline.text(local(e.lost), 1.92, str(number), color=red, ha="center",
                              va="bottom", fontsize=8, fontweight="bold", clip_on=False, zorder=6)
                marker_at = e.lost
    figure.text(.075, timeline_top-.105, "▼ Отключение", fontsize=8.5, color=red)
    figure.text(.208, timeline_top-.105, "▲ Возврат сети", fontsize=8.5, color=green)
    figure.text(.075, timeline_top-.123,
                "Оранжевый · сети нет    Зелёный · сеть есть    Синий · от АКБ    Серый · нет режима или нагрузки",
                fontsize=8.5, color=muted)

    panels = figure.add_gridspec(2, 1, left=.14, right=.93, bottom=.088,
                                top=timeline_top-.169, hspace=.58)
    axes = [figure.add_subplot(panels[index], sharex=timeline) for index in range(2)]
    dates, batteries, loads = [], [], []
    previous = None
    for stamp, battery, load, _, _ in data.rows:
        if previous is not None and stamp-previous > poll_seconds*1.75:
            dates.append(local(previous+1))
            batteries.append(float("nan"))
            loads.append(float("nan"))
        dates.append(local(stamp))
        batteries.append(battery if battery is not None else float("nan"))
        loads.append(load if load is not None else float("nan"))
        previous = stamp

    for axis in (timeline, *axes):
        for spine in axis.spines.values():
            spine.set_visible(False)
    for axis, values, index, extreme, color, title, unit, fact in (
        (axes[0], batteries, 1, min, "#217c64", "Заряд аккумулятора", "%", "Минимум"),
        (axes[1], loads, 2, max, "#2465aa", "Нагрузка станции", "Вт", "Пик"),
    ):
        axis.set_facecolor("white")
        axis.grid(color="#e3eaf3", linewidth=.7)
        axis.set_axisbelow(True)
        axis.set_title(title, loc="left", color=ink, fontsize=12, fontweight="bold", pad=8)
        axis.set_ylabel(unit, color=muted, fontsize=9)
        axis.tick_params(axis="both", length=0, colors=muted, labelsize=9, pad=5)
        for e in data.episodes:
            for stamp, color_mark in ((e.lost, red), (e.restored, green)):
                if stamp is not None and visible_start <= stamp <= visible_end:
                    axis.axvline(local(stamp), color=color_mark, alpha=.40, linewidth=.85,
                                 linestyle="--" if e.uncertain else "-", zorder=2)
        valid = [row for row in data.rows if row[index] is not None]
        if valid:
            line, = axis.plot(dates, values, color=color, linewidth=1.35, marker=".",
                              drawstyle="steps-post",
                              markersize=2 if len(data.rows) <= 800 else 1.2, zorder=3)
            if pdf:
                line.get_path().should_simplify = False
            stamp, battery, load, _, _ = extreme(valid, key=lambda row: row[index])
            value = battery if index == 1 else load
            axis.scatter(local(stamp), value, s=34, color=color, edgecolor="white", linewidth=.65,
                         clip_on=False, zorder=4)
            formatted = f"{value:g}%" if index == 1 else f"{value:g} Вт"
            axis.text(1, 1.045, f"{fact} {formatted} · {local(stamp):%d.%m %H:%M:%S}",
                      transform=axis.transAxes, ha="right", color=color, fontsize=9)
        else:
            axis.text(.5, .5, "За этот период нет замеров", transform=axis.transAxes,
                      ha="center", va="center", color=muted)
    minimum_charge = min((row[1] for row in data.rows if row[1] is not None), default=0)
    if minimum_charge >= 80:
        charge_floor = (int(minimum_charge)-2)//5*5
        axes[0].set_ylim(charge_floor-.5, 102)
        axes[0].set_yticks(range(charge_floor, 101, 1 if charge_floor >= 95 else 5))
    else:
        axes[0].set_ylim(-3, 105)
        axes[0].set_yticks([0, 25, 50, 75, 100])
    axes[0].tick_params(labelbottom=False)
    axes[1].set_ylim(bottom=0)
    timeline.set_xlim(local(visible_start), local(visible_end))
    crosses_days = local(visible_start).date() != local(visible_end-1).date()
    span = visible_end-visible_start
    if pdf and span >= 5*3600:
        step = 6 if span >= 2*86400 else 3 if span >= 86400 else 1
        axes[1].xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, step), tz=journal.zone))
    elif visible_end-visible_start > 2*86400:
        axes[1].xaxis.set_major_locator(mdates.DayLocator(tz=journal.zone))
    else:
        axes[1].xaxis.set_major_locator(mdates.AutoDateLocator(tz=journal.zone, minticks=4, maxticks=7))
    tick_format = "%H:%M" if not crosses_days else (
        "%d.%m" if not pdf and visible_end-visible_start > 2*86400 else "%d.%m\n%H:%M")
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter(tick_format, tz=journal.zone))
    figure.text(.075, .024, "Время по часовому поясу в заголовке. Разрыв линии означает отсутствие показаний.",
                fontsize=9, color=muted)
    output = io.BytesIO()
    with rc_context({"pdf.fonttype": 42}):
        figure.savefig(output, format=format)
    return output.getvalue()
