import hashlib
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import fakeredis
import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from changelog.models import LogRetentionSetting, LogSpace, LogStreamSnapshot, SystemSnapshot
from changelog.services import charts, logs, system
from changelog.tests.conftest import FAKE_ENTRY_BYTES, FAKE_STREAM_BASE_BYTES


def test_swap_reads_meminfo(monkeypatch):
    text = "SwapTotal:        2097152 kB\nSwapFree:         1048576 kB\n"
    monkeypatch.setattr(system, "_read", lambda path: text if path == "/proc/meminfo" else "")
    swap = system._swap()
    assert swap["present"] is True
    assert (swap["used"], swap["total"], swap["free"], swap["pct"], swap["tight"]) == ("1.0 GB", "2.0 GB", "1.0 GB", 50.0, False)

    monkeypatch.setattr(system, "_read", lambda path: "SwapTotal: 0 kB\nSwapFree: 0 kB\n")
    assert system._swap()["present"] is False

    monkeypatch.setattr(system, "_read", lambda path: "")
    assert system._swap() is None


def test_host_card_shows_root_disk_and_swap(client, db):
    body = client.get(reverse("system_status")).content.decode()
    assert "Disk data/" not in body
    assert ">Disk<" in body and ">Swap<" in body
    assert [disk["label"] for disk in system._disks()] == ["Disk"]


def test_status_page_has_tabs_and_sqlite_only(client, change):
    response = client.get(reverse("system_status"))
    body = response.content.decode()
    assert [t["key"] for t in response.context["tabs"]] == ["platform", "database", "redis", "performance", "api"]
    for text in ("Platform", "Host", "SQLite", "Journal", "Integrity", "API &amp; MCP", "/system/tokens/", "Trends"):
        assert text in body
    visible = re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", body)
    for absent in ("MariaDB", "SeaweedFS", "Celery", "S3"):
        assert absent not in visible


def test_status_page_tab_param(client, db):
    response = client.get(reverse("system_status"), {"tab": "api"})
    assert next(t for t in response.context["tabs"] if t["active"])["key"] == "api"


def test_status_page_records_one_snapshot_per_hour(client, db):
    client.get(reverse("system_status"))
    client.get(reverse("system_status"))
    assert SystemSnapshot.objects.count() == 1


def test_snapshots_are_hourly_and_pruned(db):
    assert system.record_snapshot() and system.record_snapshot() is None
    SystemSnapshot.objects.update(recorded_at=timezone.now() - timedelta(hours=1))
    assert system.record_snapshot() is not None
    old = SystemSnapshot.objects.create()
    SystemSnapshot.objects.filter(pk=old.pk).update(recorded_at=timezone.now() - timedelta(days=401))
    system.record_snapshot(force=True)
    assert not SystemSnapshot.objects.filter(pk=old.pk).exists() and SystemSnapshot.objects.count() == 3


def test_snapshot_command(db):
    call_command("record_system_snapshot")
    call_command("record_system_snapshot")
    assert SystemSnapshot.objects.count() == 1
    call_command("record_system_snapshot", force=True)
    assert SystemSnapshot.objects.count() == 2


def test_database_info(change):
    info = system.get_database()
    assert info["ok"] and info["engine"] == "SQLite" and info["integrity"] == "ok"
    assert info["counts"]["changes"] == 1 and info["foreign_keys"] == 1


def test_sparkline_svg():
    svg = system.sparkline_svg([1, 2, 3])
    assert svg.startswith("<svg") and "polyline" in svg
    assert system.sparkline_svg([]) == ""


# -- database size graph --------------------------------------------------------------


def _snapshot(days_ago, size):
    snapshot = SystemSnapshot.objects.create(db_size_bytes=size)
    SystemSnapshot.objects.filter(pk=snapshot.pk).update(recorded_at=timezone.now() - timedelta(days=days_ago))


def test_size_history_empty_and_single_point(db):
    empty = system.size_history([])
    assert empty["samples"] == 0 and empty["chart"] == "" and empty["latest"] is None
    _snapshot(0, 300 * 1024)
    single = system.size_history(system.history())
    assert single["samples"] == 1 and single["chart"] == "" and single["latest"] == "300 KB"


