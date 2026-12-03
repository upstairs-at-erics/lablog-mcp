"""
Inline SVG charts for the System and Dashboard pages (`time_series_svg` is grocery_project's). Lines
use currentColor, so a Bootstrap text-* class on the surrounding element sets the colour.
"""

from datetime import timedelta

from django.utils import timezone
from django.utils.html import format_html, format_html_join


def _number(value):
    if abs(value) >= 100 or abs(value - round(value)) < 0.05:
        return str(int(round(value)))
    return f"{value:.1f}"


def _tick_label(moment, span):
    local = timezone.localtime(moment)
    if span <= timedelta(days=2):
        return local.strftime("%H:%M")
    if span <= timedelta(days=90):
        return f"{local.day} {local:%b}"
    return local.strftime("%b %Y")


def _date_label(day):
    return f"{day.day} {day:%b}"


def _count_ticks(high):
    return sorted({0, round(high / 2), high})


def _even_indices(n, wanted=5):
    return sorted({round(i * (n - 1) / (wanted - 1)) for i in range(wanted)}) if n > 1 else [0]


def multi_line_svg(dates, series, width=640, height=220, label="Over time"):
    """
    One line per series over shared dates; each series is {label, color, values}. Counts start at zero and
    the last point of each line gets a dot. Each date has a hover column (guide line, a dot per series and a
    `data-tip` listing every series' value) for the chart-tip script in base.html.
    """
    if not dates or not series:
        return ""
    high = max(max(s["values"]) for s in series) or 1
    left, right, top, bottom = 34, 14, 10, 26
    inner_w, inner_h = width - left - right, height - top - bottom
    base_y = top + inner_h
    n = len(dates)

    def x_of(i):
        return left + (i / (n - 1) if n > 1 else 0.5) * inner_w

    def y_of(value):
        return base_y - value / high * inner_h

    gridlines = format_html_join(
        "",
        '<line x1="{}" x2="{}" y1="{}" y2="{}" stroke="currentColor" stroke-opacity="0.2" stroke-width="0.75"/>'
        '<text x="{}" y="{}" fill="currentColor" fill-opacity="0.7" font-size="11" text-anchor="end" '
        'dominant-baseline="middle">{}</text>',
        ((left, width - right, f"{y_of(v):.1f}", f"{y_of(v):.1f}", left - 6, f"{y_of(v):.1f}", v) for v in _count_ticks(high)),
    )
    indices = _even_indices(n)
    date_ticks = format_html_join(
        "",
        '<text x="{}" y="{}" fill="currentColor" fill-opacity="0.7" font-size="11" text-anchor="{}">{}</text>',
        (
            (f"{x_of(i):.1f}", base_y + 17, "start" if i == 0 and n > 1 else "end" if i == n - 1 and n > 1 else "middle",
             _date_label(dates[i]))
            for i in indices
        ),
    )
    lines = format_html_join(
        "",
        '<g style="color: {}"><polyline fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" '
        'points="{}"/><circle cx="{}" cy="{}" r="3.5" fill="currentColor"><title>{}: {}</title></circle></g>',
        (
            (s["color"], " ".join(f"{x_of(i):.1f},{y_of(v):.1f}" for i, v in enumerate(s["values"])),
             f"{x_of(n - 1):.1f}", f"{y_of(s['values'][-1]):.1f}", s["label"], s["values"][-1])
            for s in series
        ),
    )
    slot = inner_w / (n - 1) if n > 1 else inner_w
    hover = format_html_join(
        "",
        '<g class="hover-col" data-tip="{}"><rect x="{}" y="{}" width="{}" height="{}" fill="transparent"/>'
        '<line class="hover-show" x1="{}" x2="{}" y1="{}" y2="{}" stroke="currentColor" stroke-opacity="0.5"/>{}</g>',
        (
            (
                "\n".join([_date_label(dates[i])] + [f"{s['label']}: {s['values'][i]}" for s in series]),
                f"{max(left, x_of(i) - slot / 2):.1f}", top, f"{slot:.1f}", inner_h,
                f"{x_of(i):.1f}", f"{x_of(i):.1f}", top, base_y,
                format_html_join(
                    "",
                    '<circle class="hover-show" cx="{}" cy="{}" r="3.5" style="color: {}" fill="currentColor"/>',
                    ((f"{x_of(i):.1f}", f"{y_of(s['values'][i]):.1f}", s["color"]) for s in series),
                ),
            )
            for i in range(n)
        ),
    )
    return format_html(
        '<svg class="w-100 chart-tip-host" viewBox="0 0 {} {}" preserveAspectRatio="xMinYMid meet" role="img" '
        'aria-label="{}">{}{}{}{}</svg>',
        width, height, label, gridlines, date_ticks, lines, hover,
    )


