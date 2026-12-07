import re

import pytest
from django.core.management import call_command

from changelog.models import Brief, ChangeEntry, Host, Service

from .conftest import BearerClient
from .test_mcp import tool_data, tool_error_text


@pytest.fixture
def p5(db):
    return Host.objects.get(slug="node-1")


@pytest.fixture
def pve1(db):
    return Host.objects.create(name="pve1")


@pytest.fixture
def seaweed(pve1):
    return Service.objects.create(name="SeaweedFS", description="Object store", default_host=pve1)


# -- model & seed ---------------------------------------------------------------------


def test_active_lablog_is_seeded_on_p5(p5):
    service = Service.objects.get(slug="lablog-app")
    assert service.name == "lablog-app" and service.default_host == p5 and service.is_active


def test_seed_command_is_idempotent(db, capsys):
    call_command("seed_lablog")
    assert Service.objects.filter(slug="lablog-app").count() == 1
    assert "0 service(s)" in capsys.readouterr().out


def test_rename_cascades_to_changes_and_briefs(seaweed, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="Bucket", service="seaweedfs")
    brief = Brief.objects.create(project=homelab, title="Replicate", service="SeaweedFS")
    other = ChangeEntry.objects.create(project=homelab, title="Other", service="minio")
    seaweed.name = "SeaweedFS S3"
    seaweed.save()
    entry.refresh_from_db(), brief.refresh_from_db(), other.refresh_from_db()
    assert entry.service == brief.service == "SeaweedFS S3" and other.service == "minio"


def test_delete_keeps_history_and_host_delete_clears_default(seaweed, pve1, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="Bucket", service="SeaweedFS")
    pve1.delete()
    seaweed.refresh_from_db()
    assert seaweed.default_host is None
    seaweed.delete()
    entry.refresh_from_db()
    assert entry.service == "SeaweedFS"


def test_usage_count(seaweed, homelab):
    ChangeEntry.objects.create(project=homelab, title="a", service="seaweedfs")
    Brief.objects.create(project=homelab, title="b", service="SeaweedFS")
    assert seaweed.usage_count == 2


# -- web: System → Services -----------------------------------------------------------


def test_services_page_requires_login(client, db):
    response = client.get("/system/services/")
    assert response.status_code == 302 and "/login" in response["Location"]


def test_services_page_lists(auth_client, seaweed):
    body = auth_client.get("/system/services/").content.decode()
    assert "lablog-app" in body and "SeaweedFS" in body and "pve1" in body and "node-1" in body
    assert 'data-bs-target="#add-service"' in body and 'id="add-service"' in body and "col-lg-4" not in body
    assert "mdi-pencil-outline" in body and "mdi-delete-outline" in body and "sort-head" in body


def test_services_page_sorts_and_remembers(auth_client, seaweed):
    seaweed.is_active = False
    seaweed.save()
    names = lambda sort: re.findall(r"<td class=\"ps-4 text-white\">([^<]+)", auth_client.get("/system/services/", {"sort": sort}).content.decode())
    assert names("name") == sorted(names("name"), key=str.casefold)
    assert names("status")[-1] == "SeaweedFS"
    assert auth_client.get("/system/services/").status_code == 302
    remembered = auth_client.get("/system/services/", follow=True)
    assert remembered.redirect_chain[-1][0].endswith("sort=status")
    assert auth_client.get("/system/services/", {"sort": "nope"}).url == "/system/services/"


def test_system_menu_has_services_under_hosts(auth_client):
    body = auth_client.get("/").content.decode()
    assert body.index('href="/system/hosts/"') < body.index('href="/system/services/"')


def test_create_service(auth_client, pve1):
    response = auth_client.post("/system/services/", {"name": "Grafana", "default_host": pve1.pk, "sort_order": 0, "is_active": "on"})
    assert response.status_code == 302
    service = Service.objects.get(name="Grafana")
    assert service.slug == "grafana" and service.default_host == pve1


def test_create_duplicate_case_insensitive(auth_client, db):
    response = auth_client.post("/system/services/", {"name": "LABLOG-APP", "sort_order": 0})
    html = response.content.decode()
    modal = html[html.index('id="add-service"'):]
    assert response.status_code == 200 and "already exists" in modal
    assert "data-open-on-load" in modal[:modal.index(">")]


