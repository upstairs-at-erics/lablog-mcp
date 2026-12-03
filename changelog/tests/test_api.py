import pytest
from django.test import Client

from changelog.models import Brief, BriefNote, Category, ChangeEntry, Project
from changelog.tests.conftest import BearerClient

API_GET_PATHS = [
    "/api/v1/",
    "/api/v1/projects/",
    "/api/v1/projects/homelab/",
    "/api/v1/categories/",
    "/api/v1/changes/",
    "/api/v1/briefs/",
    "/api/v1/system/status/",
]
API_POST_PATHS = ["/api/v1/projects/", "/api/v1/categories/", "/api/v1/changes/", "/api/v1/briefs/"]


# -- authentication -------------------------------------------------------------------


@pytest.mark.parametrize("path", API_GET_PATHS)
def test_unauthenticated_get_is_401(client, db, path):
    response = client.get(path)
    assert response.status_code == 401
    assert response["WWW-Authenticate"].startswith("Bearer")


@pytest.mark.parametrize("path", API_POST_PATHS)
def test_unauthenticated_post_is_401(client, db, path):
    response = client.post(path, {"name": "x", "title": "x", "project": "homelab"}, content_type="application/json")
    assert response.status_code == 401
    assert not Project.objects.filter(name="x").exists()


def test_unauthenticated_brief_actions_are_401(client, brief):
    for suffix in ("notes/", "complete/"):
        assert client.post(f"/api/v1/briefs/{brief.slug}/{suffix}", {}, content_type="application/json").status_code == 401
    assert client.delete(f"/api/v1/briefs/{brief.slug}/").status_code == 401
    assert Brief.objects.filter(pk=brief.pk).exists()


def test_bad_or_revoked_token_is_401(make_token):
    token, raw = make_token()
    assert BearerClient("llg_nope").get("/api/v1/projects/").status_code == 401
    token.is_active = False
    token.save()
    assert BearerClient(raw).get("/api/v1/projects/").status_code == 401


def test_non_bearer_scheme_is_401(client, rw_token):
    assert client.get("/api/v1/projects/", HTTP_AUTHORIZATION=f"Token {rw_token}").status_code == 401


def test_session_auth_allowed(auth_client):
    assert auth_client.get("/api/v1/projects/").status_code == 200


def test_session_write_needs_csrf(user):
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(user)
    response = csrf_client.post("/api/v1/projects/", {"name": "CSRF"}, content_type="application/json")
    assert response.status_code == 403


def test_session_write_allowed(auth_client):
    response = auth_client.post("/api/v1/projects/", {"name": "Via session"}, content_type="application/json")
    assert response.status_code == 201


# -- scopes ---------------------------------------------------------------------------


def test_read_only_token_cannot_write(make_token, homelab, demo_app):
    _token, raw = make_token("ro", can_write=False)
    api = BearerClient(raw)
    assert api.get("/api/v1/changes/").status_code == 200
    assert api.post("/api/v1/changes/", {"project": "homelab", "title": "x"}).status_code == 403
    assert api.patch("/api/v1/projects/homelab/", {"color": "#000000"}).status_code == 403
    assert api.delete("/api/v1/projects/demo-app/").status_code == 403
    assert not ChangeEntry.objects.exists()


def test_write_only_token_cannot_read(make_token, homelab):
    _token, raw = make_token("wo", can_read=False)
    api = BearerClient(raw)
    assert api.get("/api/v1/changes/").status_code == 403
    assert api.post("/api/v1/changes/", {"project": "homelab", "title": "Blind write"}).status_code == 201


def test_mcp_only_flag_does_not_block_rest(make_token):
    _token, raw = make_token("no-mcp", allow_mcp=False)
    assert BearerClient(raw).get("/api/v1/projects/").status_code == 200


# -- projects -------------------------------------------------------------------------


