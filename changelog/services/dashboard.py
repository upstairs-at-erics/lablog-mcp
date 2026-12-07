"""
Dashboard numbers: the brief lifecycle funnel, briefs per status over time and changelog activity.

A brief's status history comes from its notes' `status_change` ("queued → done"). Briefs without
recorded transitions (imported ones, mostly) start in their current status, except that done and
rejected briefs count as ideas until `completed_at` / `updated_at`.
"""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta

from django.utils import timezone

from changelog.models import Brief, BriefNote
from changelog.namelists import split_names

STATUS_COLORS = {
    "idea": "#94a3b8",
    "queued": "#06b6d4",
    "in_progress": "#3b82f6",
    "blocked": "#f59e0b",
    "done": "#22c55e",
    "rejected": "#ef4444",
}
FUNNEL_STAGES = ["idea", "queued", "in_progress", "done"]
STAGE_RANK = {"idea": 0, "queued": 1, "in_progress": 2, "blocked": 2, "done": 3}
OPEN_STATUSES = ["idea", "queued", "in_progress", "blocked"]
DAILY_LIMIT_DAYS = 120
TOP_N = 5
WEEKS = 26  # at most; leading weeks without changes are dropped down to MIN_WEEKS
MIN_WEEKS = 8
DAYS = 60
MIN_DAYS = 14
MONTHS = 18
MIN_MONTHS = 6
CHANGE_PERIODS = ("day", "week", "month")


def _parse_change(text):
    old, sep, new = (text or "").partition("→")
    return (old.strip(), new.strip()) if sep else None


def status_timelines(briefs):
    """{brief pk: [(moment, status), …]} from creation, oldest first."""
    changes = defaultdict(list)
    notes = BriefNote.objects.filter(brief__in=briefs).exclude(status_change="").order_by("created_at", "id")
    for brief_id, moment, text in notes.values_list("brief_id", "created_at", "status_change"):
        if parsed := _parse_change(text):
            changes[brief_id].append((moment, *parsed))
    timelines = {}
    for brief in briefs:
        recorded = changes.get(brief.pk)
        if recorded:
            timeline = [(brief.created_at, recorded[0][1])] + [(moment, new) for moment, _old, new in recorded]
        elif brief.status in ("done", "rejected"):
            ended = (brief.completed_at if brief.status == "done" else None) or brief.updated_at
            timeline = [(brief.created_at, "idea"), (max(ended, brief.created_at), brief.status)]
        else:
            timeline = [(brief.created_at, brief.status)]
        timelines[brief.pk] = timeline
    return timelines


def funnel(timelines):
    """
    How many briefs reached each lifecycle stage (reaching done counts as passing every earlier stage), plus
    how many sit in that status now. Every brief starts as an idea, so the first stage is all briefs raised.
    """
    furthest = [max((STAGE_RANK.get(status, -1) for _m, status in timeline), default=-1) for timeline in timelines.values()]
    now = Counter(timeline[-1][1] for timeline in timelines.values() if timeline)
    total = len(furthest)
    labels = dict(Brief.Status.choices)
    stages, previous = [], None
    for rank, key in enumerate(FUNNEL_STAGES):
        count = sum(1 for reached in furthest if reached >= rank)
        stages.append({
            "key": key,
            "label": "Raised" if rank == 0 else labels[key],
            "status_label": labels[key],
            "count": count,
            "now": now[key],
            "color": STATUS_COLORS[key],
            "pct": round(100 * count / total) if total else 0,
            "conversion": round(100 * count / previous) if previous else None,
        })
        previous = count
    return stages


def _period_ends(start, today):
    """Local dates to sample: every day for short spans, else every week ending today."""
    days = (today - start).days
    step = 1 if days <= DAILY_LIMIT_DAYS else 7
    ends = [today - timedelta(days=offset) for offset in range(0, days + step, step)]
    return sorted(end for end in ends if end >= start - timedelta(days=step - 1)), step


def status_over_time(timelines, today=None):
    """{"dates": [...], "series": [{key, label, color, values}], "step": 1|7}: briefs in each status at each date's end."""
    today = today or timezone.localdate()
    if not timelines:
        return {"dates": [], "series": [], "step": 1}
    start = min(timezone.localtime(timeline[0][0]).date() for timeline in timelines.values())
    dates, step = _period_ends(start, today)
    tz = timezone.get_current_timezone()
    counts = {key: [] for key in STATUS_COLORS}
    for day in dates:
        cutoff = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
        tally = Counter()
        for timeline in timelines.values():
            current = None
            for moment, status in timeline:
                if moment >= cutoff:
                    break
                current = status
            if current:
                tally[current] += 1
        for key in counts:
            counts[key].append(tally[key])
    labels = dict(Brief.Status.choices)
    series = [
        {"key": key, "label": labels[key], "color": STATUS_COLORS[key], "values": values, "now": values[-1]}
        for key, values in counts.items()
    ]
    return {"dates": dates, "series": series, "step": step}


def brief_summary(briefs, today=None):
    today = today or timezone.localdate()
    by_status = Counter(brief.status for brief in briefs)
    month_ago = timezone.now() - timedelta(days=30)
    return {
        "total": len(briefs),
        "open": sum(by_status[key] for key in OPEN_STATUSES),
        "blocked": by_status["blocked"],
        "rejected": by_status["rejected"],
        "done_30": sum(1 for b in briefs if b.status == "done" and b.completed_at and b.completed_at >= month_ago),
    }


def _top(counter, n=TOP_N):
    rows = counter.most_common(n)
    high = rows[0][1] if rows else 0
    return [{"name": name, "count": count, "pct": round(100 * count / high) if high else 0} for name, count in rows]