def test_edit_service_renames(auth_client, seaweed, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="a", service="SeaweedFS")
    response = auth_client.post(
        f"/system/services/{seaweed.pk}/edit/", {"name": "Seaweed", "slug": seaweed.slug, "sort_order": 0, "is_active": "on"}
    )
    assert response.status_code == 302
    entry.refresh_from_db()
    assert entry.service == "Seaweed"


def test_delete_service(auth_client, seaweed):
    assert auth_client.post(f"/system/services/{seaweed.pk}/delete/").status_code == 302
    assert not Service.objects.filter(pk=seaweed.pk).exists()


def test_change_form_service_dropdown(auth_client, seaweed):
    Service.objects.create(name="retired-app", is_active=False)
    body = auth_client.get("/changes/new/").content.decode()
    assert '<select name="service"' in body
    assert 'value="SeaweedFS"' in body and 'value="lablog-app"' in body and 'value="retired-app"' not in body


def test_brief_form_keeps_legacy_service(auth_client, brief):
    brief.service = "legacy-app"
    brief.save()
    body = auth_client.get(f"/briefs/{brief.slug}/").content.decode()
    assert '<select name="service"' in body and 'value="legacy-app" selected' in body


def test_brief_form_saves_service(auth_client, homelab, seaweed):
    response = auth_client.post(
        "/briefs/new/", {"project": homelab.pk, "title": "Tiered storage", "status": "idea", "priority": "medium", "service": "SeaweedFS"}
    )
    assert response.status_code == 302
    assert Brief.objects.get(title="Tiered storage").service == "SeaweedFS"


# -- API ------------------------------------------------------------------------------


def test_api_requires_auth(client, db):
    assert client.get("/api/v1/services/").status_code == 401


def test_api_list_filters(api, seaweed):
    Service.objects.create(name="retired-app", is_active=False)
    names = lambda **q: {s["name"] for s in api.get("/api/v1/services/", q).json()["results"]}  # noqa: E731
    assert names() == {"lablog-app", "SeaweedFS", "retired-app"}
    assert names(active="true") == {"lablog-app", "SeaweedFS"}
    assert names(active="false") == {"retired-app"}
    assert names(host="node-1") == {"lablog-app"}
    assert names(host="PVE1") == {"SeaweedFS"}
    assert names(q="object") == {"SeaweedFS"}


@pytest.mark.parametrize("ref", ["id", "seaweedfs", "SEAWEEDFS"])
def test_api_retrieve_by_id_slug_or_name(api, seaweed, ref):
    ref = seaweed.pk if ref == "id" else ref
    body = api.get(f"/api/v1/services/{ref}/").json()
    assert body["name"] == "SeaweedFS" and body["default_host"] == "pve1" and body["default_host_name"] == "pve1"


def test_api_create_with_host_by_name(api, pve1):
    response = api.post("/api/v1/services/", {"name": "Grafana", "default_host": "PVE1"})
    assert response.status_code == 201, response.content
    assert Service.objects.get(name="Grafana").default_host == pve1


def test_api_create_unknown_host_is_400(api, db):
    response = api.post("/api/v1/services/", {"name": "Grafana", "default_host": "nope"})
    assert response.status_code == 400 and "default_host" in response.json()


def test_api_create_duplicate_is_400(api, seaweed):
    assert api.post("/api/v1/services/", {"name": "seaweedfs"}).status_code == 400


def test_api_patch_rename_and_clear_host(api, seaweed, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="a", service="SeaweedFS")
    response = api.patch("/api/v1/services/seaweedfs/", {"name": "Seaweed", "default_host": None})
    assert response.status_code == 200, response.content
    seaweed.refresh_from_db(), entry.refresh_from_db()
    assert seaweed.name == "Seaweed" and seaweed.default_host is None and entry.service == "Seaweed"


def test_api_put(api, seaweed, p5):
    response = api.put(f"/api/v1/services/{seaweed.pk}/", {"name": "SeaweedFS", "default_host": "node-1", "is_active": False})
    assert response.status_code == 200, response.content
    seaweed.refresh_from_db()
    assert seaweed.default_host == p5 and not seaweed.is_active


def test_api_delete(api, seaweed):
    assert api.delete("/api/v1/services/SeaweedFS/").status_code == 204
    assert not Service.objects.filter(pk=seaweed.pk).exists()


def test_api_read_only_token(make_token, db):
    _token, raw = make_token("ro", can_write=False)
    ro = BearerClient(raw)
    assert ro.get("/api/v1/services/").status_code == 200
    assert ro.post("/api/v1/services/", {"name": "x"}).status_code == 403


