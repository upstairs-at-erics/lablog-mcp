"""Guests lookup table and multiple hosts / guests per change and brief."""

import importlib
import re

import pytest
from django.apps import apps

from changelog.models import Brief, ChangeEntry, Guest, Host
from changelog.namelists import join_names, split_names
from changelog.services import briefs as workflow
from changelog.services.filters import filter_briefs, filter_changes

from .test_mcp import tool_data, tool_error_text

SEAWEED_MOVE = "Migrate SeaweedFS Shelf node from ubuntu22-server to ubuntu24-db"


@pytest.fixture
def lab(db):
    hosts = {name: Host.objects.create(name=name) for name in ("pve1", "pve2", "pve10")}
    guests = {name: Guest.objects.create(name=name) for name in ("ubuntu22-server", "ubuntu24-db", "ubuntu24")}
    return hosts, guests


@pytest.fixture
def migration(homelab, lab):
    return ChangeEntry.objects.create(
        project=homelab, title=SEAWEED_MOVE, host="pve1, pve2", guest="ubuntu22-server, ubuntu24-db"
    )


# -- name lists -----------------------------------------------------------------------


def test_split_and_join_names():
    assert split_names(" pve1,pve2 , PVE1,, ") == ["pve1", "pve2"]
    assert split_names(["pve1", "pve2, pve10"]) == ["pve1", "pve2", "pve10"]
    assert split_names(None) == [] and join_names("") == ""
    assert join_names(["pve2", "pve1"]) == "pve2, pve1"


def test_entries_store_canonical_lists(homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="x", host="pve1,pve2 ,pve1", guest=" a ,b")
    entry.refresh_from_db()
    assert (entry.host, entry.guest) == ("pve1, pve2", "a, b")
    assert entry.hosts == ["pve1", "pve2"] and entry.guests == ["a", "b"]


def test_lookup_names_cannot_contain_commas(auth_client):
    response = auth_client.post("/system/guests/", {"name": "a,b", "sort_order": 0, "is_active": "on"})
    modal = response.content.decode().split('id="add-guest"', 1)[1]
    assert "data-open-on-load" in modal[:modal.index(">")]
    assert not Guest.objects.exists()


# -- exact filtering ------------------------------------------------------------------


def test_filters_match_whole_names_only(homelab, migration):
    ChangeEntry.objects.create(project=homelab, title="On pve10", host="pve10", guest="ubuntu24")
    ChangeEntry.objects.create(project=homelab, title="Only pve2", host="pve2")

    def titles(**params):
        return set(filter_changes(params).values_list("title", flat=True))

    assert titles(host="pve1") == {SEAWEED_MOVE}
    assert titles(host="PVE2") == {SEAWEED_MOVE, "Only pve2"}
    assert titles(host="pve10") == {"On pve10"}
    assert titles(guest="ubuntu24-db") == {SEAWEED_MOVE}
    assert titles(guest="ubuntu24") == {"On pve10"}
    assert titles(guest="ubuntu22-server", host="pve2") == {SEAWEED_MOVE}


def test_brief_filters_and_slug_lookup(homelab, lab):
    Brief.objects.create(project=homelab, title="Both", host="pve1, pve2", guest="ubuntu24-db")
    Brief.objects.create(project=homelab, title="Ten", host="pve10")
    lab[1]["ubuntu24-db"].slug = "db24"
    lab[1]["ubuntu24-db"].save()
    assert set(filter_briefs({"host": "pve2"}).values_list("title", flat=True)) == {"Both"}
    assert set(filter_briefs({"guest": "db24"}).values_list("title", flat=True)) == {"Both"}


# -- rename cascade -------------------------------------------------------------------


def test_host_rename_cascades_inside_lists(homelab, migration, lab):
    other = ChangeEntry.objects.create(project=homelab, title="Ten", host="pve10")
    brief = Brief.objects.create(project=homelab, title="b", host="PVE1, pve2")
    lab[0]["pve1"].name = "pve-main"
    lab[0]["pve1"].save()
    for row in (migration, other, brief):
        row.refresh_from_db()
    assert migration.host == "pve-main, pve2" and brief.host == "pve-main, pve2" and other.host == "pve10"


def test_guest_rename_cascades_and_counts_usage(homelab, migration, lab):
    Brief.objects.create(project=homelab, title="b", guest="ubuntu24-db")
    guest = lab[1]["ubuntu24-db"]
    assert guest.usage_count == 2 and lab[1]["ubuntu24"].usage_count == 0
    guest.name = "db-vm"
    guest.save()
    migration.refresh_from_db()
    assert migration.guest == "ubuntu22-server, db-vm"
    assert Brief.objects.get(title="b").guest == "db-vm"


# -- data migration -------------------------------------------------------------------