def _month_start(day):
    return day.replace(day=1)


def _shift_month(day, months):
    index = day.month - 1 + months
    return day.replace(year=day.year + index // 12, month=index % 12 + 1, day=1)


def change_points(dates, today, period="week"):
    """[(bucket start, count)] for day, week or month. Leading empty buckets drop away down to a minimum span."""
    if period == "day":
        starts = [today - timedelta(days=n) for n in range(DAYS - 1, -1, -1)]
        return _bucketed(dates, starts, lambda day: day, MIN_DAYS)
    if period == "month":
        start = _month_start(today)
        starts = [_shift_month(start, -n) for n in range(MONTHS - 1, -1, -1)]
        return _bucketed(dates, starts, _month_start, MIN_MONTHS)
    week_start = today - timedelta(days=today.weekday())
    starts = [week_start - timedelta(weeks=n) for n in range(WEEKS - 1, -1, -1)]
    return _bucketed(dates, starts, lambda day: day - timedelta(days=day.weekday()), MIN_WEEKS)


def _bucketed(dates, starts, bucket, minimum):
    per = Counter(bucket(day) for day in dates if day >= starts[0])
    while len(starts) > minimum and not per[starts[0]]:
        starts.pop(0)
    return [(start, per[start]) for start in starts]


def changelog_metrics(changes, today=None, period="week"):
    """Totals, recent activity, changes per period and the busiest hosts, guests, categories, projects and sources."""
    today = today or timezone.localdate()
    rows = list(changes.values_list("entry_date", "host", "guest", "source", "category__name", "project__name"))
    dates = [row[0] for row in rows]
    last_30 = [d for d in dates if d > today - timedelta(days=30)]
    previous_30 = sum(1 for d in dates if today - timedelta(days=60) < d <= today - timedelta(days=30))
    weeks = change_points(dates, today, "week")
    hosts, guests, sources, categories, projects = Counter(), Counter(), Counter(), Counter(), Counter()
    for _date, host, guest, source, category, project in rows:
        hosts.update(split_names(host))
        guests.update(split_names(guest))
        if source:
            sources[source] += 1
        if category:
            categories[category] += 1
        projects[project] += 1
    return {
        "total": len(rows),
        "last_7": sum(1 for d in dates if d > today - timedelta(days=7)),
        "last_30": len(last_30),
        "previous_30": previous_30,
        "trend": len(last_30) - previous_30,
        "active_days_30": len(set(last_30)),
        "weeks": weeks,
        "period": period if period in CHANGE_PERIODS else "week",
        "points": change_points(dates, today, period if period in CHANGE_PERIODS else "week"),
        "top_hosts": _top(hosts),
        "top_guests": _top(guests),
        "top_sources": _top(sources),
        "top_categories": _top(categories),
        "top_projects": _top(projects),
    }


SEVERITY_FILL = {
    "debug": "var(--bs-secondary)",
    "info": "var(--bs-primary)",
    "success": "var(--bs-success)",
    "warning": "var(--bs-warning)",
    "error": "var(--bs-danger)",
    "critical": "#9f1239",
}
CHART_DAILY_DAYS = 60
CHART_WEEKS = 26


def _chart_dates(days):
    """(dates, step days). Daily across a short span, otherwise weekly, keeping the latest 26 weeks."""
    if not days:
        return [], 1
    start, end = min(days), max(days)
    step = 7 if (end - start).days > CHART_DAILY_DAYS else 1
    if step == 7:
        start -= timedelta(days=start.weekday())
        end -= timedelta(days=end.weekday())
        if (end - start).days > (CHART_WEEKS - 1) * 7:
            start = end - timedelta(weeks=CHART_WEEKS - 1)
    dates, cursor = [], start
    while cursor <= end:
        dates.append(cursor)
        cursor += timedelta(days=step)
    return dates, step


def log_summary(spaces):
    """Visible log spaces: counts, a severity mix, and that mix bucketed for the stacked chart. Entries are None when Redis is down."""
    from changelog.services import logs

    spaces = list(spaces)
    active = sum(1 for space in spaces if space.is_active)
    summary = {
        "spaces": len(spaces), "active": active, "entries": None, "severities": [],
        "dates": [], "chart_series": [], "chart_step": "daily", "error": "",
    }
    try:
        history = logs.severity_history(space.slug for space in spaces)
    except logs.LogError as exc:
        summary["error"] = str(exc)
        return summary
    totals = history["totals"]
    known = [(severity, totals[severity]) for severity in reversed(logs.SEVERITIES) if totals.get(severity)]
    extra = [(severity, totals[severity]) for severity in sorted(totals) if severity not in logs.SEVERITIES]
    dates, step = _chart_dates(history["days"])
    folded = defaultdict(Counter)
    for day, counts in history["by_day"].items():
        bucket = day - timedelta(days=day.weekday()) if step == 7 else day
        if dates and dates[0] <= bucket <= dates[-1]:
            folded[bucket].update(counts)
    order = [severity for severity in logs.SEVERITIES if any(folded[day][severity] for day in dates)]
    order += [severity for severity in sorted({name for counts in folded.values() for name in counts}) if severity not in logs.SEVERITIES]
    summary.update({
        "entries": sum(totals.values()),
        "severities": known + extra,
        "dates": dates,
        "chart_step": "weekly" if step == 7 else "daily",
        "chart_series": [
            {"label": severity, "color": SEVERITY_FILL.get(severity, "#adb5bd"), "values": [folded[day][severity] for day in dates]}
            for severity in order
        ],
    })
    return summary
