import pytest
from django.test import Client

from changelog.models import Brief, BriefNote, ChangeEntry
from changelog.mcp import TOOLS

ALL_TOOLS = {
    "list_projects", "list_categories", "list_changes", "get_change", "log_change", "list_briefs",
    "get_brief", "create_brief", "update_brief_status", "add_brief_note",
    "list_hosts", "upsert_host", "delete_host",
    "list_guests", "upsert_guest", "delete_guest",
    "list_services", "upsert_service", "delete_service",
}


def result_of(response):
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["jsonrpc"] == "2.0" and "error" not in body, body
    return body["result"]


def tool_data(response):
    result = result_of(response)
    assert result["isError"] is False, result
    return result["structuredContent"]


def tool_error_text(response):
    result = result_of(response)
    assert result["isError"] is True
    return result["content"][0]["text"]


# -- auth -----------------------------------------------------------------------------


def test_unauthenticated_post_is_401(client, db):
    response = client.post("/mcp", '{"jsonrpc":"2.0","id":1,"method":"tools/list"}', content_type="application/json")
    assert response.status_code == 401
    assert response["WWW-Authenticate"].startswith("Bearer")
    assert response.json()["error"]["code"] == -32001


def test_unauthenticated_get_is_401(client, db):
    assert client.get("/mcp").status_code == 401


def test_authenticated_get_is_405(mcp):
    response = mcp.client.get("/mcp", **mcp.headers)
    assert response.status_code == 405 and response["Allow"] == "POST"


def test_bad_token_is_401(mcp_factory, db):
    assert mcp_factory("llg_wrong").rpc("ping").status_code == 401


def test_revoked_token_is_401(make_token, mcp_factory):
    token, raw = make_token()
    token.is_active = False
    token.save()
    assert mcp_factory(raw).rpc("ping").status_code == 401


def test_token_without_mcp_scope_is_401(make_token, mcp_factory):
    _token, raw = make_token("rest-only", allow_mcp=False)
    assert mcp_factory(raw).rpc("tools/list").status_code == 401


def test_session_login_is_not_enough_for_mcp(auth_client):
    response = auth_client.post("/mcp", '{"jsonrpc":"2.0","id":1,"method":"ping"}', content_type="application/json")
    assert response.status_code == 401


def test_mcp_is_csrf_exempt(rw_token):
    client = Client(enforce_csrf_checks=True)
    response = client.post(
        "/mcp", '{"jsonrpc":"2.0","id":1,"method":"ping"}', content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {rw_token}"
    )
    assert response.status_code == 200


def test_mcp_updates_last_used(make_token, mcp_factory):
    token, raw = make_token()
    mcp_factory(raw).client.post(
        "/mcp", '{"jsonrpc":"2.0","id":1,"method":"ping"}', content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}", REMOTE_ADDR="100.90.0.5",
    )
    token.refresh_from_db()
    assert token.last_used_at and token.last_used_ip == "100.90.0.5"


@pytest.mark.parametrize("tool", sorted(t["name"] for t in TOOLS if t["write"]))
def test_read_only_token_gets_403_on_mutating_tools(make_token, mcp_factory, brief, tool):
    _token, raw = make_token("ro", can_write=False)
    response = mcp_factory(raw).call(tool, project="homelab", title="x", description="x", id=brief.pk, body="x", status="queued")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == -32003
    assert not ChangeEntry.objects.exists() and not BriefNote.objects.exists()
    assert Brief.objects.count() == 1


def test_read_only_token_can_use_read_tools(make_token, mcp_factory, db):
    _token, raw = make_token("ro", can_write=False)
    assert tool_data(mcp_factory(raw).call("list_projects"))["projects"]


def test_write_only_token_gets_403_on_read_tools(make_token, mcp_factory, db):
    _token, raw = make_token("wo", can_read=False)
    assert mcp_factory(raw).call("list_projects").status_code == 403


# -- protocol -------------------------------------------------------------------------


def test_initialize(mcp):
    result = result_of(mcp.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}))
    assert result["protocolVersion"] == "2025-03-26"
    assert result["serverInfo"]["name"] == "lablog"
    assert "tools" in result["capabilities"]


def test_initialize_unknown_version_falls_back(mcp):
    assert result_of(mcp.rpc("initialize", {"protocolVersion": "1999-01-01"}))["protocolVersion"] == "2025-06-18"


def test_ping(mcp):
    assert result_of(mcp.rpc("ping")) == {}


