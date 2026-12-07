import pytest

from changelog.models import Brief, ChangeEntry
from changelog.services.lookups import LookupFailed, parse_brief_ref, resolve_brief

from .test_mcp import tool_data, tool_error_text


@pytest.fixture
def long_brief(homelab):
    return Brief.objects.create(
        project=homelab, title="Promote ubuntu24-db to primary production DB server and swap hosts", description="x"
    )


def test_ref_comes_from_pk(long_brief):
    assert long_brief.ref == f"B-{long_brief.pk}"
    assert Brief(title="unsaved").ref == ""


def test_ref_survives_title_change(long_brief):
    ref = long_brief.ref
    long_brief.title = "Something else"
    long_brief.save()
    assert long_brief.ref == ref


@pytest.mark.parametrize("text,expected", [("B-12", 12), ("b-12", 12), ("b12", 12), ("#12", 12), (" B-7 ", 7), ("12", None), ("B-", None), ("BB-1", None), ("", None)])
def test_parse_brief_ref(text, expected):
    assert parse_brief_ref(text) == expected


@pytest.mark.parametrize("form", ["ref", "lower", "nodash", "hash", "id", "slug"])
def test_resolve_brief_accepts_every_form(long_brief, form):
    value = {
        "ref": long_brief.ref,
        "lower": long_brief.ref.lower(),
        "nodash": f"B{long_brief.pk}",
        "hash": f"#{long_brief.pk}",
        "id": long_brief.pk,
        "slug": long_brief.slug,
    }[form]
    assert resolve_brief(value) == long_brief


def test_resolve_unknown_ref(db):
    with pytest.raises(LookupFailed, match="Unknown brief 'B-999'"):
        resolve_brief("B-999")


def test_slug_wins_over_ref(homelab):
    clash = Brief.objects.create(project=homelab, title="b 1", slug="b-1")
    assert resolve_brief("b-1") == clash


# -- web ------------------------------------------------------------------------------


def test_list_shows_copyable_ref(client, long_brief):
    body = client.get("/briefs/").content.decode()
    assert f'data-copy-text="{long_brief.ref}"' in body and f">{long_brief.ref}</button>" in body


def test_detail_shows_ref_and_title(client, long_brief):
    body = client.get(long_brief.get_absolute_url()).content.decode()
    assert f'data-copy-text="{long_brief.ref}"' in body
    assert f"<title>{long_brief.ref} " in body


@pytest.mark.parametrize("path", ["B-{pk}", "b-{pk}", "b{pk}"])
def test_ref_url_redirects_to_brief(client, long_brief, path):
    response = client.get(f"/briefs/{path.format(pk=long_brief.pk)}/")
    assert response.status_code == 302 and response["Location"] == long_brief.get_absolute_url()


def test_unknown_ref_url_is_404(client, db):
    assert client.get("/briefs/B-999/").status_code == 404
    assert client.get("/briefs/no-such-brief/").status_code == 404


def test_search_by_ref(client, long_brief, homelab):
    Brief.objects.create(project=homelab, title="Other brief")
    body = client.get("/briefs/", {"q": long_brief.ref}).content.decode()
    assert long_brief.title in body and "Other brief" not in body


def test_change_detail_shows_linked_brief_ref(client, long_brief, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="Promoted", brief=long_brief)
    assert f'data-copy-text="{long_brief.ref}"' in client.get(entry.get_absolute_url()).content.decode()


def test_change_form_brief_options_show_ref(auth_client, long_brief):
    assert f"{long_brief.ref} · {long_brief.title}" in auth_client.get("/changes/new/").content.decode()


# -- API ------------------------------------------------------------------------------


def test_api_brief_payload_has_ref(api, long_brief):
    assert api.get("/api/v1/briefs/").json()["results"][0]["ref"] == long_brief.ref
    assert api.get(f"/api/v1/briefs/{long_brief.ref}/").json()["id"] == long_brief.pk


def test_api_ref_is_read_only(api, long_brief):
    api.patch(f"/api/v1/briefs/{long_brief.ref}/", {"ref": "B-1", "title": "Renamed"})
    long_brief.refresh_from_db()
    assert long_brief.title == "Renamed" and long_brief.ref == f"B-{long_brief.pk}"


def test_api_note_and_complete_by_ref(api, long_brief):
    assert api.post(f"/api/v1/briefs/{long_brief.ref.lower()}/notes/", {"body": "started"}).status_code == 201
    body = api.post(f"/api/v1/briefs/{long_brief.ref}/complete/", {}).json()
    assert body["brief"]["status"] == "done" and body["change"]["brief_ref"] == long_brief.ref


def test_api_change_links_brief_by_ref(api, long_brief):
    response = api.post("/api/v1/changes/", {"project": "homelab", "title": "x", "brief": long_brief.ref})
    assert response.status_code == 201, response.content
    assert response.json()["brief_ref"] == long_brief.ref


def test_api_search_by_ref(api, long_brief, homelab):
    Brief.objects.create(project=homelab, title="Other")
    results = api.get("/api/v1/briefs/", {"q": long_brief.ref}).json()["results"]
    assert [b["ref"] for b in results] == [long_brief.ref]


# -- MCP ------------------------------------------------------------------------------


def test_mcp_tools_take_ref(mcp, long_brief):
    assert tool_data(mcp.call("get_brief", ref=long_brief.ref))["brief"]["id"] == long_brief.pk
    assert tool_data(mcp.call("get_brief", id=long_brief.ref.lower()))["brief"]["ref"] == long_brief.ref
    note = tool_data(mcp.call("add_brief_note", ref=long_brief.ref, body="progress"))
    assert note["brief"]["ref"] == long_brief.ref
    done = tool_data(mcp.call("update_brief_status", ref=long_brief.ref, status="done", log_change=True))
    assert done["brief"]["status"] == "done" and done["change"]["brief_ref"] == long_brief.ref


def test_mcp_log_change_with_brief_ref(mcp, long_brief):
    data = tool_data(mcp.call("log_change", project="homelab", title="x", description="y", brief_id=long_brief.ref))
    assert data["change"]["brief_ref"] == long_brief.ref


def test_mcp_list_and_search_include_ref(mcp, long_brief, homelab):
    Brief.objects.create(project=homelab, title="Other")
    briefs = tool_data(mcp.call("list_briefs", q=long_brief.ref))["briefs"]
    assert [b["ref"] for b in briefs] == [long_brief.ref]


def test_mcp_unknown_ref(mcp, db):
    assert "Unknown brief 'B-999'" in tool_error_text(mcp.call("get_brief", ref="B-999"))


def test_mcp_schema_and_instructions_mention_ref(mcp):
    tools = {t["name"]: t for t in mcp.rpc("tools/list").json()["result"]["tools"]}
    for name in ("get_brief", "update_brief_status", "add_brief_note"):
        assert "ref" in tools[name]["inputSchema"]["properties"]
    instructions = mcp.rpc("initialize", {"protocolVersion": "2025-06-18"}).json()["result"]["instructions"]
    assert "B-12" in instructions