def bar_chart_svg(points, width=640, height=180, label="Per week", tip="Week of"):
    """Vertical bars for [(date, count)], with a value gridline and a few date labels along the bottom."""
    if not points:
        return ""
    high = max(count for _day, count in points) or 1
    left, right, top, bottom = 34, 8, 10, 26
    inner_w, inner_h = width - left - right, height - top - bottom
    base_y = top + inner_h
    slot = inner_w / len(points)
    bar_w = max(2.0, slot * 0.7)

    def y_of(value):
        return base_y - value / high * inner_h

    gridlines = format_html_join(
        "",
        '<line x1="{}" x2="{}" y1="{}" y2="{}" stroke="currentColor" stroke-opacity="0.2" stroke-width="0.75"/>'
        '<text x="{}" y="{}" fill="currentColor" fill-opacity="0.7" font-size="11" text-anchor="end" '
        'dominant-baseline="middle">{}</text>',
        ((left, width - right, f"{y_of(v):.1f}", f"{y_of(v):.1f}", left - 6, f"{y_of(v):.1f}", v) for v in _count_ticks(high)),
    )
    bars = format_html_join(
        "",
        '<rect x="{}" y="{}" width="{}" height="{}" rx="1.5" fill="currentColor" fill-opacity="{}">'
        "<title>{} {}: {}</title></rect>",
        (
            (f"{left + i * slot + (slot - bar_w) / 2:.1f}", f"{y_of(count):.1f}", f"{bar_w:.1f}",
             f"{base_y - y_of(count):.1f}", "0.85" if i == len(points) - 1 else "0.55", tip, _date_label(day), count)
            for i, (day, count) in enumerate(points)
        ),
    )
    date_ticks = format_html_join(
        "",
        '<text x="{}" y="{}" fill="currentColor" fill-opacity="0.7" font-size="11" text-anchor="middle">{}</text>',
        ((f"{left + (i + 0.5) * slot:.1f}", base_y + 17, _date_label(points[i][0])) for i in _even_indices(len(points))),
    )
    return format_html(
        '<svg class="w-100" viewBox="0 0 {} {}" preserveAspectRatio="xMinYMid meet" role="img" aria-label="{}">'
        "{}{}{}</svg>",
        width, height, label, gridlines, bars, date_ticks,
    )


def time_series_svg(points, width=640, height=200, unit="MB", label="Size over time", x_ticks=5):
    """
    An area chart of [(datetime, value)] with x placed by time (uneven sampling shows as real gaps),
    time labels along the bottom, value gridlines on the left and a dot per sample.
    """
    points = sorted((moment, float(value)) for moment, value in points)
    if not points:
        return ""
    start, end = points[0][0], points[-1][0]
    if end == start:
        start, end = start - timedelta(hours=1), end + timedelta(hours=1)
    span = end - start
    values = [v for _m, v in points]
    low, high = min(values), max(values)
    longest = max(len(f"{_number(v)} {unit}") for v in (low, high))
    left, right, top, bottom = max(58, 7 * longest + 10), 16, 10, 26
    inner_w, inner_h = width - left - right, height - top - bottom
    base_y = top + inner_h

    def x_of(moment):
        return left + (moment - start) / span * inner_w

    def y_of(value):
        return top + inner_h / 2 if high == low else base_y - (value - low) / (high - low) * inner_h

    xy = [(x_of(m), y_of(v)) for m, v in points]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    area = f"{xy[0][0]:.1f},{base_y} {line} {xy[-1][0]:.1f},{base_y}"
    value_ticks = ((low, top + inner_h / 2),) if high == low else (
        (high, top), ((low + high) / 2, top + inner_h / 2), (low, base_y)
    )
    gridlines = format_html_join(
        "",
        '<line x1="{}" x2="{}" y1="{}" y2="{}" stroke="currentColor" stroke-opacity="0.25" stroke-width="0.75"/>'
        '<text x="{}" y="{}" fill="currentColor" fill-opacity="0.7" font-size="11" text-anchor="end" '
        'dominant-baseline="middle">{} {}</text>',
        ((left, width - right, f"{y:.1f}", f"{y:.1f}", left - 6, f"{y:.1f}", _number(v), unit) for v, y in value_ticks),
    )
    moments = [start + span * i / (x_ticks - 1) for i in range(x_ticks)]
    time_ticks = format_html_join(
        "",
        '<line x1="{}" x2="{}" y1="{}" y2="{}" stroke="currentColor" stroke-opacity="0.35" stroke-width="0.75"/>'
        '<text x="{}" y="{}" fill="currentColor" fill-opacity="0.7" font-size="11" text-anchor="{}">{}</text>',
        (
            (f"{x:.1f}", f"{x:.1f}", base_y, base_y + 4, f"{x:.1f}", base_y + 17,
             "start" if i == 0 else "end" if i == x_ticks - 1 else "middle", _tick_label(m, span))
            for i, (m, x) in enumerate((m, x_of(m)) for m in moments)
        ),
    )
    dots = format_html_join(
        "",
        '<circle cx="{}" cy="{}" r="{}" fill="currentColor"><title>{}: {} {}</title></circle>',
        (
            (f"{x:.1f}", f"{y:.1f}", 4 if i == len(xy) - 1 else 2,
             timezone.localtime(m).strftime("%d %b %H:%M"), _number(v), unit)
            for i, ((x, y), (m, v)) in enumerate(zip(xy, points))
            if len(points) <= 200 or i == len(xy) - 1
        ),
    )
    return format_html(
        '<svg class="w-100" viewBox="0 0 {} {}" preserveAspectRatio="xMinYMid meet" role="img" aria-label="{}">'
        '{}{}<polygon fill="currentColor" fill-opacity="0.18" points="{}"/>'
        '<polyline fill="none" stroke="currentColor" stroke-width="2" points="{}"/>{}</svg>',
        width, height, label, gridlines, time_ticks, area, line, dots,
    )