def test_size_history_chart_in_kb_then_mb(db):
    for days_ago, size in ((10, 300 * 1024), (5, 340 * 1024), (0, 360 * 1024)):
        _snapshot(days_ago, size)
    history = system.size_history(system.history())
    assert history["samples"] == 3 and history["unit"] == "KB" and history["span"] == "10 days"
    assert (history["low"], history["high"], history["latest"]) == ("300 KB", "360 KB", "360 KB")
    assert history["chart"].startswith("<svg") and "360 KB" in history["chart"] and history["chart"].count("<circle") == 3
    _snapshot(0, 3 * 1024**2)
    assert system.size_history(system.history())["unit"] == "MB"


def test_status_page_shows_size_card_states(client, db):
    body = client.get(reverse("system_status"), {"tab": "database"}).content.decode()
    assert 'id="db-size-card"' in body and "The graph appears from the next hourly snapshot" in body
    _snapshot(3, 200 * 1024)
    body = client.get(reverse("system_status"), {"tab": "database"}).content.decode()
    assert 'aria-label="Database size over time"' in body and "2 hourly snapshots over 3 days" in body


# -- top tables sizes -----------------------------------------------------------------


def test_table_sizes_with_dbstat(change):
    sizes = system.table_sizes()
    assert sizes["source"] == "dbstat" and sizes["total_bytes"] > 0
    tables = {t["name"]: t for t in sizes["tables"]}
    entries = tables["changelog_changeentry"]
    assert entries["rows"] == 1 and entries["bytes"] > 0 and 0 < entries["pct"] <= 100
    assert not any(name.startswith("sqlite_") for name in tables)
    assert [t["bytes"] for t in sizes["tables"]] == sorted((t["bytes"] for t in sizes["tables"]), reverse=True)
    assert sum(t["bytes"] for t in sizes["tables"]) <= sizes["total_bytes"]


def test_table_sizes_fall_back_to_row_counts(change, monkeypatch):
    monkeypatch.setattr(system, "DBSTAT_SQL", "SELECT name, 0 FROM no_such_dbstat")
    sizes = system.table_sizes()
    assert sizes["source"] == "row_count"
    assert all(t["bytes"] is None and t["pct"] is None and t["size"] is None for t in sizes["tables"])
    assert [t["rows"] for t in sizes["tables"]] == sorted((t["rows"] for t in sizes["tables"]), reverse=True)
    assert next(t for t in sizes["tables"] if t["name"] == "changelog_changeentry")["rows"] == 1


def test_status_page_top_tables_card_and_full_page(client, change, monkeypatch):
    body = client.get(reverse("system_status"), {"tab": "database"}).content.decode()
    assert 'id="top-tables-card"' in body and "changelog_changeentry" in body and 'href="/system/status/tables/"' in body
    body = client.get("/system/status/tables/").content.decode()
    assert "changelog_systemsnapshot" in body and "% of DB" in body
    monkeypatch.setattr(system, "DBSTAT_SQL", "SELECT name, 0 FROM no_such_dbstat")
    assert "has no <code>dbstat</code>" in client.get("/system/status/tables/").content.decode()


def test_api_status_and_tables(api, change):
    tables = api.get("/api/v1/system/status/").json()["database"]["tables"]
    assert tables["source"] == "dbstat" and 0 < len(tables["top"]) <= system.TOP_TABLES
    assert set(tables["top"][0]) == {"name", "rows", "bytes", "pct"}
    full = api.get("/api/v1/system/tables/").json()
    assert len(full["tables"]) >= len(tables["top"]) and any(t["name"] == "changelog_guest" for t in full["tables"])


# -- Redis tab ------------------------------------------------------------------------

T1 = datetime(2026, 12, 1, 9, 0, tzinfo=dt_timezone.utc)
T2 = datetime(2026, 12, 2, 13, 30, tzinfo=dt_timezone.utc)
T3 = datetime(2026, 12, 3, 18, 45, tzinfo=dt_timezone.utc)


def _stream_id(moment, seq=0):
    return f"{int(moment.timestamp() * 1000)}-{seq}"


@pytest.fixture
def spaces(homelab, shakedown, fake_redis):
    """pbsync: 3 entries; shkweb (inactive): 1 entry; zfswat: no stream key yet."""
    pbsync = LogSpace.objects.create(project=homelab, name="PBS sync", slug="pbsync")
    shkweb = LogSpace.objects.create(project=shakedown, name="Shakedown web", slug="shkweb", is_active=False)
    zfswat = LogSpace.objects.create(project=homelab, name="ZFS watch", slug="zfswat")
    for moment in (T1, T2, T3):
        fake_redis.xadd("lablog:logs:pbsync", {"log": "x"}, id=_stream_id(moment))
    fake_redis.xadd("lablog:logs:shkweb", {"log": "y"}, id=_stream_id(T2))
    return pbsync, shkweb, zfswat