def test_projects_crud(api):
    listing = api.get("/api/v1/projects/").json()
    assert listing["count"] == 1
    assert [p["slug"] for p in listing["results"]][0] == "homelab"

    created = api.post("/api/v1/projects/", {"name": "Garden Lab", "color": "#22c55e"})
    assert created.status_code == 201 and created.json()["slug"] == "garden-lab"

    assert api.get("/api/v1/projects/garden-lab/").json()["name"] == "Garden Lab"
    patched = api.patch("/api/v1/projects/garden-lab/", {"is_archived": True, "description": "later"})
    assert patched.json()["is_archived"] is True

    assert api.delete("/api/v1/projects/garden-lab/").status_code == 204
    assert api.get("/api/v1/projects/garden-lab/").status_code == 404


def test_project_validation(api):
    assert api.post("/api/v1/projects/", {"name": "Homelab"}).status_code == 400
    assert api.post("/api/v1/projects/", {"name": "Bad colour", "color": "red"}).status_code == 400


def test_project_delete_protected_is_409(api, change):
    assert api.delete("/api/v1/projects/homelab/").status_code == 409


# -- categories -----------------------------------------------------------------------


def test_categories_crud_and_filter(api, homelab, demo_app):
    all_count = api.get("/api/v1/categories/").json()["count"]
    homelab_only = api.get("/api/v1/categories/", {"project": "homelab"}).json()
    assert homelab_only["count"] == all_count == 7
    assert api.get("/api/v1/categories/", {"project": "demo-app"}).json()["count"] == 0

    created = api.post("/api/v1/categories/", {"project": "demo-app", "name": "Releases"})
    assert created.status_code == 201
    body = created.json()
    assert body["project"] == "demo-app" and body["slug"] == "releases"

    path = f"/api/v1/categories/{body['id']}/"
    assert api.patch(path, {"color": "#ff0000"}).json()["color"] == "#ff0000"
    assert api.delete(path).status_code == 204
    assert not Category.objects.filter(pk=body["id"]).exists()


def test_category_duplicate_name_in_project_is_400(api, demo_app):
    assert api.post("/api/v1/categories/", {"project": "homelab", "name": "Networking"}).status_code == 400
    assert api.post("/api/v1/categories/", {"project": "demo-app", "name": "Networking"}).status_code == 201


def test_category_by_project_id_and_name(api, demo_app):
    assert api.post("/api/v1/categories/", {"project": demo_app.pk, "name": "A"}).status_code == 201
    assert api.post("/api/v1/categories/", {"project": "Demo App", "name": "B"}).status_code == 201
    assert api.post("/api/v1/categories/", {"project": "nope", "name": "C"}).status_code == 400


# -- changes --------------------------------------------------------------------------


def test_changes_crud_with_slug_and_name_refs(api, homelab, networking):
    created = api.post(
        "/api/v1/changes/",
        {"project": "homelab", "category": "Networking", "title": "New DNS", "description": "**AdGuard**", "host": "pve2", "entry_date": "2026-10-01"},
    )
    assert created.status_code == 201, created.content
    body = created.json()
    assert body["project"] == "homelab" and body["category"] == "networking" and body["entry_date"] == "2026-10-01"

    by_id = api.post("/api/v1/changes/", {"project": homelab.pk, "category": networking.pk, "title": "By id"})
    assert by_id.status_code == 201

    path = f"/api/v1/changes/{body['id']}/"
    assert api.get(path).json()["title"] == "New DNS"
    assert api.patch(path, {"title": "New DNS (AdGuard)", "category": "security"}).json()["category"] == "security"
    assert api.patch(path, {"category": None}).json()["category"] is None
    assert api.delete(path).status_code == 204
    assert ChangeEntry.objects.count() == 1


def test_change_category_must_match_project(api, demo_app):
    response = api.post("/api/v1/changes/", {"project": "demo-app", "category": "networking", "title": "x"})
    assert response.status_code == 400
    assert "category" in response.json()


def test_change_project_change_drops_foreign_category(api, change, demo_app):
    response = api.patch(f"/api/v1/changes/{change.pk}/", {"project": "demo-app"})
    assert response.status_code == 200
    assert response.json()["category"] is None


def test_change_links_brief_by_slug(api, brief):
    response = api.post("/api/v1/changes/", {"project": "homelab", "title": "Linked", "brief": brief.slug})
    assert response.status_code == 201
    assert ChangeEntry.objects.get(title="Linked").brief == brief


