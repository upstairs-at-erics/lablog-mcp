import re

import pytest
from django.core.management import call_command

from changelog.models import Brief, ChangeEntry, Host

from .test_mcp import tool_data, tool_error_text


@pytest.fixture
def pve1(db):
    return Host.objects.create(name="pve1", address="192.0.2.10", description="Proxmox node")


# -- model & seed ---------------------------------------------------------------------


def test_p5_nvme_is_seeded(db):
    host = Host.objects.get(slug="node-1")
    assert host.name == "node-1" and host.is_active


def test_seed_command_is_idempotent(db, capsys):
    call_command("seed_lablog")
    assert Host.objects.filter(slug="node-1").count() == 1
    assert "0 host(s)" in capsys.readouterr().out


def test_slug_generated(db):
    assert Host.objects.create(name="Mini PC 2").slug == "mini-pc-2"


def test_rename_updates_changes_and_briefs(pve1, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="Kernel update", host="PVE1")
    brief = Brief.objects.create(project=homelab, title="Add RAM", host="pve1")
    other = ChangeEntry.objects.create(project=homelab, title="Elsewhere", host="pve2")
    pve1.name = "pve-main"
    pve1.save()
    entry.refresh_from_db(), brief.refresh_from_db(), other.refresh_from_db()
    assert entry.host == "pve-main" and brief.host == "pve-main" and other.host == "pve2"


def test_usage_count(pve1, homelab):
    ChangeEntry.objects.create(project=homelab, title="a", host="pve1")
    Brief.objects.create(project=homelab, title="b", host="PVE1")
    assert pve1.usage_count == 2


# -- web ------------------------------------------------------------------------------


def test_hosts_page_requires_login(client, db):
    response = client.get("/system/hosts/")
    assert response.status_code == 302 and "/login" in response["Location"]


def test_hosts_page_lists_hosts(auth_client, pve1):
    body = auth_client.get("/system/hosts/").content.decode()
    assert "node-1" in body and "pve1" in body and "192.0.2.10" in body
    assert 'data-bs-target="#add-host"' in body and 'id="add-host"' in body
    assert "col-lg-4" not in body
    assert "mdi-pencil-outline" in body and "mdi-delete-outline" in body and "sort-head" in body


def test_hosts_page_sorts_and_remembers(auth_client, pve1):
    pve1.is_active = False
    pve1.save()
    names = lambda sort: re.findall(r"<td class=\"ps-4 text-white\">([^<]+)", auth_client.get("/system/hosts/", {"sort": sort}).content.decode())
    assert names("name") == sorted(names("name"), key=str.casefold)
    assert names("status")[-1] == "pve1"
    assert auth_client.get("/system/hosts/").status_code == 302
    remembered = auth_client.get("/system/hosts/", follow=True)
    assert remembered.redirect_chain[-1][0].endswith("sort=status")
    assert auth_client.get("/system/hosts/", {"sort": "nope"}).url == "/system/hosts/"


def test_system_menu_links_hosts(auth_client):
    assert 'href="/system/hosts/"' in auth_client.get("/").content.decode()


def test_create_host(auth_client, db):
    response = auth_client.post("/system/hosts/", {"name": "nas", "address": "10.0.0.5", "sort_order": 20, "is_active": "on"})
    assert response.status_code == 302
    assert Host.objects.get(name="nas").slug == "nas"


def test_create_duplicate_name_case_insensitive(auth_client, db):
    response = auth_client.post("/system/hosts/", {"name": "NODE-1", "sort_order": 0})
    html = response.content.decode()
    modal = html[html.index('id="add-host"'):]
    assert response.status_code == 200 and "already exists" in modal
    assert "data-open-on-load" in modal[:modal.index(">")]
    assert Host.objects.filter(name__iexact="node-1").count() == 1


def test_edit_host(auth_client, pve1):
    response = auth_client.post(
        f"/system/hosts/{pve1.pk}/edit/", {"name": "pve1", "slug": pve1.slug, "address": "192.0.2.11", "sort_order": 0}
    )
    assert response.status_code == 302
    pve1.refresh_from_db()
    assert pve1.address == "192.0.2.11" and not pve1.is_active


def test_delete_host(auth_client, pve1, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="a", host="pve1")
    assert auth_client.post(f"/system/hosts/{pve1.pk}/delete/").status_code == 302
    assert not Host.objects.filter(pk=pve1.pk).exists()
    entry.refresh_from_db()
    assert entry.host == "pve1"


def test_delete_requires_post(auth_client, pve1):
    assert auth_client.get(f"/system/hosts/{pve1.pk}/delete/").status_code == 405


def test_change_form_offers_active_hosts(auth_client, pve1):
    Host.objects.create(name="old-box", is_active=False)
    body = auth_client.get("/changes/new/").content.decode()
    assert 'type="checkbox" class="btn-check" name="host"' in body
    assert 'value="node-1"' in body and 'value="pve1"' in body and 'value="old-box"' not in body


def test_brief_form_keeps_legacy_host(auth_client, brief):
    brief.host = "legacy-host"
    brief.save()
    body = auth_client.get(f"/briefs/{brief.slug}/").content.decode()
    assert re.search(r'value="legacy-host" id="id_host_\d+" autocomplete="off" checked', body)