def test_migration_seeds_guests_and_keeps_values(homelab, db):
    Host.objects.create(name="pve1")
    rows = [
        ChangeEntry.objects.create(project=homelab, title="a", host="pve1", guest="docker"),
        ChangeEntry.objects.create(project=homelab, title="b", host="Cluster", guest="win11-laptop"),
        Brief.objects.create(project=homelab, title="c", host="pve1", guest="Docker"),
        Brief.objects.create(project=homelab, title="d", host="", guest=""),
    ]
    before = [(type(r), r.pk, r.host, r.guest) for r in rows]
    module = importlib.import_module("changelog.migrations.0006_guest_multi_hosts")
    module.forwards(apps, None)
    module.forwards(apps, None)
    assert sorted(Guest.objects.values_list("name", flat=True)) == ["docker", "win11-laptop"]
    assert Guest.objects.get(name="docker").default_host.name == "pve1"
    assert Guest.objects.get(name="win11-laptop").default_host is None
    after = [(model, pk, *model.objects.values_list("host", "guest").get(pk=pk)) for model, pk, *_ in before]
    assert after == before


# -- web forms & badges ---------------------------------------------------------------


def test_change_form_saves_several_hosts_and_guests(auth_client, homelab, lab):
    response = auth_client.post(
        "/changes/new/",
        {
            "project": homelab.pk, "entry_date": "2026-12-03", "title": SEAWEED_MOVE,
            "host": ["pve1", "pve2"], "guest": ["ubuntu22-server", "ubuntu24-db"],
        },
    )
    assert response.status_code == 302
    entry = ChangeEntry.objects.get(title=SEAWEED_MOVE)
    assert entry.hosts == ["pve1", "pve2"] and entry.guests == ["ubuntu22-server", "ubuntu24-db"]


def test_brief_form_shows_pills_with_current_selection(auth_client, homelab, lab):
    brief = Brief.objects.create(project=homelab, title="t", host="pve1, pve2", guest="legacy-vm")
    body = auth_client.get(f"/briefs/{brief.slug}/").content.decode()
    checked = set(re.findall(r'name="(host|guest)" value="([^"]+)" id="[^"]+" autocomplete="off" checked', body))
    assert checked == {("host", "pve1"), ("host", "pve2"), ("guest", "legacy-vm")}
    assert 'value="pve10"' in body and 'value="ubuntu24"' in body


def test_brief_form_rejects_unknown_guest(auth_client, homelab, lab):
    response = auth_client.post("/briefs/new/", {"project": homelab.pk, "title": "x", "status": "idea", "priority": "low", "guest": ["nope"]})
    assert response.status_code == 200 and not Brief.objects.filter(title="x").exists()


def test_each_name_is_its_own_badge(client, migration):
    for path in ("/", f"/changes/{migration.pk}/"):
        body = client.get(path, follow=True).content.decode()
        for href in ("/?host=pve1", "/?host=pve2", "/?guest=ubuntu22-server", "/?guest=ubuntu24-db"):
            assert f'href="{href}"' in body, (path, href)


def test_brief_badges_and_guest_dropdown(client, homelab, lab):
    brief = Brief.objects.create(project=homelab, title="t", host="pve1, pve2", guest="ubuntu24-db")
    body = client.get(f"/briefs/{brief.slug}/").content.decode()
    assert 'href="/briefs/?host=pve1"' in body and 'href="/briefs/?host=pve2"' in body
    body = client.get("/briefs/", {"guest": "ubuntu24-db"}).content.decode()
    assert '<select id="b-guest" name="guest"' in body and '<option value="ubuntu24-db" selected>' in body


def test_guest_filter_is_remembered(client, migration):
    client.get("/", {"guest": "ubuntu24-db"})
    response = client.get("/")
    assert response.status_code == 302 and "guest=ubuntu24-db" in response["Location"]


# -- System → Guests ------------------------------------------------------------------


def test_guest_pages_need_login(client):
    response = client.get("/system/guests/")
    assert response.status_code == 302 and "/login/" in response["Location"]