def test_change_filters(api, homelab, demo_app, networking):
    ChangeEntry.objects.create(project=homelab, category=networking, title="Router swap", host="gw1", guest="", service="opnsense", source="operator", entry_date="2026-01-10")
    ChangeEntry.objects.create(project=homelab, title="Backup job", host="nas", guest="lxc-110", service="restic", source="ops-bot", entry_date="2026-02-10")
    ChangeEntry.objects.create(project=demo_app, title="Site deploy", host="web1", service="nginx", source="ci-bot", entry_date="2026-03-10")

    def titles(**params):
        return {c["title"] for c in api.get("/api/v1/changes/", params).json()["results"]}

    assert titles(project="homelab") == {"Router swap", "Backup job"}
    assert titles(project=str(demo_app.pk)) == {"Site deploy"}
    assert titles(project="Demo App") == {"Site deploy"}
    assert titles(category="networking") == {"Router swap"}
    assert titles(host="nas") == {"Backup job"}
    assert titles(guest="lxc-110") == {"Backup job"}
    assert titles(service="nginx") == {"Site deploy"}
    assert titles(source="ops-bot") == {"Backup job"}
    assert titles(q="router") == {"Router swap"}
    assert titles(date_from="2026-02-01") == {"Backup job", "Site deploy"}
    assert titles(date_to="2026-02-28") == {"Router swap", "Backup job"}
    assert titles(date_from="2026-02-01", date_to="2026-02-28") == {"Backup job"}


# -- briefs ---------------------------------------------------------------------------


def test_briefs_crud_by_id_and_slug(api, demo_app):
    created = api.post("/api/v1/briefs/", {"project": "demo-app", "title": "Grafana dashboards", "description": "Why: visibility", "priority": "high", "source": "ops-bot"})
    assert created.status_code == 201
    body = created.json()
    assert body["slug"] == "grafana-dashboards" and body["status"] == "idea"

    by_slug = api.get("/api/v1/briefs/grafana-dashboards/").json()
    by_id = api.get(f"/api/v1/briefs/{body['id']}/").json()
    assert by_slug["id"] == by_id["id"] == body["id"]
    assert by_slug["notes"] == [] and by_slug["changes"] == []

    patched = api.patch("/api/v1/briefs/grafana-dashboards/", {"status": "queued"})
    assert patched.json()["status"] == "queued"
    assert api.patch(f"/api/v1/briefs/{body['id']}/", {"status": "rejected"}).status_code == 400
    assert api.patch(f"/api/v1/briefs/{body['id']}/", {"status": "rejected", "rejection_reason": "Too heavy"}).status_code == 200

    assert api.delete("/api/v1/briefs/grafana-dashboards/").status_code == 204
    assert api.get("/api/v1/briefs/grafana-dashboards/").status_code == 404


def test_brief_rationale_read_write(api, brief):
    created = api.post("/api/v1/briefs/", {"project": "homelab", "title": "UPS alerts", "rationale": "Power cuts killed the NAS"})
    assert created.status_code == 201 and created.json()["rationale"] == "Power cuts killed the NAS"
    assert api.get("/api/v1/briefs/ups-alerts/").json()["rationale"] == "Power cuts killed the NAS"
    assert api.get("/api/v1/briefs/", {"q": "power cuts"}).json()["count"] == 1
    patched = api.patch(f"/api/v1/briefs/{brief.slug}/", {"rationale": "Pi-hole shares a host with Plex"})
    assert patched.json()["rationale"] == "Pi-hole shares a host with Plex"
    assert api.get("/api/v1/briefs/").json()["results"][0]["rationale"] is not None