def test_change_form_saves_chosen_host(auth_client, homelab):
    response = auth_client.post(
        "/changes/new/", {"project": homelab.pk, "entry_date": "2026-12-03", "title": "Docker prune", "host": "node-1"}
    )
    assert response.status_code == 302
    assert ChangeEntry.objects.get(title="Docker prune").host == "node-1"


def test_change_form_rejects_unknown_host(auth_client, homelab):
    response = auth_client.post(
        "/changes/new/", {"project": homelab.pk, "entry_date": "2026-12-03", "title": "x", "host": "made-up"}
    )
    assert response.status_code == 200
    assert not ChangeEntry.objects.filter(title="x").exists()


# -- API ------------------------------------------------------------------------------


def test_api_requires_auth(client, db):
    assert client.get("/api/v1/hosts/").status_code == 401


def test_api_list_and_filters(api, pve1):
    Host.objects.create(name="old-box", is_active=False)
    names = lambda **q: {h["name"] for h in api.get("/api/v1/hosts/", q).json()["results"]}  # noqa: E731
    assert names() == {"node-1", "pve1", "old-box"}
    assert names(active="true") == {"node-1", "pve1"}
    assert names(active="false") == {"old-box"}
    assert names(q="proxmox") == {"pve1"}


@pytest.mark.parametrize("ref", ["id", "pve1", "PVE1"])
def test_api_retrieve_by_id_slug_or_name(api, pve1, ref):
    ref = pve1.pk if ref == "id" else ref
    body = api.get(f"/api/v1/hosts/{ref}/").json()
    assert body["name"] == "pve1" and body["address"] == "192.0.2.10" and body["usage_count"] == 0


def test_api_create(api, db):
    response = api.post("/api/v1/hosts/", {"name": "nas", "address": "10.0.0.5", "description": "TrueNAS"})
    assert response.status_code == 201, response.content
    assert response.json()["slug"] == "nas"
    assert Host.objects.get(name="nas").description == "TrueNAS"


def test_api_create_duplicate_is_400(api, db):
    response = api.post("/api/v1/hosts/", {"name": "NODE-1"})
    assert response.status_code == 400 and "name" in response.json()


def test_api_patch_and_rename(api, pve1, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="a", host="pve1")
    response = api.patch("/api/v1/hosts/pve1/", {"name": "pve-main", "is_active": False})
    assert response.status_code == 200, response.content
    pve1.refresh_from_db(), entry.refresh_from_db()
    assert pve1.name == "pve-main" and not pve1.is_active and entry.host == "pve-main"


def test_api_delete(api, pve1):
    assert api.delete("/api/v1/hosts/pve1/").status_code == 204
    assert not Host.objects.filter(pk=pve1.pk).exists()


def test_api_unknown_host_is_404(api, db):
    assert api.get("/api/v1/hosts/nope/").status_code == 404


def test_api_read_only_token_cannot_write(make_token, db):
    from .conftest import BearerClient

    _token, raw = make_token("ro", can_write=False)
    ro = BearerClient(raw)
    assert ro.get("/api/v1/hosts/").status_code == 200
    assert ro.post("/api/v1/hosts/", {"name": "nas"}).status_code == 403


# -- MCP ------------------------------------------------------------------------------


def test_mcp_list_hosts(mcp, pve1):
    Host.objects.create(name="old-box", is_active=False)
    assert {h["name"] for h in tool_data(mcp.call("list_hosts"))["hosts"]} == {"node-1", "pve1"}
    assert "old-box" in {h["name"] for h in tool_data(mcp.call("list_hosts", include_inactive=True))["hosts"]}
    assert {h["name"] for h in tool_data(mcp.call("list_hosts", q="192.0.2"))["hosts"]} == {"pve1"}


def test_mcp_upsert_creates(mcp, db):
    data = tool_data(mcp.call("upsert_host", name="nas", address="10.0.0.5"))
    assert data["created"] is True and data["host"]["slug"] == "nas"


def test_mcp_upsert_updates_by_name(mcp, pve1):
    data = tool_data(mcp.call("upsert_host", name="PVE1", address="100.64.0.99"))
    assert data["created"] is False
    pve1.refresh_from_db()
    assert pve1.address == "100.64.0.99" and pve1.name == "PVE1"


def test_mcp_upsert_renames_by_ref(mcp, pve1, homelab):
    brief = Brief.objects.create(project=homelab, title="Add RAM", host="pve1")
    data = tool_data(mcp.call("upsert_host", host="pve1", name="pve-main", is_active=False))
    assert data["host"]["name"] == "pve-main" and data["host"]["is_active"] is False
    brief.refresh_from_db()
    assert brief.host == "pve-main"


def test_mcp_upsert_errors(mcp, pve1):
    assert "Give `host`" in tool_error_text(mcp.call("upsert_host", address="x"))
    assert "Unknown host" in tool_error_text(mcp.call("upsert_host", host="nope", name="x"))
    assert "already exists" in tool_error_text(mcp.call("upsert_host", host="pve1", name="node-1"))


def test_mcp_delete_host(mcp, pve1):
    assert tool_data(mcp.call("delete_host", host="pve1"))["deleted"] == "pve1"
    assert not Host.objects.filter(name="pve1").exists()
    assert "Unknown host" in tool_error_text(mcp.call("delete_host", host="pve1"))


def test_mcp_read_only_token_cannot_upsert(make_token, mcp_factory, db):
    _token, raw = make_token("ro", can_write=False)
    assert mcp_factory(raw).call("upsert_host", name="nas").status_code == 403
