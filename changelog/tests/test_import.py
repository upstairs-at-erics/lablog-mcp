import csv
import sqlite3

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from changelog.models import Brief, Category, ChangeEntry, Project
from changelog.services.legacy_import import map_priority, map_status, parse_date


@pytest.fixture
def shipnote_db(tmp_path):
    path = tmp_path / "shipnote.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, slug TEXT, color TEXT, description TEXT);
        CREATE TABLE categories (id INTEGER PRIMARY KEY, project_id INTEGER, name TEXT, color TEXT);
        CREATE TABLE posts (id INTEGER PRIMARY KEY, project_id INTEGER, category_id INTEGER, title TEXT,
                            content TEXT, published_at TEXT, created_at TEXT);
        INSERT INTO projects VALUES (1, 'Homelab', 'homelab', '#3b82f6', ''), (2, 'Weather Station', 'weather', '#ff8800', 'ESP32');
        INSERT INTO categories VALUES (10, 1, 'Networking', '#0ea5e9'), (11, 2, 'Firmware', '#123456'), (12, 1, 'Power', '#999999');
        INSERT INTO posts VALUES
          (100, 1, 10, 'New switch', 'Installed **USW-24**', '2025-06-01T10:00:00Z', NULL),
          (101, 2, 11, 'OTA updates', 'ArduinoOTA enabled', NULL, '2025-07-02 08:30:00'),
          (102, 1, 12, '', 'UPS replaced\nSecond line', '1735732800', NULL);
        """
    )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def changes_csv(tmp_path):
    path = tmp_path / "changes.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Date", "Project / Category", "Description", "Guest", "Host", "Service", "Source"])
        writer.writerow(["03/11/2026", "Homelab / Backups", "Added restic job for NAS", "lxc-110", "pve1", "restic", "Mark"])
        writer.writerow(["2026-11-04", "Active-Lab", "Bumped Grafana to 11", "", "node-1", "grafana", "mini lab bot"])
        writer.writerow(["5 Nov 2026", "Garden - Irrigation", "Valve schedule changed", "", "esp-01", "esphome", "DocBot"])
    return path


@pytest.fixture
def briefs_csv(tmp_path):
    path = tmp_path / "briefs.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["ID", "Brief", "App", "Status", "Priority", "Details", "Reason", "Host"])
        writer.writerow(["B-1", "Move Immich to NVMe", "Homelab", "In Progress", "High", "Faster thumbnails", "", "pve1"])
        writer.writerow(["B-2", "Self-host Nextcloud", "Homelab", "Rejected", "Low", "Too heavy", "Syncthing does the job", ""])
        writer.writerow(["B-3", "Price alerts", "Active-Shelf", "Backlog", "P0", "", "", ""])
        writer.writerow(["B-4", "Old idea", "Active-Shelf", "won't do", "", "", "", ""])
    return path


def run(**kwargs):
    from io import StringIO

    out = StringIO()
    call_command("import_legacy", stdout=out, **kwargs)
    return out.getvalue()


def test_helpers():
    assert parse_date("03/11/2026").isoformat() == "2026-11-03"
    assert parse_date("2026-11-04T23:30:00Z").isoformat() == "2026-11-04"
    assert parse_date("5 Nov 2026").isoformat() == "2026-11-05"
    assert parse_date("garbage") is None
    assert map_status("In Progress") == "in_progress"
    assert map_status("Won't Do") == "rejected"
    assert map_status("") == "idea"
    assert map_status("??") is None
    assert map_priority("P0") == "urgent" and map_priority("") == "medium"


def test_needs_a_source(db):
    with pytest.raises(CommandError):
        call_command("import_legacy")


def test_shipnote_dry_run_saves_nothing(db, shipnote_db):
    before = (Project.objects.count(), Category.objects.count())
    output = run(shipnote_db=str(shipnote_db), dry_run=True)
    assert "DRY RUN" in output and "change" in output
    assert (Project.objects.count(), Category.objects.count()) == before
    assert not ChangeEntry.objects.exists()


def test_shipnote_import_and_rerun(db, shipnote_db):
    output = run(shipnote_db=str(shipnote_db))
    assert "Import complete" in output
    assert ChangeEntry.objects.count() == 3
    switch = ChangeEntry.objects.get(external_ref="shipnote:100")
    assert switch.project.slug == "homelab" and switch.category.name == "Networking"
    assert switch.entry_date.isoformat() == "2025-06-01" and switch.source == "Shipnote"

    weather = Project.objects.get(name="Weather Station")
    assert weather.slug == "weather" and weather.color == "#ff8800"
    ota = ChangeEntry.objects.get(external_ref="shipnote:101")
    assert ota.project == weather and ota.category.project == weather and ota.entry_date.isoformat() == "2025-07-02"

    ups = ChangeEntry.objects.get(external_ref="shipnote:102")
    assert ups.title == "UPS replaced" and ups.entry_date.isoformat() == "2025-01-01"
    assert Category.objects.filter(project__slug="homelab", name="Power").exists()

    counts = (Project.objects.count(), Category.objects.count(), ChangeEntry.objects.count())
    rerun = run(shipnote_db=str(shipnote_db))
    assert (Project.objects.count(), Category.objects.count(), ChangeEntry.objects.count()) == counts
    assert "change" in rerun
    line = next(line for line in rerun.splitlines() if line.strip().startswith("change"))
    assert line.split()[1:] == ["0", "0", "3"]


def test_shipnote_rerun_updates_edited_post(db, shipnote_db):
    run(shipnote_db=str(shipnote_db))
    conn = sqlite3.connect(shipnote_db)
    conn.execute("UPDATE posts SET title='New core switch' WHERE id=100")
    conn.commit()
    conn.close()
    output = run(shipnote_db=str(shipnote_db))
    line = next(line for line in output.splitlines() if line.strip().startswith("change"))
    assert line.split()[1:] == ["0", "1", "2"]
    assert ChangeEntry.objects.get(external_ref="shipnote:100").title == "New core switch"


def test_shipnote_bad_file(db, tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    with pytest.raises(CommandError):
        run(shipnote_db=str(path))


def test_changes_csv_import_and_rerun(db, changes_csv):
    dry = run(changes_csv=str(changes_csv), dry_run=True)
    assert "DRY RUN" in dry and not ChangeEntry.objects.exists()

    run(changes_csv=str(changes_csv))
    assert ChangeEntry.objects.count() == 3
    restic = ChangeEntry.objects.get(service="restic")
    assert restic.project.slug == "homelab" and restic.category.slug == "backups"
    assert restic.entry_date.isoformat() == "2026-11-03" and restic.guest == "lxc-110" and restic.host == "pve1"
    assert restic.title == "Added restic job for NAS" and restic.external_ref.startswith("changes-csv:")
    grafana = ChangeEntry.objects.get(service="grafana")
    assert grafana.project.slug == "active-lab" and grafana.category is None and grafana.source == "mini lab bot"
    valve = ChangeEntry.objects.get(service="esphome")
    assert valve.project.name == "Garden" and valve.category.name == "Irrigation"

    run(changes_csv=str(changes_csv))
    assert ChangeEntry.objects.count() == 3


def test_changes_csv_requires_description_or_title(db, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("Foo,Bar\n1,2\n")
    with pytest.raises(CommandError):
        run(changes_csv=str(path))


def test_briefs_csv_import_and_rerun(db, briefs_csv):
    run(briefs_csv=str(briefs_csv), dry_run=True)
    assert not Brief.objects.exists()

    output = run(briefs_csv=str(briefs_csv))
    assert Brief.objects.count() == 4
    immich = Brief.objects.get(external_ref="briefs-csv:id:B-1")
    assert immich.status == "in_progress" and immich.priority == "high" and immich.host == "pve1"
    nextcloud = Brief.objects.get(external_ref="briefs-csv:id:B-2")
    assert nextcloud.status == "rejected" and nextcloud.rejection_reason == "Syncthing does the job"
    alerts = Brief.objects.get(external_ref="briefs-csv:id:B-3")
    assert alerts.status == "queued" and alerts.priority == "urgent" and alerts.project.slug == "active-shelf"
    old = Brief.objects.get(external_ref="briefs-csv:id:B-4")
    assert old.status == "rejected" and old.rejection_reason
    assert "brief" in output

    rerun = run(briefs_csv=str(briefs_csv))
    assert Brief.objects.count() == 4
    line = next(line for line in rerun.splitlines() if line.strip().startswith("brief"))
    assert line.split()[1:] == ["0", "0", "4"]


@pytest.fixture
def sheet_briefs_csv(tmp_path):
    """Shaped like the Lab Briefs / Selfhost App Briefs Google Sheet tabs."""
    path = tmp_path / "lab_briefs.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Brief", "Project", "Status", "Priority", "Rationale", "Rejected reason", "Source bot", "Date added", "Date done"])
        writer.writerow(["Wire up Uptime Kuma", "Homelab", "pending", "High", "Know before users do", "", "mini lab bot", "2026-10-01", ""])
        writer.writerow(["Try Talos", "Homelab", "later", "Low", "Curiosity", "", "DocBot", "02/10/2026", ""])
        writer.writerow(["Move backups to B2", "Homelab", "done", "Medium", "Off-site copy", "", "DocBot", "2026-09-01", "15/09/2026"])
        writer.writerow(["Run Kubernetes", "Homelab", "rejected", "Low", "Learning", "Too much overhead for a Pi", "Mark", "2026-08-01", ""])
    return path


def test_sheet_brief_aliases_and_statuses(db, sheet_briefs_csv):
    run(briefs_csv=str(sheet_briefs_csv))
    kuma = Brief.objects.get(title="Wire up Uptime Kuma")
    assert kuma.status == "queued" and kuma.rationale == "Know before users do" and kuma.source == "mini lab bot"
    assert kuma.description == "" and kuma.completed_at is None
    assert timezone.localtime(kuma.created_at).date().isoformat() == "2026-10-01"

    talos = Brief.objects.get(title="Try Talos")
    assert talos.status == "idea" and timezone.localtime(talos.created_at).date().isoformat() == "2026-10-02"

    b2 = Brief.objects.get(title="Move backups to B2")
    assert b2.status == "done" and timezone.localtime(b2.completed_at).date().isoformat() == "2026-09-15"

    k8s = Brief.objects.get(title="Run Kubernetes")
    assert k8s.status == "rejected" and k8s.rejection_reason == "Too much overhead for a Pi" and k8s.rationale == "Learning"

    rerun = run(briefs_csv=str(sheet_briefs_csv))
    line = next(line for line in rerun.splitlines() if line.strip().startswith("brief"))
    assert line.split()[1:] == ["0", "0", "4"]
    assert timezone.localtime(Brief.objects.get(pk=b2.pk).completed_at).date().isoformat() == "2026-09-15"


def test_sheet_brief_date_change_counts_as_update(db, sheet_briefs_csv, tmp_path):
    run(briefs_csv=str(sheet_briefs_csv))
    text = sheet_briefs_csv.read_text().replace("15/09/2026", "16/09/2026")
    edited = tmp_path / "edited.csv"
    edited.write_text(text)
    output = run(briefs_csv=str(edited))
    line = next(line for line in output.splitlines() if line.strip().startswith("brief"))
    assert line.split()[1:] == ["0", "1", "3"]
    done = Brief.objects.get(title="Move backups to B2")
    assert timezone.localtime(done.completed_at).date().isoformat() == "2026-09-16"


def test_status_mapping_for_sheet_values():
    assert map_status("pending") == "queued"
    assert map_status("Later") == "idea"
    assert map_status("done") == "done"
    assert map_status("rejected") == "rejected"


def test_changes_csv_keeps_escaped_quotes_and_commas(db, tmp_path):
    # >4 KB of unquoted rows first: csv.Sniffer only saw those, guessed doublequote=False and shifted columns.
    header = "Date,Project / Category,Description,Guest,Host,Service,Source\r\n"
    plain = "".join(f"2026-10-{i % 28 + 1:02d},Homelab,Routine patching round {i},,pve1,apt,Mark\r\n" for i in range(80))
    quoted = (
        '2026-11-25,Homelab / Storage,"Fitted 2.5"" SATA bay, moved scratch disk, re-ran fstab",,node-1,storage,Mark\r\n'
        '2026-11-26,Homelab / Storage,"Swapped the 3.5"" drive, then ""tested"" it",,nas,zfs,DocBot\r\n'
    )
    assert len(header + plain) > 4096
    path = tmp_path / "quoted.csv"
    path.write_bytes((header + plain + quoted).encode("utf-8"))
    run(changes_csv=str(path))

    assert ChangeEntry.objects.filter(host="pve1").count() == 80
    bay = ChangeEntry.objects.get(host="node-1")
    assert bay.title == 'Fitted 2.5" SATA bay, moved scratch disk, re-ran fstab'
    assert bay.service == "storage" and bay.source == "Mark" and bay.guest == ""
    assert bay.category.name == "Storage" and bay.entry_date.isoformat() == "2026-11-25"
    drive = ChangeEntry.objects.get(host="nas")
    assert drive.title == 'Swapped the 3.5" drive, then "tested" it'
    assert drive.service == "zfs" and drive.source == "DocBot"


def test_briefs_csv_keeps_escaped_quotes_and_commas(db, tmp_path):
    path = tmp_path / "quoted_briefs.csv"
    path.write_bytes(
        (
            'Brief,Project,Status,Priority,Rationale,Source bot\r\n'
            '"Add 2.5"" SATA bay, for scratch",Homelab,pending,High,"Faster, cheaper ""scratch"" space",mini lab bot\r\n'
        ).encode("utf-8")
    )
    run(briefs_csv=str(path))

    brief = Brief.objects.get()
    assert brief.title == 'Add 2.5" SATA bay, for scratch'
    assert brief.rationale == 'Faster, cheaper "scratch" space'
    assert brief.status == "queued" and brief.priority == "high" and brief.source == "mini lab bot"


def test_semicolon_delimited_csv_still_reads(db, tmp_path):
    path = tmp_path / "semicolon.csv"
    path.write_text('Date;Change;Host\n2026-11-27;"Fitted 2.5"" SATA bay; tidy, cabled";node-1\n', encoding="utf-8")
    run(changes_csv=str(path))
    assert ChangeEntry.objects.get(host="node-1").title == 'Fitted 2.5" SATA bay; tidy, cabled'


def test_change_log_single_line_titles(db, tmp_path):
    long_line = "Rebuilt the Proxmox cluster networking: moved corosync to its own VLAN, bonded the 2.5G NICs and re-IP'd all three nodes " * 2
    long_line = long_line.strip()
    short_line = "Upgraded Home Assistant to 2026.11"
    path = tmp_path / "change_log.csv"
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Date", "Change", "Host"])
        writer.writerow(["2026-11-20", long_line, "pve1"])
        writer.writerow(["2026-11-21", short_line, "ha"])
    run(changes_csv=str(path))

    long_entry = ChangeEntry.objects.get(host="pve1")
    assert len(long_line) > 120
    assert len(long_entry.title) == 120 and long_entry.title.endswith("…")
    assert long_line.startswith(long_entry.title[:-1])
    assert long_entry.description == long_line

    short_entry = ChangeEntry.objects.get(host="ha")
    assert short_entry.title == short_line and short_entry.description == ""

    run(changes_csv=str(path))
    assert ChangeEntry.objects.count() == 2


def test_change_log_long_description_only_row(db, tmp_path):
    line = "x" * 50 + " " + "y" * 100
    path = tmp_path / "desc_only.csv"
    path.write_text(f"Date,Description\n2026-11-22,{line}\n")
    run(changes_csv=str(path))
    entry = ChangeEntry.objects.get()
    assert len(entry.title) == 120 and entry.title.endswith("…") and entry.description == line


def test_all_sources_together(db, shipnote_db, changes_csv, briefs_csv):
    run(shipnote_db=str(shipnote_db), changes_csv=str(changes_csv), briefs_csv=str(briefs_csv))
    assert ChangeEntry.objects.count() == 6 and Brief.objects.count() == 4
    run(shipnote_db=str(shipnote_db), changes_csv=str(changes_csv), briefs_csv=str(briefs_csv))
    assert ChangeEntry.objects.count() == 6 and Brief.objects.count() == 4
