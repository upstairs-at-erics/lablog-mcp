from datetime import timedelta

from django.utils import timezone

from changelog.models import Brief, BriefNote, ChangeEntry
from changelog.services import dashboard as dash


def _brief(project, title, days_ago, status="idea", **extra):
    brief = Brief.objects.create(project=project, title=title, status=status, **extra)
    Brief.objects.filter(pk=brief.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
    return Brief.objects.get(pk=brief.pk)


def _move(brief, change, days_ago):
    note = BriefNote.objects.create(brief=brief, body="x", status_change=change)
    BriefNote.objects.filter(pk=note.pk).update(created_at=timezone.now() - timedelta(days=days_ago))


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


def test_changelog_metrics(homelab, demo_app):
    today = timezone.localdate()
    for days_ago, host in ((0, "pve1, pve2"), (3, "pve1"), (20, "pve10"), (45, "")):
        ChangeEntry.objects.create(project=homelab, title="c", host=host, source="bot", entry_date=today - timedelta(days=days_ago))
    ChangeEntry.objects.create(project=demo_app, title="s", entry_date=today)
    metrics = dash.changelog_metrics(ChangeEntry.objects.all())
    assert (metrics["total"], metrics["last_7"], metrics["last_30"], metrics["previous_30"]) == (5, 3, 4, 1)
    assert metrics["trend"] == 3 and metrics["active_days_30"] == 3
    assert [(r["name"], r["count"]) for r in metrics["top_hosts"]] == [("pve1", 2), ("pve2", 1), ("pve10", 1)]
    assert metrics["top_projects"][0] == {"name": "Homelab", "count": 4, "pct": 100}
    assert dash.MIN_WEEKS <= len(metrics["weeks"]) <= dash.WEEKS and sum(n for _w, n in metrics["weeks"]) == 5


def test_dashboard_page_and_navbar(client, homelab, demo_app):
    _brief(homelab, "Homelab brief", 2, host="pve1")
    _brief(demo_app, "Demo App brief", 1)
    ChangeEntry.objects.create(project=homelab, title="c", host="pve1")
    body = client.get("/dashboard/").content.decode()
    assert 'href="/dashboard/"' in body
    for marker in ("brief-funnel", "Briefs by status over time", "changes-per-week", "Busiest hosts", 'href="/?host=pve1"', "Top projects"):
        assert marker in body, marker
    assert client.get("/dashboard/").context["briefs"]["total"] == 2
    client.post("/focus/homelab/")
    response = client.get("/dashboard/")
    assert response.context["briefs"]["total"] == 1 and "Top categories" in response.content.decode()
