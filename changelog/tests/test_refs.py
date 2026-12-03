"""Change (`C-145`) and project (`P-1`) refs; brief refs live in test_brief_ref.py."""

import pytest

from changelog.models import ChangeEntry, Project
from changelog.services.lookups import LookupFailed, parse_change_ref, parse_project_ref, resolve_change, resolve_project

from .test_mcp import tool_data, tool_error_text


@pytest.mark.parametrize("text,expected", [("C-145", 145), ("c145", 145), (" c-7 ", 7), ("145", None), ("#3", None), ("B-3", None)])
def test_parse_change_ref(text, expected):
    assert parse_change_ref(text) == expected


@pytest.mark.parametrize("text,expected", [("P-1", 1), ("p1", 1), ("1", None), ("C-1", None)])
def test_parse_project_ref(text, expected):
    assert parse_project_ref(text) == expected


def test_change_ref_and_resolve(change):
    assert change.ref == f"C-{change.pk}" and ChangeEntry(title="x").ref == ""
    for value in (change.ref, change.ref.lower(), change.pk, str(change.pk)):
        assert resolve_change(value) == change
    with pytest.raises(LookupFailed):
        resolve_change("C-99999")


def test_project_ref_and_resolve(homelab):
    assert homelab.ref == f"P-{homelab.pk}"
    assert resolve_project(homelab.ref) == homelab and resolve_project(homelab.ref.lower()) == homelab
    with pytest.raises(LookupFailed):
        resolve_project("P-99999")


def test_change_ref_on_pages_search_and_redirect(client, change, brief):
    change.brief = brief
    change.save()
    body = client.get("/", follow=True).content.decode()
    assert f'data-copy-text="{change.ref}"' in body and f'data-copy-text="{brief.ref}"' in body
    assert f"<title>{change.ref} " in client.get(f"/changes/{change.pk}/").content.decode()
    assert f"{change.ref}</span>" in client.get(f"/briefs/{brief.slug}/").content.decode()
    response = client.get(f"/changes/{change.ref.lower()}/")
    assert response.status_code == 302 and response["Location"] == f"/changes/{change.pk}/"
    assert client.get("/changes/C-99999/").status_code == 404
    assert [c.pk for c in client.get("/", {"q": change.ref}).context["page"]] == [change.pk]


def test_project_ref_in_urls_filters_and_pages(client, auth_client, homelab, change):
    response = client.get(f"/projects/{homelab.ref}/")
    assert response.status_code == 302 and client.session["focused_project"] == "homelab"
    assert f'data-copy-text="{homelab.ref}"' in auth_client.get("/manage/projects/").content.decode()


def test_api_refs(api, change, homelab):
    data = api.get(f"/api/v1/changes/{change.ref}/").json()
    assert data["ref"] == change.ref and data["id"] == change.pk
    assert api.patch(f"/api/v1/changes/{change.ref}/", {"title": "Renamed"}).json()["title"] == "Renamed"
    assert api.get("/api/v1/changes/C-99999/").status_code == 404
    assert api.get(f"/api/v1/projects/{homelab.ref}/").json()["slug"] == "homelab"
    assert api.get("/api/v1/projects/homelab/").json()["ref"] == homelab.ref
    assert {row["title"] for row in api.get("/api/v1/changes/", {"project": homelab.ref}).json()["results"]} == {"Renamed"}
    created = api.post("/api/v1/changes/", {"project": homelab.ref, "title": "Via ref"}).json()
    assert created["project"] == "homelab" and created["ref"] == f"C-{created['id']}"


def test_mcp_refs(mcp, change, homelab):
    assert tool_data(mcp.call("get_change", ref=change.ref))["change"]["title"] == change.title
    assert "Unknown change" in tool_error_text(mcp.call("get_change", ref="C-99999"))
    logged = tool_data(mcp.call("log_change", project=homelab.ref, title="t", description="d"))["change"]
    assert logged["ref"].startswith("C-") and logged["project"] == "homelab"
    projects = tool_data(mcp.call("list_projects"))["projects"]
    assert {p["slug"]: p["ref"] for p in projects}["homelab"] == homelab.ref
    assert tool_data(mcp.call("list_changes", q=change.ref))["count"] == 1