def _stream_row(html, slug):
    start = html.index(f'<tr data-stream="{slug}">')
    return html[start:html.index("</tr>", start)]


def _cells(row):
    return [re.sub(r"<[^>]+>", " ", cell).split() for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]


def test_redis_stream_stats_in_one_pipeline(spaces, fake_redis, monkeypatch):
    calls = []
    real = fake_redis.pipeline
    monkeypatch.setattr(fake_redis, "pipeline", lambda *a, **k: calls.append(1) or real(*a, **k))
    stats = logs.stream_stats(["pbsync", "shkweb", "zfswat"])
    assert len(calls) == 1
    assert stats["pbsync"] == {
        "entries": 3, "memory_bytes": FAKE_STREAM_BASE_BYTES + 3 * FAKE_ENTRY_BYTES, "oldest": T1, "newest": T3,
    }
    assert stats["zfswat"] == {"entries": 0, "memory_bytes": None, "oldest": None, "newest": None}


@pytest.mark.parametrize(("url", "label"), [
    ("redis://redis.example:6379/0", "redis://redis.example:6379/0"),
    ("redis://:hunter2@redis.example:6379/0", "redis://:***@redis.example:6379/0"),
    ("redis://default:hunter2@192.0.2.10:6379/0", "redis://default:***@192.0.2.10:6379/0"),
    ("", ""),
])
def test_redis_url_label_masks_password(url, label):
    assert logs.redis_url_label(url) == label


def test_redis_tab_lists_every_stream(client, spaces, settings):
    settings.REDIS_URL = "redis://:hunter2@redis.example:6379/0"
    response = client.get(reverse("system_status"), {"tab": "redis"})
    assert response.status_code == 200
    assert next(t for t in response.context["tabs"] if t["active"])["key"] == "redis"
    html = response.content.decode()
    assert 'data-bs-target="#system-redis"' in html and 'id="system-redis"' in html and "bi-hdd-stack" in html
    card = html[html.index('id="log-streams-card"'):html.index('id="system-performance"')]

    pbsync = _stream_row(card, "pbsync")
    assert 'href="/logs/pbsync/"' in pbsync and "PBS sync" in pbsync and f"L-{spaces[0].pk}" in pbsync
    assert pbsync.index(">PBS sync</a>") < pbsync.index(f"L-{spaces[0].pk}") < pbsync.index("<code")
    assert "<code" in pbsync and "pbsync</code>" in pbsync and "Inactive" not in pbsync
    cells = _cells(pbsync)
    assert cells[1] == ["Homelab", f"P-{spaces[0].project_id}"]
    assert cells[2:] == [["3"], ["0.9", "KB"], ["1", "Dec", "09:00"], ["3", "Dec", "18:45"]]
    assert f'datetime="{T1.isoformat()}"' in pbsync or 'datetime="2026-12-01T09:00:00+00:00"' in pbsync

    shkweb = _stream_row(card, "shkweb")
    assert "Inactive" in shkweb and 'href="/logs/shkweb/"' in shkweb
    assert _cells(shkweb)[1][0] == "Shakedown" and _cells(shkweb)[2:4] == [["1"], ["0.7", "KB"]]

    totals = html[html.index('id="log-streams-totals"'):]
    assert _cells(totals[:totals.index("</tr>")])[:4] == [["Total"], [], ["4"], ["1.6", "KB"]]
    footer = html[html.index('id="log-streams-footer"'):]
    footer = footer[:footer.index("</div>")]
    assert "redis://:***@redis.example:6379/0" in footer and "Keep logs 30 days" in footer
    assert f'href="{reverse("log_rotation")}"' in footer
    assert "hunter2" not in html


def _stream_order(html):
    return re.findall(r'data-stream="([^"]+)"', html)


