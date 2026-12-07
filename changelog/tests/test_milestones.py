import re
from datetime import date

import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from django.utils import timezone

from changelog.models import Milestone, Project
from changelog.services.live import live_stamp
from changelog.tests.conftest import BearerClient
from changelog.tests.test_mcp import tool_data, tool_error_text


@pytest.fixture
def milestone(homelab):
    return Milestone.objects.create(
        project=homelab, milestone_date=date(2026, 11, 20), title="MariaDB replica with automated backup to PBS",
        notes="Primary on **ubuntu24-db**, replica on pve2.", source="DocBot",
    )


@pytest.fixture
def shakedown_milestone(shakedown):
    return Milestone.objects.create(project=shakedown, milestone_date=date(2026, 10, 1), title="Shakedown went live")


# -- model ----------------------------------------------------------------------------


def test_ref_str_and_url(milestone):
    assert milestone.ref == f"M-{milestone.pk}"
    assert Milestone(title="unsaved").ref == ""
    assert str(milestone) == "2026-11-20 MariaDB replica with automated backup to PBS"
    assert milestone.get_absolute_url() == f"/milestones/{milestone.pk}/"


def test_defaults(homelab):
    m = Milestone.objects.create(project=homelab, title="Defaults")
    assert m.milestone_date == timezone.localdate()
    assert m.notes == "" and m.source == ""


def test_ordering_newest_date_then_id(homelab):
    older = Milestone.objects.create(project=homelab, milestone_date=date(2026, 1, 1), title="older")
    first = Milestone.objects.create(project=homelab, milestone_date=date(2026, 6, 1), title="first same day")
    second = Milestone.objects.create(project=homelab, milestone_date=date(2026, 6, 1), title="second same day")
    assert list(Milestone.objects.all()) == [second, first, older]


def test_project_with_milestones_is_protected(milestone, homelab):
    """Like briefs and changes: a project can't be deleted out from under its milestones."""
    with pytest.raises(ProtectedError):
        Project.objects.filter(pk=homelab.pk).delete()
    assert Milestone.objects.filter(pk=milestone.pk).exists()


def test_live_stamp_moves_on_milestone_changes(homelab):
    before = live_stamp(["milestones"])
    m = Milestone.objects.create(project=homelab, title="x")
    after_create = live_stamp(["milestones"])
    assert after_create != before
    m.delete()
    assert live_stamp(["milestones"]) != after_create


# -- web: navigation ------------------------------------------------------------------


def test_navbar_lists_prompts_then_milestones_after_briefs(client, db):
    html = client.get(reverse("changelog")).content.decode()
    nav = html[html.index('id="navbarMain"'):]
    labels = re.findall(r'class="nav-link[^"]*"[^>]*>\s*<i[^>]*></i>\s*([A-Za-z]+)', nav)
    assert labels[:4] == ["Changelog", "Briefs", "Prompts", "Milestones"]


def test_footer_links_milestones(client, db):
    html = client.get(reverse("changelog")).content.decode()
    footer = html[html.index("<footer"):]
    assert footer.index(">Briefs<") < footer.index(">Milestones<")


def test_milestones_nav_is_active_on_milestone_pages(client, milestone):
    for url in (reverse("milestone_list"), reverse("milestone_detail", args=[milestone.pk])):
        html = client.get(url).content.decode()
        assert re.search(r'class="nav-link active" href="/milestones/"', html), url


# -- web: list & focus ----------------------------------------------------------------


def test_list_is_open_and_shows_all_projects_with_badges(client, milestone, shakedown_milestone):
    response = client.get(reverse("milestone_list"))
    assert response.status_code == 200
    html = response.content.decode()
    assert milestone.title in html and shakedown_milestone.title in html
    assert milestone.ref in html and "Milestones (All)" in html
    assert ">Project</th>" in html
    assert "Homelab" in html and "Shakedown" in html
    assert 'data-keys="milestones"' in html
    assert list(response.context["page"]) == [milestone, shakedown_milestone]


def test_list_scoped_to_focused_project(client, milestone, shakedown_milestone):
    client.post("/focus/homelab/")
    response = client.get(reverse("milestone_list"))
    html = response.content.decode()
    assert list(response.context["page"]) == [milestone]
    assert shakedown_milestone.title not in html
    assert "Milestones (Homelab)" in html
    assert ">Project</th>" not in html