# -- canonical host / service names ---------------------------------------------------


def test_api_change_normalizes_host_and_service(api, seaweed):
    response = api.post(
        "/api/v1/changes/", {"project": "homelab", "title": "Bucket policy", "host": "PVE1", "service": "seaweedfs"}
    )
    assert response.status_code == 201, response.content
    assert response.json()["host"] == "pve1" and response.json()["service"] == "SeaweedFS"


def test_api_brief_normalizes_by_slug(api, p5):
    response = api.post(
        "/api/v1/briefs/", {"project": "homelab", "title": "Backups", "host": "NODE-1", "service": "Lablog-App"}
    )
    assert response.status_code == 201, response.content
    brief = Brief.objects.get(title="Backups")
    assert brief.host == "node-1" and brief.service == "lablog-app"


def test_api_patch_normalizes(api, seaweed, change):
    api.patch(f"/api/v1/changes/{change.pk}/", {"service": "SEAWEEDFS"})
    change.refresh_from_db()
    assert change.service == "SeaweedFS"


def test_unknown_values_are_kept_as_typed(api, db):
    response = api.post("/api/v1/changes/", {"project": "homelab", "title": "x", "host": "NewBox", "service": "NewApp"})
    assert response.json()["host"] == "NewBox" and response.json()["service"] == "NewApp"
    assert not Host.objects.filter(name="NewBox").exists()


def test_mcp_log_change_normalizes(mcp, seaweed):
    data = tool_data(mcp.call("log_change", project="homelab", title="Bucket", description="x", host="pve1 ", service="seaweedFS"))
    assert data["change"]["host"] == "pve1" and data["change"]["service"] == "SeaweedFS"


def test_mcp_create_brief_normalizes(mcp, seaweed):
    data = tool_data(mcp.call("create_brief", project="homelab", title="Tier", description="x", host="PVE1", service="seaweedfs"))
    assert data["brief"]["host"] == "pve1" and data["brief"]["service"] == "SeaweedFS"


def test_brief_completion_change_normalizes(api, seaweed, homelab):
    brief = Brief.objects.create(project=homelab, title="Tier", host="PVE1", service="seaweedfs")
    body = api.post(f"/api/v1/briefs/{brief.pk}/complete/", {}).json()
    assert body["change"]["host"] == "pve1" and body["change"]["service"] == "SeaweedFS"


# -- MCP service tools ----------------------------------------------------------------


def test_mcp_list_services(mcp, seaweed):
    Service.objects.create(name="retired-app", is_active=False)
    names = lambda **a: {s["name"] for s in tool_data(mcp.call("list_services", **a))["services"]}  # noqa: E731
    assert names() == {"lablog-app", "SeaweedFS", "retired-app"}
    assert names(active=True) == {"lablog-app", "SeaweedFS"}
    assert names(active=False) == {"retired-app"}
    assert names(host="node-1") == {"lablog-app"}
    assert names(q="object") == {"SeaweedFS"}


def test_mcp_upsert_service_creates_with_host(mcp, pve1):
    data = tool_data(mcp.call("upsert_service", name="Grafana", default_host="pve1", description="Dashboards"))
    assert data["created"] is True and data["service"]["default_host"] == "pve1"


def test_mcp_upsert_service_updates_by_name(mcp, seaweed):
    data = tool_data(mcp.call("upsert_service", name="seaweedfs", description="S3-compatible store"))
    assert data["created"] is False
    seaweed.refresh_from_db()
    assert seaweed.description == "S3-compatible store" and seaweed.name == "seaweedfs"


def test_mcp_upsert_service_renames_and_clears_host(mcp, seaweed, homelab):
    brief = Brief.objects.create(project=homelab, title="b", service="SeaweedFS")
    data = tool_data(mcp.call("upsert_service", service="seaweedfs", name="Seaweed", default_host=None))
    assert data["service"]["name"] == "Seaweed" and data["service"]["default_host"] is None
    brief.refresh_from_db()
    assert brief.service == "Seaweed"


def test_mcp_upsert_service_errors(mcp, seaweed):
    assert "Give `service`" in tool_error_text(mcp.call("upsert_service", description="x"))
    assert "Unknown service" in tool_error_text(mcp.call("upsert_service", service="nope", name="x"))
    assert "Unknown host" in tool_error_text(mcp.call("upsert_service", name="Grafana", default_host="nope"))
    assert "already exists" in tool_error_text(mcp.call("upsert_service", service="seaweedfs", name="lablog-app"))