def test_redis_tab_sorts_streams_and_remembers(client, spaces):
    page = client.get(reverse("system_status"), {"tab": "redis"}).content.decode()
    assert _stream_order(page) == ["pbsync", "zfswat", "shkweb"]
    assert 'href="?tab=redis&amp;sort=entries"' in page and "bi-arrow-down-up" in page

    by_entries = client.get(reverse("system_status"), {"tab": "redis", "sort": "-entries"})
    html = by_entries.content.decode()
    assert _stream_order(html) == ["pbsync", "shkweb", "zfswat"]
    assert 'aria-sort="descending"' in html and "bi-caret-down-fill" in html
    assert client.session["lablog_filters:system:redis"] == {"sort": "-entries"}

    remembered = client.get(reverse("system_status"), {"tab": "redis"}, follow=True)
    assert remembered.redirect_chain and _stream_order(remembered.content.decode()) == ["pbsync", "shkweb", "zfswat"]

    names = client.get(reverse("system_status"), {"tab": "redis", "sort": "stream"}).content.decode()
    assert _stream_order(names) == ["pbsync", "shkweb", "zfswat"]
    oldest = client.get(reverse("system_status"), {"tab": "redis", "sort": "oldest"}).content.decode()
    assert _stream_order(oldest) == ["pbsync", "shkweb", "zfswat"]
    newest = client.get(reverse("system_status"), {"tab": "redis", "sort": "-newest"}).content.decode()
    assert _stream_order(newest) == ["pbsync", "shkweb", "zfswat"]
    memory = client.get(reverse("system_status"), {"tab": "redis", "sort": "memory"}).content.decode()
    assert _stream_order(memory) == ["shkweb", "pbsync", "zfswat"]
    by_project = client.get(reverse("system_status"), {"tab": "redis", "sort": "project"}).content.decode()
    assert _stream_order(by_project) == ["pbsync", "zfswat", "shkweb"]
    by_project_desc = client.get(reverse("system_status"), {"tab": "redis", "sort": "-project"}, follow=True)
    assert _stream_order(by_project_desc.content.decode()) == ["shkweb", "zfswat", "pbsync"]
    assert client.session["lablog_filters:system:redis"] == {"sort": "-project"}

    client.get(reverse("system_status"), {"tab": "redis", "sort": "nope"})
    assert "sort" not in client.session.get("lablog_filters:system:redis", {})


def test_redis_tab_missing_stream_shows_dash(client, spaces):
    html = client.get(reverse("system_status"), {"tab": "redis"}).content.decode()
    assert _cells(_stream_row(html, "zfswat"))[2:] == [["0"], ["—"], ["—"], ["—"]]


def test_redis_tab_shows_retention_with_auto_trim_off(client, spaces):
    LogRetentionSetting.objects.update_or_create(pk=1, defaults={"retention_value": 2, "retention_unit": "weeks", "auto_trim_enabled": False})
    footer = client.get(reverse("system_status"), {"tab": "redis"}).content.decode()
    assert "Keep logs 2 weeks</a> (automatic trimming off)" in footer


def _down_client():
    server = fakeredis.FakeServer()
    server.connected = False
    return fakeredis.FakeRedis(server=server, decode_responses=True)


@pytest.mark.parametrize("tab", ["redis", "platform", "database", "api"])
def test_redis_down_shows_warning_and_other_tabs_still_render(client, spaces, monkeypatch, tab):
    monkeypatch.setattr(logs, "get_client", _down_client)
    response = client.get(reverse("system_status"), {"tab": tab})
    assert response.status_code == 200
    html = response.content.decode()
    warning = html[html.index('id="redis-warning"'):]
    assert "Redis unavailable" in warning and "Redis is unreachable" in warning
    assert 'id="log-streams-card"' not in html and 'id="stream-growth-card"' in html
    for other in ('id="db-size-card"', 'id="top-tables-card"', "Integrity", "/system/tokens/"):
        assert other in html
    assert not LogStreamSnapshot.objects.exists() and SystemSnapshot.objects.count() == 1


def test_redis_unset_shows_warning(client, spaces, monkeypatch, settings):
    settings.REDIS_URL = ""
    monkeypatch.setattr(logs, "get_client", lambda: logs._connect(settings.REDIS_URL))
    response = client.get(reverse("system_status"), {"tab": "redis"})
    assert response.status_code == 200
    warning = response.content.decode()
    warning = warning[warning.index('id="redis-warning"'):]
    assert "REDIS_URL is not set" in warning and "Set <code>REDIS_URL</code>" in warning


# -- stream snapshots -----------------------------------------------------------------


def test_stream_snapshots_are_hourly_and_pruned(spaces):
    first = system.record_stream_snapshots()
    assert {(s.log_space.slug, s.entries, s.memory_bytes) for s in first} == {
        ("pbsync", 3, FAKE_STREAM_BASE_BYTES + 3 * FAKE_ENTRY_BYTES),
        ("shkweb", 1, FAKE_STREAM_BASE_BYTES + FAKE_ENTRY_BYTES),
        ("zfswat", 0, 0),
    }
    assert system.record_stream_snapshots() == []
    LogStreamSnapshot.objects.update(recorded_at=timezone.now() - timedelta(hours=1))
    assert len(system.record_stream_snapshots()) == 3
    old = LogStreamSnapshot.objects.create(log_space=spaces[0])
    LogStreamSnapshot.objects.filter(pk=old.pk).update(recorded_at=timezone.now() - timedelta(days=401))
    system.record_stream_snapshots(force=True)
    assert not LogStreamSnapshot.objects.filter(pk=old.pk).exists() and LogStreamSnapshot.objects.count() == 9