def test_list_search_and_date_filters(client, milestone, shakedown_milestone):
    page = lambda **params: list(client.get(reverse("milestone_list"), params).context["page"])  # noqa: E731
    assert page(q="pbs") == [milestone]
    assert page(q=milestone.ref) == [milestone]
    assert page(q="replica on pve2") == [milestone]
    assert page(date_from="2026-11-01") == [milestone]
    assert page(date_to="2026-10-31") == [shakedown_milestone]
    assert page(date_from="2026-10-01", date_to="2026-11-30") == [milestone, shakedown_milestone]
    assert page(q="nothing like this") == []


def test_list_filters_are_remembered_and_reset(client, milestone, shakedown_milestone):
    client.get(reverse("milestone_list"), {"q": "pbs"})
    restored = client.get(reverse("milestone_list"))
    assert restored.status_code == 302 and "q=pbs" in restored.url
    client.get(reverse("milestone_list"), {"reset": "1"})
    assert client.get(reverse("milestone_list")).status_code == 200


def test_quick_add_only_for_signed_in_users(client, auth_client, db):
    assert "milestone-quick-add" not in client.get(reverse("milestone_list")).content.decode()
    assert "New Milestone" not in client.get(reverse("milestone_list")).content.decode()
    html = auth_client.get(reverse("milestone_list")).content.decode()
    assert "milestone-quick-add" in html and "New Milestone" in html


def test_quick_add_uses_focused_project(auth_client, homelab):
    auth_client.post("/focus/homelab/")
    html = auth_client.get(reverse("milestone_list")).content.decode()
    assert f'<input type="hidden" name="project" value="{homelab.pk}">' in html


# -- web: detail, create, edit, delete ------------------------------------------------


def test_detail_is_open_and_read_only_when_signed_out(client, milestone):
    response = client.get(reverse("milestone_detail", args=[milestone.pk]))
    assert response.status_code == 200 and response.context["form"] is None
    html = response.content.decode()
    assert "<strong>ubuntu24-db</strong>" in html and "Source: DocBot" in html


def test_ref_url_redirects(client, milestone):
    response = client.get(f"/milestones/{milestone.ref}/")
    assert response.status_code == 302 and response.url == milestone.get_absolute_url()
    assert client.get("/milestones/M-99999/").status_code == 404
    assert client.get("/milestones/nonsense/").status_code == 404


def test_create_needs_login(client, homelab):
    response = client.get(reverse("milestone_create"))
    assert response.status_code == 302 and response.url.startswith(reverse("login"))
    response = client.post(reverse("milestone_create"), {"project": homelab.pk, "title": "x", "milestone_date": "2026-12-01"})
    assert response.status_code == 302 and response.url.startswith(reverse("login"))
    assert not Milestone.objects.exists()


def test_create_defaults_to_focused_project(auth_client, shakedown):
    auth_client.post(f"/focus/{shakedown.slug}/")
    form = auth_client.get(reverse("milestone_create")).context["form"]
    assert form.initial["project"] == shakedown


def test_create(auth_client, homelab):
    response = auth_client.post(
        reverse("milestone_create"),
        {"project": homelab.pk, "milestone_date": "2026-12-01", "title": "  Ceph cluster healthy  ", "notes": "", "source": "Mark"},
    )
    m = Milestone.objects.get()
    assert response.status_code == 302 and response.url == m.get_absolute_url()
    assert (m.project, m.milestone_date, m.title, m.source) == (homelab, date(2026, 12, 1), "Ceph cluster healthy", "Mark")


def test_create_rejects_missing_title(auth_client, homelab):
    response = auth_client.post(reverse("milestone_create"), {"project": homelab.pk, "milestone_date": "2026-12-01"})
    assert response.status_code == 200 and response.context["form"].errors["title"]
    assert not Milestone.objects.exists()


def test_signed_out_post_to_detail_redirects_to_login(client, milestone):
    response = client.post(reverse("milestone_detail", args=[milestone.pk]), {"title": "hacked"})
    assert response.status_code == 302 and response.url.startswith(reverse("login"))
    milestone.refresh_from_db()
    assert milestone.title != "hacked"