def test_mcp_delete_service(mcp, seaweed):
    assert tool_data(mcp.call("delete_service", service="SeaweedFS"))["deleted"] == "SeaweedFS"
    assert "Unknown service" in tool_error_text(mcp.call("delete_service", service="SeaweedFS"))


def test_mcp_read_only_cannot_upsert_service(make_token, mcp_factory, db):
    _token, raw = make_token("ro", can_write=False)
    assert mcp_factory(raw).call("upsert_service", name="x").status_code == 403


# -- clickable filter badges ----------------------------------------------------------


@pytest.fixture
def tagged(homelab, networking):
    return ChangeEntry.objects.create(
        project=homelab, category=networking, title="Tagged change", host="pve1", guest="lxc-105", service="SeaweedFS"
    )


FOCUS_HOMELAB = "/focus/homelab/?next=%2F"
FOCUS_HOMELAB_NETWORKING = "/focus/homelab/?next=%2F%3Fcategory%3Dnetworking"


def test_changelog_row_badges_link_to_filters(client, tagged):
    body = client.get("/").content.decode()
    assert f'href="{FOCUS_HOMELAB}"' in body and f'href="{FOCUS_HOMELAB_NETWORKING}"' in body
    assert 'href="/?host=pve1"' in body and 'href="/?guest=lxc-105"' in body and 'href="/?service=SeaweedFS"' in body
    assert f'href="/changes/{tagged.pk}/" class="fw-semibold text-white text-decoration-none stretched-link"' in body


def test_focused_changelog_badges_filter_in_place(client, tagged):
    client.get("/focus/homelab/")
    body = client.get("/", {"q": ""}).content.decode()
    assert 'href="/?category=networking"' in body and 'href="/?host=pve1"' in body
    assert FOCUS_HOMELAB not in body


def test_change_detail_badges_link_to_changelog(client, tagged):
    body = client.get(f"/changes/{tagged.pk}/").content.decode()
    for href in (FOCUS_HOMELAB, FOCUS_HOMELAB_NETWORKING, "/?host=pve1", "/?guest=lxc-105", "/?service=SeaweedFS"):
        assert f'href="{href}"' in body


def test_badge_values_are_url_encoded(client, homelab):
    ChangeEntry.objects.create(project=homelab, title="x", service="Home Assistant & Co")
    assert 'href="/?service=Home+Assistant+%26+Co"' in client.get("/").content.decode()


def test_brief_list_and_detail_badges(client, homelab):
    brief = Brief.objects.create(project=homelab, title="Tier", host="pve1", guest="vm-200", service="SeaweedFS")
    for body in (client.get("/briefs/").content.decode(), client.get(f"/briefs/{brief.slug}/").content.decode()):
        for href in ("/focus/homelab/?next=%2Fbriefs%2F", "/briefs/?host=pve1", "/briefs/?guest=vm-200", "/briefs/?service=SeaweedFS"):
            assert f'href="{href}"' in body


def test_clicking_a_filter_link_filters(client, homelab, seaweed):
    ChangeEntry.objects.create(project=homelab, title="On seaweed", service="SeaweedFS")
    ChangeEntry.objects.create(project=homelab, title="On grafana", service="grafana")
    body = client.get("/", {"service": "SeaweedFS"}).content.decode()
    assert "On seaweed" in body and "On grafana" not in body
    Brief.objects.create(project=homelab, title="Brief on pve1", host="pve1")
    Brief.objects.create(project=homelab, title="Brief on nas", host="nas")
    body = client.get("/briefs/", {"host": "pve1"}).content.decode()
    assert "Brief on pve1" in body and "Brief on nas" not in body


def test_filter_bars_have_host_and_service_dropdowns(client, seaweed):
    for path in ("/", "/briefs/"):
        body = client.get(path, {"host": "pve1"}).content.decode()
        assert 'name="host" class="form-select' in body and 'name="service" class="form-select' in body
        assert '<option value="pve1" selected>' in body and '<option value="SeaweedFS">' in body
    assert 'name="guest"' in client.get("/briefs/", follow=True).content.decode()


def test_brief_host_service_guest_filters_persist(client, db):
    client.get("/briefs/", {"host": "pve1", "service": "SeaweedFS", "guest": "vm-200"})
    location = client.get("/briefs/")["Location"]
    assert "host=pve1" in location and "service=SeaweedFS" in location and "guest=vm-200" in location