def test_initialized_notification_is_202(mcp):
    response = mcp.raw({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert response.status_code == 202 and response.content == b""


def test_tools_list(mcp):
    tools = result_of(mcp.rpc("tools/list"))["tools"]
    assert {t["name"] for t in tools} == ALL_TOOLS
    for tool in tools:
        assert tool["description"] and tool["inputSchema"]["type"] == "object"
        assert "write" not in tool


def test_unknown_method(mcp):
    assert mcp.rpc("resources/list").json()["error"]["code"] == -32601


def test_unknown_tool(mcp):
    assert mcp.call("drop_tables").json()["error"]["code"] == -32602


def test_parse_error(mcp):
    response = mcp.client.post("/mcp", "{not json", content_type="application/json", **mcp.headers)
    assert response.status_code == 400 and response.json()["error"]["code"] == -32700


def test_invalid_request(mcp):
    assert mcp.raw({"id": 1, "method": "ping"}).json()["error"]["code"] == -32600


def test_batch(mcp):
    response = mcp.raw([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ])
    body = response.json()
    assert [item["id"] for item in body] == [1, 2]


# -- tools ----------------------------------------------------------------------------


def test_list_projects(mcp, db):
    projects = tool_data(mcp.call("list_projects"))["projects"]
    assert [p["slug"] for p in projects] == ["homelab"]


def test_list_projects_hides_archived_by_default(mcp, demo_app):
    demo_app.is_archived = True
    demo_app.save()
    assert "demo-app" not in {p["slug"] for p in tool_data(mcp.call("list_projects"))["projects"]}
    assert "demo-app" in {p["slug"] for p in tool_data(mcp.call("list_projects", include_archived=True))["projects"]}


def test_list_categories(mcp, db, demo_app):
    assert len(tool_data(mcp.call("list_categories"))["categories"]) == 7
    assert len(tool_data(mcp.call("list_categories", project="homelab"))["categories"]) == 7
    assert tool_data(mcp.call("list_categories", project="demo-app"))["categories"] == []
    assert "Unknown project" in tool_error_text(mcp.call("list_categories", project="nope"))


def test_log_change(mcp, brief):
    data = tool_data(mcp.call(
        "log_change", project="Homelab", title="Upgraded PVE to 9.1", description="Ran apt full-upgrade",
        entry_date="2026-11-30", category="Infrastructure", host="pve1", guest="", service="proxmox",
        source="ops-bot", rollback_path="boot previous kernel", brief_id=brief.slug,
    ))
    change = data["change"]
    assert change["project"] == "homelab" and change["category"] == "infrastructure"
    assert change["entry_date"] == "2026-11-30" and change["brief"] == brief.slug and change["source"] == "ops-bot"
    assert ChangeEntry.objects.get(pk=change["id"]).rollback_path == "boot previous kernel"


def test_log_change_errors(mcp, db, demo_app):
    assert "Unknown project" in tool_error_text(mcp.call("log_change", project="nope", title="x", description="x"))
    assert "Unknown category" in tool_error_text(mcp.call("log_change", project="demo-app", title="x", description="x", category="networking"))
    text = tool_error_text(mcp.call("log_change", project="homelab", title="x", description="x", entry_date="30/11/2026"))
    assert "YYYY-MM-DD" in text
    assert not ChangeEntry.objects.exists()


def test_list_changes(mcp, homelab, demo_app, networking):
    for i in range(3):
        ChangeEntry.objects.create(project=homelab, category=networking, title=f"Net {i}", host="sw1", service="unifi")
    ChangeEntry.objects.create(project=demo_app, title="Deploy", guest="ct-101", service="nginx")
    assert tool_data(mcp.call("list_changes"))["count"] == 4
    assert tool_data(mcp.call("list_changes", project="demo-app"))["changes"][0]["title"] == "Deploy"
    assert tool_data(mcp.call("list_changes", category="networking"))["count"] == 3
    assert tool_data(mcp.call("list_changes", host="sw1"))["count"] == 3
    assert tool_data(mcp.call("list_changes", guest="ct-101"))["count"] == 1
    assert tool_data(mcp.call("list_changes", service="nginx"))["count"] == 1
    assert tool_data(mcp.call("list_changes", q="net 1"))["count"] == 1
    limited = tool_data(mcp.call("list_changes", limit=2))
    assert limited["count"] == 4 and len(limited["changes"]) == 2


def test_create_brief(mcp, db, demo_app):
    brief = tool_data(mcp.call(
        "create_brief", project="demo-app", title="Barcode cache", description="Cache OFF lookups",
        priority="high", status="queued", host="node-1", service="demo-app", source="ops-bot",
    ))["brief"]
    assert brief["slug"] == "barcode-cache" and brief["status"] == "queued" and brief["priority"] == "high"
    assert brief["project"] == "demo-app" and brief["notes"] == []


def test_create_brief_validation(mcp, db):
    assert tool_error_text(mcp.call("create_brief", project="homelab", title="x", description="x", status="rejected"))
    assert tool_error_text(mcp.call("create_brief", project="homelab", title="x", description="x", priority="whenever"))
    assert not Brief.objects.exists()


def test_list_briefs(mcp, homelab, demo_app):
    Brief.objects.create(project=homelab, title="Ceph", status="idea", priority="low")
    Brief.objects.create(project=homelab, title="Backups v2", status="queued", priority="urgent", description="restic → kopia")
    Brief.objects.create(project=demo_app, title="Dark mode", status="done")
    assert tool_data(mcp.call("list_briefs"))["count"] == 3
    assert tool_data(mcp.call("list_briefs", project="homelab"))["count"] == 2
    assert tool_data(mcp.call("list_briefs", status="queued"))["briefs"][0]["title"] == "Backups v2"
    assert tool_data(mcp.call("list_briefs", priority="low"))["briefs"][0]["title"] == "Ceph"
    assert tool_data(mcp.call("list_briefs", q="kopia"))["count"] == 1
    assert len(tool_data(mcp.call("list_briefs", limit=1))["briefs"]) == 1


def test_get_brief_by_id_and_slug(mcp, brief, homelab):
    BriefNote.objects.create(brief=brief, body="First note", author="ops-bot")
    ChangeEntry.objects.create(project=homelab, brief=brief, title="Linked change")
    by_id = tool_data(mcp.call("get_brief", id=brief.pk))["brief"]
    by_slug = tool_data(mcp.call("get_brief", slug=brief.slug))["brief"]
    by_id_string = tool_data(mcp.call("get_brief", id=str(brief.pk)))["brief"]
    assert by_id["id"] == by_slug["id"] == by_id_string["id"] == brief.pk
    assert by_id["description"] == "Because **reasons**."
    assert by_id["notes"][0]["body"] == "First note" and by_id["notes"][0]["created_at"]
    assert by_id["changes"][0]["title"] == "Linked change"
    assert "Unknown brief" in tool_error_text(mcp.call("get_brief", slug="nope"))
    assert "required" in tool_error_text(mcp.call("get_brief"))


def test_add_brief_note(mcp, brief):
    data = tool_data(mcp.call("add_brief_note", slug=brief.slug, body="Checked the backups", author="ops-bot"))
    assert data["note"]["author"] == "ops-bot" and data["note"]["created_at"]
    assert brief.notes.get().body == "Checked the backups"
    assert "body is required" in tool_error_text(mcp.call("add_brief_note", id=brief.pk, body="  "))


def test_update_brief_status(mcp, brief):
    data = tool_data(mcp.call("update_brief_status", id=brief.pk, status="in_progress", note="Starting", author="ops-bot"))
    assert data["brief"]["status"] == "in_progress"
    assert data["note"]["status_change"] == "idea → in_progress" and data["change"] is None


def test_update_brief_status_rejected_needs_reason(mcp, brief):
    assert "rejection_reason" in tool_error_text(mcp.call("update_brief_status", id=brief.pk, status="rejected"))
    data = tool_data(mcp.call("update_brief_status", slug=brief.slug, status="rejected", rejection_reason="Using AdGuard instead"))
    assert data["brief"]["status"] == "rejected" and data["brief"]["rejection_reason"] == "Using AdGuard instead"


def test_update_brief_status_done_logs_change(mcp, brief):
    data = tool_data(mcp.call(
        "update_brief_status", id=brief.pk, status="done", note="Moved to LXC 105", log_change=True, change_category="apps-docker",
    ))
    assert data["brief"]["status"] == "done" and data["brief"]["completed_at"]
    assert data["change"]["category"] == "apps-docker" and data["change"]["brief"] == brief.slug
    assert data["brief"]["changes"][0]["id"] == data["change"]["id"]


def test_update_brief_status_done_without_change(mcp, brief):
    data = tool_data(mcp.call("update_brief_status", id=brief.pk, status="done"))
    assert data["change"] is None and not ChangeEntry.objects.exists()


def test_rationale_through_mcp_tools(mcp, db):
    tools = {t["name"]: t for t in result_of(mcp.rpc("tools/list"))["tools"]}
    assert "rationale" in tools["create_brief"]["inputSchema"]["properties"]
    assert "rationale" in tools["update_brief_status"]["inputSchema"]["properties"]

    created = tool_data(mcp.call("create_brief", project="homelab", title="ZFS scrub alerts", description="Email on errors", rationale="Silent bit rot"))["brief"]
    assert created["rationale"] == "Silent bit rot"
    assert tool_data(mcp.call("get_brief", id=created["id"]))["brief"]["rationale"] == "Silent bit rot"
    listed = tool_data(mcp.call("list_briefs", q="bit rot"))["briefs"]
    assert [b["rationale"] for b in listed] == ["Silent bit rot"]

    updated = tool_data(mcp.call("update_brief_status", id=created["id"], status="queued", rationale="Lost a disk in 2025"))
    assert updated["brief"]["rationale"] == "Lost a disk in 2025" and updated["brief"]["status"] == "queued"


def test_update_brief_status_rationale_rolls_back_on_error(mcp, brief):
    assert tool_error_text(mcp.call("update_brief_status", id=brief.pk, status="rejected", rationale="changed"))
    brief.refresh_from_db()
    assert brief.rationale == "" and brief.status == "idea"


def test_update_brief_status_invalid(mcp, brief):
    assert "Unknown status" in tool_error_text(mcp.call("update_brief_status", id=brief.pk, status="someday"))