def test_edit_on_detail_page(auth_client, milestone, shakedown):
    url = reverse("milestone_detail", args=[milestone.pk])
    assert auth_client.get(url).context["form"] is not None
    response = auth_client.post(
        url, {"project": shakedown.pk, "milestone_date": "2026-11-21", "title": "Renamed", "notes": "n", "source": "DocBot"}
    )
    assert response.status_code == 302
    milestone.refresh_from_db()
    assert (milestone.project, milestone.milestone_date, milestone.title) == (shakedown, date(2026, 11, 21), "Renamed")


def test_edit_url_redirects_and_accepts_posts(auth_client, milestone, homelab):
    edit = reverse("milestone_edit", args=[milestone.pk])
    assert auth_client.get(edit).url == milestone.get_absolute_url()
    auth_client.post(edit, {"project": homelab.pk, "milestone_date": "2026-11-20", "title": "Via edit"})
    milestone.refresh_from_db()
    assert milestone.title == "Via edit"


def test_delete_needs_login_and_post(client, auth_client, milestone):
    url = reverse("milestone_delete", args=[milestone.pk])
    response = client.post(url)
    assert response.status_code == 302 and response.url.startswith(reverse("login"))
    assert auth_client.get(url).status_code == 405
    assert Milestone.objects.filter(pk=milestone.pk).exists()
    response = auth_client.post(url)
    assert response.status_code == 302 and response.url == reverse("milestone_list")
    assert not Milestone.objects.filter(pk=milestone.pk).exists()


def test_switching_focus_away_from_a_milestone_lands_on_the_list(client, milestone, shakedown):
    response = client.post(f"/focus/{shakedown.slug}/", {"next": milestone.get_absolute_url()})
    assert response["Location"] == "/milestones/"
    response = client.post("/focus/homelab/", {"next": milestone.get_absolute_url()})
    assert response["Location"] == milestone.get_absolute_url()


def test_project_delete_page_reports_milestones(auth_client, milestone, homelab):
    homelab.changes.all().delete()
    homelab.briefs.all().delete()
    response = auth_client.post(reverse("project_delete", args=[homelab.slug]), follow=True)
    assert "milestones" in response.content.decode()
    assert Project.objects.filter(pk=homelab.pk).exists()


# -- REST API -------------------------------------------------------------------------


def test_api_requires_auth(client, milestone):
    assert client.get("/api/v1/milestones/").status_code == 401
    assert client.get(f"/api/v1/milestones/{milestone.ref}/").status_code == 401
    assert client.post("/api/v1/milestones/", {"project": "homelab", "title": "x"}, content_type="application/json").status_code == 401
    assert client.delete(f"/api/v1/milestones/{milestone.pk}/").status_code == 401
    assert Milestone.objects.filter(pk=milestone.pk).exists()


def test_api_list_is_paginated_and_serialized(api, milestone, shakedown_milestone):
    body = api.get("/api/v1/milestones/").json()
    assert body["count"] == 2
    first = body["results"][0]
    assert first["ref"] == milestone.ref and first["project"] == "homelab" and first["project_name"] == "Homelab"
    assert first["milestone_date"] == "2026-11-20" and first["url"] == milestone.get_absolute_url()
    assert set(first) == {
        "id", "ref", "project", "project_name", "milestone_date", "title", "notes", "source", "created_at", "updated_at", "url",
    }


def test_api_list_filters(api, milestone, shakedown_milestone, shakedown):
    refs = lambda **params: [m["ref"] for m in api.get("/api/v1/milestones/", params).json()["results"]]  # noqa: E731
    assert refs(project="homelab") == [milestone.ref]
    assert refs(project=shakedown.ref) == [shakedown_milestone.ref]
    assert refs(project=str(shakedown.pk)) == [shakedown_milestone.ref]
    assert refs(q="pbs") == [milestone.ref]
    assert refs(q=milestone.ref) == [milestone.ref]
    assert refs(**{"from": "2026-11-01"}) == [milestone.ref]
    assert refs(to="2026-10-31") == [shakedown_milestone.ref]
    assert refs(limit=1) == [milestone.ref]
    assert api.get("/api/v1/milestones/", {"limit": 1}).json()["next"]


def test_api_create_resolves_project_and_defaults(api, homelab):
    for project in ("homelab", "Homelab", homelab.ref, homelab.pk):
        response = api.post("/api/v1/milestones/", {"project": project, "title": f"via {project}"})
        assert response.status_code == 201, response.content
        assert response.json()["project"] == "homelab"
    body = response.json()
    assert body["milestone_date"] == timezone.localdate().isoformat()
    assert body["ref"] == f"M-{body['id']}" and body["notes"] == "" and body["source"] == ""