def test_stream_snapshots_skip_quietly_when_redis_is_down(spaces, monkeypatch):
    monkeypatch.setattr(logs, "get_client", _down_client)
    assert system.record_stream_snapshots() == [] and not LogStreamSnapshot.objects.exists()
    logs._record_stream_history()
    assert not LogStreamSnapshot.objects.exists()


def test_stream_snapshots_cascade_with_their_space(spaces):
    system.record_stream_snapshots()
    spaces[0].delete()
    assert set(LogStreamSnapshot.objects.values_list("log_space__slug", flat=True)) == {"shkweb", "zfswat"}


def test_status_page_records_stream_snapshots_once_per_hour(client, spaces):
    client.get(reverse("system_status"))
    client.get(reverse("system_status"), {"tab": "redis"})
    assert LogStreamSnapshot.objects.count() == 3


def test_trim_job_records_stream_snapshots(spaces):
    call_command("trim_logs")
    assert LogStreamSnapshot.objects.count() == 3
    call_command("trim_logs")
    assert LogStreamSnapshot.objects.count() == 3


def test_rotation_trim_button_records_stream_snapshots(auth_client, spaces):
    auth_client.post(reverse("log_rotation_trim"))
    assert LogStreamSnapshot.objects.count() == 3


def test_ingest_auto_trim_records_stream_snapshots(client, spaces):
    response = client.post("/hooks/logs/pbsync/", '{"log": "hello"}', content_type="application/json")
    assert response.status_code == 201
    assert LogStreamSnapshot.objects.get(log_space=spaces[0]).entries == 4


def test_stream_snapshot_admin_is_read_only(admin_client, spaces):
    system.record_stream_snapshots()
    snapshot = LogStreamSnapshot.objects.first()
    assert admin_client.get("/admin/changelog/logstreamsnapshot/").status_code == 200
    assert admin_client.get("/admin/changelog/logstreamsnapshot/add/").status_code == 403
    page = admin_client.get(f"/admin/changelog/logstreamsnapshot/{snapshot.pk}/change/")
    assert page.status_code == 200 and 'name="_save"' not in page.content.decode()


# -- growth chart ---------------------------------------------------------------------


def _stream_snapshot(space, hours_ago, memory):
    snapshot = LogStreamSnapshot.objects.create(log_space=space, memory_bytes=memory)
    LogStreamSnapshot.objects.filter(pk=snapshot.pk).update(recorded_at=timezone.now() - timedelta(hours=hours_ago))


def test_multi_series_svg_draws_a_path_per_stream_with_legend_and_shared_unit():
    series = [
        {"label": name, "color": color, "dashed": dashed, "points": [(T1, a), (T2, b), (T3, c)]}
        for name, (color, dashed), (a, b, c) in zip(
            ("PBS sync", "Shakedown <web>", "ZFS"), (charts.series_style(i) for i in range(3)), ((1, 2, 3), (2, 2, 5), (0.5, 1, 1.5))
        )
    ]
    svg = str(charts.time_series_multi_svg(series, unit="MB", label="Log stream memory over time"))
    assert svg.startswith("<svg") and 'aria-label="Log stream memory over time"' in svg
    assert svg.count("<path ") == 3 and svg.count('class="series"') == 3
    for color in charts.SERIES_PALETTE[:3]:
        assert f'stroke="{color}"' in svg
    legend = svg[svg.index('class="legend"'):]
    assert legend.count('class="legend-item"') == 3
    assert legend.count('data-series-index="') == 3 and 'aria-pressed="true"' in legend
    assert ">PBS sync</text>" in legend and ">Shakedown &lt;web&gt;</text>" in legend and "<web>" not in svg
    assert ">5 MB</text>" in svg and ">0.5 MB</text>" in svg and " KB" not in svg
    assert svg.count("<circle") == 9
    assert charts.time_series_multi_svg([]) == "" and charts.time_series_multi_svg([{**series[0], "points": []}]) == ""