def test_guest_list_sorts_and_remembers(auth_client, lab):
    hosts, guests = lab
    guests["ubuntu22-server"].vmid = "VM 200"
    guests["ubuntu22-server"].default_host = hosts["pve2"]
    guests["ubuntu22-server"].save()
    guests["ubuntu24-db"].vmid = "CT 100"
    guests["ubuntu24-db"].default_host = hosts["pve1"]
    guests["ubuntu24-db"].is_active = False
    guests["ubuntu24-db"].save()

    def listed(sort):
        body = auth_client.get("/system/guests/", {"sort": sort}).content.decode()
        return re.findall(r"<td class=\"ps-4 text-white\">([^<]+)", body)

    assert listed("name") == ["ubuntu22-server", "ubuntu24", "ubuntu24-db"]
    assert listed("vmid") == ["ubuntu24-db", "ubuntu22-server", "ubuntu24"]
    assert listed("host")[:2] == ["ubuntu24-db", "ubuntu22-server"] and listed("host")[-1] == "ubuntu24"
    assert listed("status")[-1] == "ubuntu24-db"
    page = auth_client.get("/system/guests/", {"sort": "name"}).content.decode()
    assert "mdi-sort-ascending" in page and 'href="?sort=-name"' in page and "mdi-sort\"" in page
    assert auth_client.get("/system/guests/").status_code == 302
    remembered = auth_client.get("/system/guests/", follow=True)
    assert remembered.redirect_chain[-1][0].endswith("sort=name")
    assert auth_client.get("/system/guests/", {"sort": "nope"}).url == "/system/guests/"


def test_guest_edit_modal_saves(auth_client, lab):
    guest = lab[1]["ubuntu22-server"]
    page = auth_client.get("/system/guests/").content.decode()
    assert f'data-bs-target="#edit-guest-{guest.slug}"' in page
    assert "mdi-pencil-outline" in page and "mdi-delete-outline" in page and "btn-outline" not in page.split("guest-table", 1)[1].split("add-guest", 1)[0]
    response = auth_client.post("/system/guests/", {
        "edit_slug": guest.slug,
        f"{guest.slug}-name": "ubuntu22",
        f"{guest.slug}-slug": guest.slug,
        f"{guest.slug}-vmid": "CT 9",
        f"{guest.slug}-sort_order": 0,
        f"{guest.slug}-is_active": "on",
    })
    assert response.status_code == 302
    guest.refresh_from_db()
    assert (guest.name, guest.vmid) == ("ubuntu22", "CT 9")


def test_guest_crud_pages(auth_client, lab):
    response = auth_client.post(
        "/system/guests/",
        {"name": "omv-p", "vmid": "VM 108", "default_host": lab[0]["pve2"].pk, "sort_order": 0, "is_active": "on"},
    )
    assert response.status_code == 302
    guest = Guest.objects.get(name="omv-p")
    assert guest.vmid == "VM 108" and guest.default_host.name == "pve2"
    body = auth_client.get("/system/guests/").content.decode()
    assert "omv-p" in body and "VM 108" in body and 'href="/system/guests/"' in body
    assert 'data-bs-target="#add-guest"' in body and 'id="add-guest"' in body and "col-lg-4" not in body
    auth_client.post(f"/system/guests/{guest.pk}/edit/", {"name": "omv", "slug": guest.slug, "vmid": "VM 109", "sort_order": 0})
    guest.refresh_from_db()
    assert (guest.name, guest.vmid, guest.is_active) == ("omv", "VM 109", False)
    auth_client.post(f"/system/guests/{guest.pk}/delete/")
    assert not Guest.objects.filter(pk=guest.pk).exists()


# -- Brief → Change -------------------------------------------------------------------


def test_mark_done_carries_every_host_and_guest(auth_client, homelab, lab):
    brief = Brief.objects.create(project=homelab, title=SEAWEED_MOVE, host="pve1, pve2", guest="ubuntu22-server, ubuntu24-db")
    auth_client.post(f"/briefs/{brief.slug}/complete/", {"log_change": "on", "author": "Mark"})
    entry = brief.changes.get()
    assert entry.host == "pve1, pve2" and entry.guest == "ubuntu22-server, ubuntu24-db"


def test_complete_brief_accepts_list_overrides(homelab, lab):
    brief = Brief.objects.create(project=homelab, title="t", host="pve1", guest="ubuntu24")
    _brief, _note, entry = workflow.complete_brief(brief, change={"hosts": ["PVE2", "pve10"]})
    assert entry.host == "pve2, pve10" and entry.guest == "ubuntu24"


# -- REST API -------------------------------------------------------------------------


def test_api_accepts_single_strings_and_returns_lists(api, homelab, lab):
    data = api.post("/api/v1/changes/", {"project": "homelab", "title": "x", "host": "PVE1", "guest": "Ubuntu24-DB"}).json()
    assert (data["host"], data["hosts"], data["guest"], data["guests"]) == ("pve1", ["pve1"], "ubuntu24-db", ["ubuntu24-db"])


def test_api_accepts_lists_for_changes_and_briefs(api, homelab, lab):
    payload = {"project": "homelab", "title": SEAWEED_MOVE, "hosts": ["pve1", "PVE2"], "guests": ["ubuntu22-server", "ubuntu24-db"]}
    for path in ("/api/v1/changes/", "/api/v1/briefs/"):
        response = api.post(path, payload)
        assert response.status_code == 201, response.content
        data = response.json()
        assert data["hosts"] == ["pve1", "pve2"] and data["host"] == "pve1, pve2"
        assert data["guests"] == ["ubuntu22-server", "ubuntu24-db"]