def test_api_create_with_all_fields(api, shakedown):
    body = api.post(
        "/api/v1/milestones/",
        {"project": "P-%d" % shakedown.pk, "title": "Launch", "milestone_date": "2026-09-09", "notes": "*yay*", "source": "DocBot"},
    ).json()
    m = Milestone.objects.get(pk=body["id"])
    assert (m.project, m.milestone_date, m.notes, m.source) == (shakedown, date(2026, 9, 9), "*yay*", "DocBot")


def test_api_create_validation(api, db):
    assert api.post("/api/v1/milestones/", {"project": "homelab"}).status_code == 400
    assert api.post("/api/v1/milestones/", {"project": "homelab", "title": "   "}).status_code == 400
    assert "project" in api.post("/api/v1/milestones/", {"project": "nope", "title": "x"}).json()
    assert api.post("/api/v1/milestones/", {"project": "homelab", "title": "x" * 241}).status_code == 400
    assert api.post("/api/v1/milestones/", {"project": "homelab", "title": "x", "milestone_date": "soon"}).status_code == 400
    assert not Milestone.objects.exists()


def test_api_get_by_ref_or_id(api, milestone):
    for key in (milestone.ref, milestone.ref.lower(), str(milestone.pk)):
        assert api.get(f"/api/v1/milestones/{key}/").json()["id"] == milestone.pk
    assert api.get("/api/v1/milestones/M-99999/").status_code == 404


def test_api_patch(api, milestone, shakedown):
    response = api.patch(f"/api/v1/milestones/{milestone.ref}/", {"title": "Renamed", "project": shakedown.slug})
    assert response.status_code == 200
    milestone.refresh_from_db()
    assert milestone.title == "Renamed" and milestone.project == shakedown
    assert milestone.notes.startswith("Primary on")


def test_api_put_not_allowed(api, milestone):
    assert api.put(f"/api/v1/milestones/{milestone.pk}/", {"project": "homelab", "title": "x"}).status_code == 405


def test_api_delete(api, milestone):
    assert api.delete(f"/api/v1/milestones/{milestone.ref}/").status_code == 204
    assert not Milestone.objects.exists()


def test_api_read_only_token_cannot_write(make_token, milestone):
    _token, raw = make_token("ro", can_write=False)
    ro = BearerClient(raw)
    assert ro.get("/api/v1/milestones/").status_code == 200
    assert ro.get(f"/api/v1/milestones/{milestone.ref}/").status_code == 200
    assert ro.post("/api/v1/milestones/", {"project": "homelab", "title": "x"}).status_code == 403
    assert ro.patch(f"/api/v1/milestones/{milestone.ref}/", {"title": "x"}).status_code == 403
    assert ro.delete(f"/api/v1/milestones/{milestone.ref}/").status_code == 403
    milestone.refresh_from_db()
    assert milestone.title != "x" and Milestone.objects.count() == 1


def test_api_write_only_token_cannot_read(make_token, milestone):
    _token, raw = make_token("wo", can_read=False)
    wo = BearerClient(raw)
    assert wo.get("/api/v1/milestones/").status_code == 403
    assert wo.get(f"/api/v1/milestones/{milestone.ref}/").status_code == 403
    assert wo.post("/api/v1/milestones/", {"project": "homelab", "title": "x"}).status_code == 201


def test_api_project_delete_is_409_with_milestones(api, milestone, homelab):
    homelab.changes.all().delete()
    homelab.briefs.all().delete()
    response = api.delete(f"/api/v1/projects/{homelab.slug}/")
    assert response.status_code == 409 and "milestones" in response.json()["detail"]


# -- MCP ------------------------------------------------------------------------------


def test_mcp_tools_listed_with_schemas(mcp):
    tools = {t["name"]: t for t in mcp.rpc("tools/list").json()["result"]["tools"]}
    assert tools["create_milestone"]["inputSchema"]["required"] == ["project", "title"]
    assert set(tools["update_milestone"]["inputSchema"]["properties"]) == {"ref", "id", "project", "title", "milestone_date", "notes"}
    assert "M-12" in tools["get_milestone"]["inputSchema"]["properties"]["ref"]["description"]
    instructions = mcp.rpc("initialize", {"protocolVersion": "2025-06-18"}).json()["result"]["instructions"]
    assert "M-12" in instructions and "create_milestone" in instructions