def test_series_style_dashes_once_colours_repeat():
    styles = [charts.series_style(i) for i in range(len(charts.SERIES_PALETTE) + 1)]
    assert len({color for color, _ in styles[:-1]}) == len(charts.SERIES_PALETTE)
    assert styles[-1] == (charts.SERIES_PALETTE[0], True) and not any(dashed for _, dashed in styles[:-1])


def test_single_series_database_chart_is_unchanged():
    points = [(datetime(2026, 11, 1, 9, tzinfo=dt_timezone.utc), 300), (datetime(2026, 11, 6, 9, tzinfo=dt_timezone.utc), 340.5),
              (datetime(2026, 11, 11, 9, tzinfo=dt_timezone.utc), 360)]
    svg = str(charts.time_series_svg(points, unit="KB", label="Database size over time"))
    # Pinned output of the Database chart: a deliberate change to it should update this hash.
    assert hashlib.sha256(svg.encode()).hexdigest() == "b38e7a003c28fca3c996fbaf8e53e228332196571ea6fd57019f80b2785d9aed"
    assert svg.count("<polygon") == 1 and svg.count("<polyline") == 1 and "<path" not in svg and "legend" not in svg


def test_stream_growth_uses_one_unit_across_streams(spaces):
    pbsync, shkweb, _zfswat = spaces
    for hours_ago, (a, b) in ((50, (300 * 1024, 100 * 1024)), (26, (900 * 1024, 200 * 1024)), (2, (3 * 1024**2, 300 * 1024))):
        _stream_snapshot(pbsync, hours_ago, a)
        _stream_snapshot(shkweb, hours_ago, b)
    growth = system.stream_growth(system.stream_history())
    assert (growth["samples"], growth["streams"], growth["unit"], growth["span"]) == (3, 2, "MB", "2 days")
    chart = str(growth["chart"])
    assert chart.count("<path ") == 2 and ">3 MB</text>" in chart and " KB<" not in chart
    order = list(LogSpace.objects.values_list("slug", flat=True))
    for space in (pbsync, shkweb):
        color, _ = charts.series_style(order.index(space.slug))
        group = chart[chart.index(f'data-series="{space.name}"'):]
        assert group.startswith(f'data-series="{space.name}"') and "<path d=\"M" in group[:group.index("/>")]
        assert f'stroke="{color}"' in group[:group.index("/>")]


def test_stream_growth_ignores_hidden_perf_check(spaces):
    visible, _other, _third = spaces
    hidden = LogSpace.objects.create(
        project=visible.project, name="perf-check", slug="prfchk", is_hidden=True,
    )
    for hours_ago in (5, 2):
        _stream_snapshot(visible, hours_ago, 4 * 1024)
        _stream_snapshot(hidden, hours_ago, 8 * 1024 * 1024)
    growth = system.stream_growth(system.stream_history())
    chart = str(growth["chart"])
    assert growth["streams"] == 1 and growth["unit"] == "KB"
    assert "perf-check" not in chart and ">4 KB</text>" in chart and " MB" not in chart


def test_stream_growth_states(spaces):
    empty = system.stream_growth([])
    assert (empty["chart"], empty["samples"], empty["span"]) == ("", 0, "")
    _stream_snapshot(spaces[0], 0, 2048)
    single = system.stream_growth(system.stream_history())
    assert single["chart"] == "" and single["samples"] == 1 and single["unit"] == "KB"


def test_redis_tab_growth_card(client, spaces):
    html = client.get(reverse("system_status"), {"tab": "redis"}).content.decode()
    card = html[html.index('id="stream-growth-card"'):]
    assert "First hourly sample taken" in card
    for hours_ago in (5, 3):
        for space in spaces:
            _stream_snapshot(space, hours_ago, 4096)
    html = client.get(reverse("system_status"), {"tab": "redis"}).content.decode()
    pane = html[html.index('id="system-redis"'):html.index('id="system-performance"')]
    assert pane.index('id="stream-growth-card"') < pane.index('id="log-streams-card"')
    assert pane.count('class="col-12"') == 2 and 'class="col-lg-6"' not in pane
    card = pane[pane.index('id="stream-growth-card"'):pane.index('id="log-streams-card"')]
    assert "lablog_stream_chart_hidden" in html
    assert 'aria-label="Log stream memory over time"' in card and card.count("<path ") == 3
    assert card.count('class="legend-item"') == 3
    assert "3 samples over <span>5 hours</span>" in card
    streams = pane[pane.index('id="log-streams-card"'):]
    assert streams.count("background: #") == 3
