from datetime import timedelta

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from changelog.models import SystemSnapshot
from changelog.services import system


def test_status_page_has_tabs_and_sqlite_only(client, change):
    response = client.get(reverse("system_status"))
    body = response.content.decode()
    assert [t["key"] for t in response.context["tabs"]] == ["platform", "database", "api"]
    for text in ("Platform", "Host", "SQLite", "Journal", "Integrity", "API &amp; MCP", "/system/tokens/", "Trends"):
        assert text in body
    for absent in ("MariaDB", "Redis", "SeaweedFS", "Celery", "S3"):
        assert absent not in body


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