def test_mcp_list_milestones(mcp, milestone, shakedown_milestone, shakedown):
    data = tool_data(mcp.call("list_milestones"))
    assert data["count"] == 2 and [m["ref"] for m in data["milestones"]] == [milestone.ref, shakedown_milestone.ref]
    assert [m["ref"] for m in tool_data(mcp.call("list_milestones", project=shakedown.ref))["milestones"]] == [shakedown_milestone.ref]
    assert [m["ref"] for m in tool_data(mcp.call("list_milestones", project="Homelab"))["milestones"]] == [milestone.ref]
    assert [m["ref"] for m in tool_data(mcp.call("list_milestones", q="PBS"))["milestones"]] == [milestone.ref]
    assert len(tool_data(mcp.call("list_milestones", limit=1))["milestones"]) == 1
    assert "Unknown project" in tool_error_text(mcp.call("list_milestones", project="nope"))


def test_mcp_get_milestone(mcp, milestone):
    for kwargs in ({"ref": milestone.ref}, {"ref": milestone.pk}, {"id": milestone.pk}, {"id": milestone.ref}):
        assert tool_data(mcp.call("get_milestone", **kwargs))["milestone"]["title"] == milestone.title
    assert "Unknown milestone" in tool_error_text(mcp.call("get_milestone", ref="M-99999"))
    assert "required" in tool_error_text(mcp.call("get_milestone"))


def test_mcp_create_milestone(mcp, homelab):
    data = tool_data(mcp.call("create_milestone", project=homelab.ref, title="Ceph healthy"))["milestone"]
    m = Milestone.objects.get(pk=data["id"])
    assert data["ref"] == m.ref and m.project == homelab and m.milestone_date == timezone.localdate()
    data = tool_data(
        mcp.call("create_milestone", project="homelab", title="Dated", milestone_date="2026-03-04", notes="ctx", source="DocBot")
    )["milestone"]
    assert (data["milestone_date"], data["notes"], data["source"]) == ("2026-03-04", "ctx", "DocBot")


def test_mcp_create_milestone_errors(mcp, db):
    assert "Unknown project" in tool_error_text(mcp.call("create_milestone", project="nope", title="x"))
    assert "title" in tool_error_text(mcp.call("create_milestone", project="homelab"))
    assert "milestone_date" in tool_error_text(mcp.call("create_milestone", project="homelab", title="x", milestone_date="soon"))
    assert not Milestone.objects.exists()


def test_mcp_update_milestone(mcp, milestone, shakedown):
    data = tool_data(
        mcp.call("update_milestone", ref=milestone.ref, title="Renamed", project=shakedown.ref, milestone_date="2026-11-30")
    )["milestone"]
    assert data["title"] == "Renamed" and data["project"] == shakedown.slug and data["milestone_date"] == "2026-11-30"
    milestone.refresh_from_db()
    assert milestone.notes.startswith("Primary on") and milestone.source == "DocBot"
    tool_data(mcp.call("update_milestone", id=milestone.pk, notes="new notes"))
    milestone.refresh_from_db()
    assert milestone.notes == "new notes" and milestone.title == "Renamed"
    assert "Unknown milestone" in tool_error_text(mcp.call("update_milestone", ref="M-99999", title="x"))


def test_mcp_delete_milestone(mcp, milestone):
    ref = milestone.ref
    assert tool_data(mcp.call("delete_milestone", ref=ref))["deleted"] == ref
    assert not Milestone.objects.exists()
    assert "Unknown milestone" in tool_error_text(mcp.call("delete_milestone", ref=ref))


def test_mcp_milestone_scopes(make_token, mcp_factory, milestone):
    ro = mcp_factory(make_token("ro", can_write=False)[1])
    assert tool_data(ro.call("list_milestones"))["count"] == 1
    for tool, args in (
        ("create_milestone", {"project": "homelab", "title": "x"}),
        ("update_milestone", {"ref": milestone.ref, "title": "x"}),
        ("delete_milestone", {"ref": milestone.ref}),
    ):
        assert ro.call(tool, **args).status_code == 403, tool
    wo = mcp_factory(make_token("wo", can_read=False)[1])
    assert wo.call("list_milestones").status_code == 403
    assert wo.call("get_milestone", ref=milestone.ref).status_code == 403
    milestone.refresh_from_db()
    assert milestone.title != "x"
