from datetime import timedelta

from django.utils import timezone

from changelog.models import Brief, BriefNote, ChangeEntry, LogSpace
from changelog.services import logs
from changelog.services import dashboard as dash


def _brief(project, title, days_ago, status="idea", **extra):
    brief = Brief.objects.create(project=project, title=title, status=status, **extra)
    Brief.objects.filter(pk=brief.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
    return Brief.objects.get(pk=brief.pk)


def _move(brief, change, days_ago):
    note = BriefNote.objects.create(brief=brief, body="x", status_change=change)
    BriefNote.objects.filter(pk=note.pk).update(created_at=timezone.now() - timedelta(days=days_ago))


def test_stacked_area_one_day_is_a_column():
    from datetime import date

    from changelog.services.charts import stacked_area_svg

    svg = str(stacked_area_svg(
        [date(2026, 12, 4)],
        [{"label": "info", "color": "var(--bs-primary)", "values": [2]}, {"label": "critical", "color": "#9f1239", "values": [1]}],
        label="Severity over time",
    ))
    assert svg.count('fill="var(--bs-primary)"') == 1 and svg.count('fill="#9f1239"') == 1 and 'aria-label="Severity over time"' in svg
    assert '<rect x="34.0"' in svg
    assert svg.index("var(--bs-primary)") < svg.index("#9f1239")


def test_funnel_and_status_history_from_notes(homelab):
    shipped = _brief(homelab, "Shipped", 4, status="done")
    _move(shipped, "idea → queued", 3)
    _move(shipped, "queued → in_progress", 2)
    _move(shipped, "in_progress → done", 1)
    stuck = _brief(homelab, "Stuck", 3, status="blocked")
    _move(stuck, "idea → blocked", 2)
    _brief(homelab, "Fresh", 0)
    timelines = dash.status_timelines(list(Brief.objects.all()))

    stages = {s["key"]: (s["count"], s["conversion"]) for s in dash.funnel(timelines)}
    assert stages == {"idea": (3, None), "queued": (2, 67), "in_progress": (2, 100), "done": (1, 50)}
    now = {s["key"]: s["now"] for s in dash.funnel(timelines)}
    assert now == {"idea": 1, "queued": 0, "in_progress": 0, "done": 1}

    history = dash.status_over_time(timelines)
    values = {s["key"]: s["values"] for s in history["series"]}
    assert history["step"] == 1 and len(history["dates"]) == 5
    assert values["idea"] == [1, 1, 0, 0, 1]
    assert values["queued"] == [0, 1, 0, 0, 0] and values["in_progress"] == [0, 0, 1, 0, 0]
    assert values["blocked"] == [0, 0, 1, 1, 1] and values["done"] == [0, 0, 0, 1, 1]


def test_briefs_without_history_use_completed_at(homelab):
    done = _brief(homelab, "Imported", 10, status="done")
    Brief.objects.filter(pk=done.pk).update(completed_at=timezone.now() - timedelta(days=5))
    timeline = dash.status_timelines(list(Brief.objects.all()))[done.pk]
    assert [status for _moment, status in timeline] == ["idea", "done"]
    values = {s["key"]: s["values"] for s in dash.status_over_time({done.pk: timeline})["series"]}
    assert values["idea"][:5] == [1] * 5 and values["done"][-6:] == [1] * 6


def test_changelog_metrics(homelab, shakedown):
    today = timezone.localdate()
    for days_ago, host in ((0, "pve1, pve2"), (3, "pve1"), (20, "pve10"), (45, "")):
        ChangeEntry.objects.create(project=homelab, title="c", host=host, source="bot", entry_date=today - timedelta(days=days_ago))
    ChangeEntry.objects.create(project=shakedown, title="s", entry_date=today)
    metrics = dash.changelog_metrics(ChangeEntry.objects.all())
    assert (metrics["total"], metrics["last_7"], metrics["last_30"], metrics["previous_30"]) == (5, 3, 4, 1)
    assert metrics["trend"] == 3 and metrics["active_days_30"] == 3
    assert [(r["name"], r["count"]) for r in metrics["top_hosts"]] == [("pve1", 2), ("pve2", 1), ("pve10", 1)]
    assert metrics["top_projects"][0] == {"name": "Homelab", "count": 4, "pct": 100}
    assert dash.MIN_WEEKS <= len(metrics["weeks"]) <= dash.WEEKS and sum(n for _w, n in metrics["weeks"]) == 5
    daily = dash.changelog_metrics(ChangeEntry.objects.all(), period="day")
    monthly = dash.changelog_metrics(ChangeEntry.objects.all(), period="month")
    assert dash.MIN_DAYS <= len(daily["points"]) <= dash.DAYS and sum(n for _d, n in daily["points"]) == 5
    assert dash.MIN_MONTHS <= len(monthly["points"]) <= dash.MONTHS and sum(n for _m, n in monthly["points"]) == 5
    assert daily["points"][-1] == (today, 2)
    assert monthly["points"][-1][0].day == 1 and monthly["points"][-1][1] == 3


def test_dashboard_page_and_navbar(client, homelab, shakedown):
    _brief(homelab, "Homelab brief", 2, host="pve1")
    _brief(shakedown, "Shakedown brief", 1)
    ChangeEntry.objects.create(project=homelab, title="c", host="pve1")
    body = client.get("/dashboard/").content.decode()
    assert 'href="/dashboard/"' in body and 'data-remember-tab="lablog_dashboard_tab"' in body
    briefs = body[body.index('id="dash-briefs"'):body.index('id="dash-changes"')]
    changes = body[body.index('id="dash-changes"'):body.index('id="dash-logs"')]
    logs = body[body.index('id="dash-logs"'):body.index("</div>", body.index('id="dash-logs"'))]
    for marker in ("brief-funnel", "Briefs by status over time", "Open briefs"):
        assert marker in briefs and marker not in changes, marker
    for marker in ("changes-per-week", "Busiest hosts", 'href="/?host=pve1"', "Top projects", "Logged by", "Active days"):
        assert marker in changes and marker not in briefs, marker
    assert "Open briefs" not in logs and "changes-per-week" not in logs
    chosen = client.get("/dashboard/?tab=changes")
    assert chosen.context["dash_tab"] == "changes" and 'class="tab-pane fade show active" id="dash-changes"' in chosen.content.decode()
    assert client.get("/dashboard/").context["briefs"]["total"] == 2
    client.post("/focus/homelab/")
    response = client.get("/dashboard/")
    assert response.context["briefs"]["total"] == 1 and "Top categories" in response.content.decode()


def test_changes_chart_period_is_remembered(client, homelab):
    ChangeEntry.objects.create(project=homelab, title="c", entry_date=timezone.localdate())
    week = client.get("/dashboard/?tab=changes").content.decode()
    changes = week[week.index('id="changes-per-week"'):week.index("Busiest hosts")]
    assert 'id="period-week" value="week" autocomplete="off" checked' in changes
    assert 'aria-label="Changes per week"' in changes and "Week of" in changes
    day = client.get("/dashboard/", {"tab": "changes", "period": "day"})
    assert day.status_code == 200 and 'aria-label="Changes per day"' in day.content.decode()
    remembered = client.get("/dashboard/?tab=logs", follow=True)
    assert "period=day" in remembered.redirect_chain[-1][0] and "tab=logs" in remembered.redirect_chain[-1][0]
    month = client.get("/dashboard/", {"period": "month"})
    assert 'aria-label="Changes per month"' in month.content.decode() and "Month of" in month.content.decode()
    cleared = client.get("/dashboard/", {"period": "nope", "tab": "changes"})
    assert cleared.status_code == 302 and "period" not in cleared.url
    assert 'aria-label="Changes per week"' in client.get("/dashboard/?tab=changes").content.decode()


def test_dashboard_logs_tab_counts_spaces_entries_and_severities(client, homelab, shakedown, fake_redis):
    home = LogSpace.objects.create(project=homelab, name="Home", slug="home01")
    LogSpace.objects.create(project=homelab, name="Quiet", slug="quiet1", is_active=False)
    LogSpace.objects.create(project=shakedown, name="Other", slug="other1")
    logs.append_log(home, {"log": "down", "severity": "critical", "date": (timezone.now() - timedelta(days=2)).isoformat()})
    logs.append_log(home, {"log": "ok", "severity": "info", "date": timezone.now().isoformat()})
    logs.append_log(LogSpace.objects.get(slug="other1"), {"log": "warn", "severity": "warning", "date": timezone.now().isoformat()})
    page = client.get("/dashboard/?tab=logs")
    stats = page.context["log_stats"]
    assert (stats["spaces"], stats["active"], stats["entries"]) == (3, 2, 3)
    assert stats["severities"] == [("critical", 1), ("warning", 1), ("info", 1)]
    logs_pane = page.content.decode()
    logs_pane = logs_pane[logs_pane.index('id="dash-logs"'):]
    assert "Log spaces" in logs_pane and 'id="log-severity-mix"' in logs_pane
    chart = logs_pane[logs_pane.index('id="log-severity-chart"'):logs_pane.index('id="log-severity-mix"')]
    assert 'aria-label="Severity over time"' in chart and ">daily<" in chart
    assert chart.index("var(--bs-primary)") < chart.index("var(--bs-warning)") < chart.index("#9f1239")
    assert logs_pane.index("sev-count-critical") < logs_pane.index("sev-count-warning") < logs_pane.index("sev-count-info")
    critical = logs_pane[logs_pane.index("sev-count-critical"):logs_pane.index("sev-count-warning")]
    assert ">critical<" in critical and 'class="display-6 fw-semibold mb-0">1<' in critical
    client.post("/focus/homelab/")
    focused = client.get("/dashboard/?tab=logs").context["log_stats"]
    assert (focused["spaces"], focused["entries"]) == (2, 2)
    assert focused["severities"] == [("critical", 1), ("info", 1)]