def test_api_patch_replaces_list_and_keeps_unknown_names(api, homelab, lab):
    brief = Brief.objects.create(project=homelab, title="t", host="pve1")
    data = api.patch(f"/api/v1/briefs/{brief.ref}/", {"host": ["pve2", "new-box"]}).json()
    assert data["hosts"] == ["pve2", "new-box"]
    assert api.patch(f"/api/v1/briefs/{brief.ref}/", {"hosts": []}).json()["host"] == ""
    assert api.patch(f"/api/v1/briefs/{brief.ref}/", {"host": [1, 2]}).status_code == 400


def test_api_filters_by_one_of_several_hosts(api, homelab, migration):
    ChangeEntry.objects.create(project=homelab, title="Ten", host="pve10")
    titles = {row["title"] for row in api.get("/api/v1/changes/", {"host": "pve2"}).json()["results"]}
    assert titles == {SEAWEED_MOVE}


def test_api_complete_with_guest_list(api, homelab, lab):
    brief = Brief.objects.create(project=homelab, title="t", host="pve1, pve2")
    data = api.post(f"/api/v1/briefs/{brief.ref}/complete/", {"guests": ["ubuntu24-db"]}).json()
    assert data["change"]["hosts"] == ["pve1", "pve2"] and data["change"]["guests"] == ["ubuntu24-db"]


def test_guest_api_crud(api, lab):
    data = api.post("/api/v1/guests/", {"name": "pbs", "vmid": "CT 800", "default_host": "pve1"}).json()
    assert data["slug"] == "pbs" and data["default_host_name"] == "pve1" and data["vmid"] == "CT 800"
    assert api.patch("/api/v1/guests/pbs/", {"name": "pbs-main"}).json()["name"] == "pbs-main"
    names = {row["name"] for row in api.get("/api/v1/guests/", {"host": "pve1"}).json()["results"]}
    assert names == {"pbs-main"}
    assert api.post("/api/v1/guests/", {"name": "a, b"}).status_code == 400
    assert api.delete("/api/v1/guests/pbs-main/").status_code == 204


# -- MCP ------------------------------------------------------------------------------


def test_log_change_with_lists_and_single(mcp, homelab, lab):
    data = tool_data(mcp.call(
        "log_change", project="homelab", title=SEAWEED_MOVE, description="x",
        hosts=["pve1", "pve2"], guests=["UBUNTU22-SERVER", "ubuntu24-db"],
    ))
    assert data["change"]["hosts"] == ["pve1", "pve2"]
    assert data["change"]["guests"] == ["ubuntu22-server", "ubuntu24-db"]
    data = tool_data(mcp.call("log_change", project="homelab", title="y", description="x", host="PVE10", guest="ubuntu24"))
    assert data["change"]["host"] == "pve10" and data["change"]["guests"] == ["ubuntu24"]


def test_create_brief_and_update_status_with_lists(mcp, homelab, lab):
    brief = tool_data(mcp.call("create_brief", project="homelab", title=SEAWEED_MOVE, description="x", host="pve1, pve2"))["brief"]
    assert brief["hosts"] == ["pve1", "pve2"]
    data = tool_data(mcp.call(
        "update_brief_status", ref=brief["ref"], status="done", log_change=True, guests=["ubuntu22-server", "ubuntu24-db"],
    ))
    assert data["brief"]["guests"] == ["ubuntu22-server", "ubuntu24-db"]
    assert data["change"]["hosts"] == ["pve1", "pve2"] and data["change"]["guests"] == ["ubuntu22-server", "ubuntu24-db"]


def test_list_changes_filters_exactly(mcp, homelab, migration):
    ChangeEntry.objects.create(project=homelab, title="Ten", host="pve10")
    assert tool_data(mcp.call("list_changes", host="pve1"))["count"] == 1
    assert tool_data(mcp.call("list_briefs", guest="ubuntu24-db"))["count"] == 0


def test_guest_tools(mcp, lab):
    data = tool_data(mcp.call("upsert_guest", name="hassios", vmid="VM 100", default_host="pve2"))
    assert data["created"] and data["guest"]["default_host"] == "pve2"
    data = tool_data(mcp.call("upsert_guest", guest="hassios", vmid="VM 101"))
    assert not data["created"] and data["guest"]["vmid"] == "VM 101"
    names = {g["name"] for g in tool_data(mcp.call("list_guests", host="pve2"))["guests"]}
    assert names == {"hassios"}
    assert tool_data(mcp.call("delete_guest", guest="hassios"))["deleted"] == "hassios"
    assert "Unknown guest" in tool_error_text(mcp.call("delete_guest", guest="hassios"))