def test_brief_filters(api, homelab, demo_app):
    Brief.objects.create(project=homelab, title="Upgrade Proxmox", status="queued", priority="high", host="pve1")
    Brief.objects.create(project=homelab, title="Try Talos", status="idea", priority="low", guest="vm-200")
    Brief.objects.create(project=demo_app, title="SEO pass", status="in_progress", priority="medium", service="nginx", description="meta tags")

    def titles(**params):
        return {b["title"] for b in api.get("/api/v1/briefs/", params).json()["results"]}

    assert titles(project="homelab") == {"Upgrade Proxmox", "Try Talos"}
    assert titles(status="queued") == {"Upgrade Proxmox"}
    assert titles(priority="low") == {"Try Talos"}
    assert titles(host="pve1") == {"Upgrade Proxmox"}
    assert titles(guest="vm-200") == {"Try Talos"}
    assert titles(service="nginx") == {"SEO pass"}
    assert titles(q="meta") == {"SEO pass"}


def test_brief_notes_endpoint(api, brief):
    response = api.post(f"/api/v1/briefs/{brief.slug}/notes/", {"body": "Kicked off", "author": "ops-bot", "status": "in_progress"})
    assert response.status_code == 201
    body = response.json()
    assert body["note"]["status_change"] == "idea → in_progress" and body["note"]["author"] == "ops-bot"
    assert body["brief"]["status"] == "in_progress"

    plain = api.post(f"/api/v1/briefs/{brief.pk}/notes/", {"body": "Still going"})
    assert plain.status_code == 201 and plain.json()["note"]["status_change"] == ""

    detail = api.get(f"/api/v1/briefs/{brief.slug}/").json()
    assert [n["body"] for n in detail["notes"]] == ["Kicked off", "Still going"]
    assert detail["notes"][0]["created_at"]


def test_brief_notes_validation(api, brief):
    assert api.post(f"/api/v1/briefs/{brief.slug}/notes/", {}).status_code == 400
    assert api.post(f"/api/v1/briefs/{brief.slug}/notes/", {"status": "rejected"}).status_code == 400
    ok = api.post(f"/api/v1/briefs/{brief.slug}/notes/", {"status": "rejected", "rejection_reason": "Superseded"})
    assert ok.status_code == 201
    brief.refresh_from_db()
    assert brief.status == "rejected" and brief.rejection_reason == "Superseded"
    assert api.post("/api/v1/briefs/does-not-exist/notes/", {"body": "x"}).status_code == 404


def test_brief_complete_endpoint(api, brief):
    response = api.post(
        f"/api/v1/briefs/{brief.slug}/complete/",
        {"note": "Migrated to LXC 105", "category": "apps-docker", "rollback_path": "pct restore 105", "author": "ops-bot"},
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["brief"]["status"] == "done" and body["brief"]["completed_at"]
    assert body["note"]["status_change"] == "idea → done"
    assert body["change"]["category"] == "apps-docker" and body["change"]["brief"] == brief.slug
    assert body["change"]["host"] == "pve1" and body["change"]["rollback_path"] == "pct restore 105"
    assert body["brief"]["changes"][0]["id"] == body["change"]["id"]


def test_brief_complete_without_change(api, brief):
    response = api.post(f"/api/v1/briefs/{brief.pk}/complete/", {"log_change": False})
    assert response.status_code == 200 and response.json()["change"] is None
    assert not ChangeEntry.objects.exists()


def test_brief_complete_is_atomic(api, brief):
    response = api.post(f"/api/v1/briefs/{brief.slug}/complete/", {"note": "x", "category": "not-a-category"})
    assert response.status_code == 400
    brief.refresh_from_db()
    assert brief.status == "idea"
    assert not BriefNote.objects.exists() and not ChangeEntry.objects.exists()


def test_brief_actions_need_write_scope(make_token, brief):
    _token, raw = make_token("ro", can_write=False)
    api = BearerClient(raw)
    assert api.post(f"/api/v1/briefs/{brief.slug}/notes/", {"body": "x"}).status_code == 403
    assert api.post(f"/api/v1/briefs/{brief.slug}/complete/", {}).status_code == 403


# -- system ---------------------------------------------------------------------------


def test_system_status_json(api, change):
    body = api.get("/api/v1/system/status/").json()
    assert set(body) == {"platform", "host", "database"}
    assert body["platform"]["django"].startswith("5.2")
    assert body["database"]["engine"] == "SQLite" and body["database"]["ok"] is True
    assert body["database"]["counts"]["changes"] == 1 and body["database"]["counts"]["projects"] == 1
