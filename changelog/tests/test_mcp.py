import pytest
from django.test import Client

from changelog.models import Brief, BriefNote, Category, ChangeEntry, Project
from changelog.mcp import TOOLS

ALL_TOOLS = {
    "list_projects", "list_categories", "upsert_project", "upsert_category",
    "list_changes", "get_change", "log_change", "update_change", "list_briefs",
    "get_brief", "create_brief", "update_brief_status", "add_brief_note",
    "list_milestones", "get_milestone", "create_milestone", "update_milestone", "delete_milestone",
    "list_log_spaces", "read_logs", "post_log", "resolve_log", "unresolve_log",
    "list_hosts", "upsert_host", "delete_host",
    "list_guests", "upsert_guest", "delete_guest",
    "list_services", "upsert_service", "delete_service",
    "create_prompt", "add_prompt_version", "get_prompt", "list_prompts", "update_prompt_status",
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
    assert [p["slug"] for p in projects] == ["homelab", "shakedown-online", "shakedown-app", "active-lab", "active-shelf"]


def test_list_projects_hides_archived_by_default(mcp, shakedown):
    shakedown.is_archived = True
    shakedown.save()
    assert "shakedown-online" not in {p["slug"] for p in tool_data(mcp.call("list_projects"))["projects"]}
    assert "shakedown-online" in {p["slug"] for p in tool_data(mcp.call("list_projects", include_archived=True))["projects"]}


def test_list_categories(mcp, db):
    assert len(tool_data(mcp.call("list_categories"))["categories"]) == 7
    assert len(tool_data(mcp.call("list_categories", project="homelab"))["categories"]) == 7
    assert tool_data(mcp.call("list_categories", project="active-lab"))["categories"] == []
    assert "Unknown project" in tool_error_text(mcp.call("list_categories", project="nope"))


def test_log_change(mcp, brief):
    data = tool_data(mcp.call(
        "log_change", project="Homelab", title="Upgraded PVE to 9.1", description="Ran apt full-upgrade",
        entry_date="2026-11-30", category="Infrastructure", host="pve1", guest="", service="proxmox",
        source="DocBot", rollback_path="boot previous kernel", brief_id=brief.slug,
    ))
    change = data["change"]
    assert change["project"] == "homelab" and change["category"] == "infrastructure"
    assert change["entry_date"] == "2026-11-30" and change["brief"] == brief.slug and change["source"] == "DocBot"
    assert ChangeEntry.objects.get(pk=change["id"]).rollback_path == "boot previous kernel"


def test_log_change_errors(mcp, db):
    assert "Unknown project" in tool_error_text(mcp.call("log_change", project="nope", title="x", description="x"))
    assert "Unknown category" in tool_error_text(mcp.call("log_change", project="active-lab", title="x", description="x", category="networking"))
    text = tool_error_text(mcp.call("log_change", project="homelab", title="x", description="x", entry_date="30/11/2026"))
    assert "YYYY-MM-DD" in text
    assert not ChangeEntry.objects.exists()


def test_list_changes(mcp, homelab, shakedown, networking):
    for i in range(3):
        ChangeEntry.objects.create(project=homelab, category=networking, title=f"Net {i}", host="sw1", service="unifi")
    ChangeEntry.objects.create(project=shakedown, title="Deploy", guest="ct-101", service="nginx")
    assert tool_data(mcp.call("list_changes"))["count"] == 4
    assert tool_data(mcp.call("list_changes", project="shakedown-online"))["changes"][0]["title"] == "Deploy"
    assert tool_data(mcp.call("list_changes", category="networking"))["count"] == 3
    assert tool_data(mcp.call("list_changes", host="sw1"))["count"] == 3
    assert tool_data(mcp.call("list_changes", guest="ct-101"))["count"] == 1
    assert tool_data(mcp.call("list_changes", service="nginx"))["count"] == 1
    assert tool_data(mcp.call("list_changes", q="net 1"))["count"] == 1
    limited = tool_data(mcp.call("list_changes", limit=2))
    assert limited["count"] == 4 and len(limited["changes"]) == 2


def test_create_brief(mcp, db):
    brief = tool_data(mcp.call(
        "create_brief", project="active-shelf", title="Barcode cache", description="Cache OFF lookups",
        priority="high", status="queued", host="node-1", service="active-shelf", source="mini lab bot",
    ))["brief"]
    assert brief["slug"] == "barcode-cache" and brief["status"] == "queued" and brief["priority"] == "high"
    assert brief["project"] == "active-shelf" and brief["notes"] == []


def test_create_brief_validation(mcp, db):
    assert tool_error_text(mcp.call("create_brief", project="homelab", title="x", description="x", status="rejected"))
    assert tool_error_text(mcp.call("create_brief", project="homelab", title="x", description="x", priority="whenever"))
    assert not Brief.objects.exists()


def test_list_briefs(mcp, homelab, shakedown):
    Brief.objects.create(project=homelab, title="Ceph", status="idea", priority="low")
    Brief.objects.create(project=homelab, title="Backups v2", status="queued", priority="urgent", description="restic → kopia")
    Brief.objects.create(project=shakedown, title="Dark mode", status="done")
    assert tool_data(mcp.call("list_briefs"))["count"] == 3
    assert tool_data(mcp.call("list_briefs", project="homelab"))["count"] == 2
    assert tool_data(mcp.call("list_briefs", status="queued"))["briefs"][0]["title"] == "Backups v2"
    assert tool_data(mcp.call("list_briefs", priority="low"))["briefs"][0]["title"] == "Ceph"
    assert tool_data(mcp.call("list_briefs", q="kopia"))["count"] == 1
    assert len(tool_data(mcp.call("list_briefs", limit=1))["briefs"]) == 1


def test_get_brief_by_id_and_slug(mcp, brief, homelab):
    BriefNote.objects.create(brief=brief, body="First note", author="DocBot")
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
    data = tool_data(mcp.call("add_brief_note", slug=brief.slug, body="Checked the backups", author="mini lab bot"))
    assert data["note"]["author"] == "mini lab bot" and data["note"]["created_at"]
    assert brief.notes.get().body == "Checked the backups"
    assert "body is required" in tool_error_text(mcp.call("add_brief_note", id=brief.pk, body="  "))


def test_update_brief_status(mcp, brief):
    data = tool_data(mcp.call("update_brief_status", id=brief.pk, status="in_progress", note="Starting", author="DocBot"))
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


# -- projects and categories ----------------------------------------------------------


def test_upsert_project_creates_with_ref_and_categories(mcp):
    data = tool_data(mcp.call(
        "upsert_project", name="Homer", slug="homer", description="Start page",
        categories=[{"name": "Dashboards", "slug": "boards"}, {"name": "Links"}],
    ))
    project = data["project"]
    assert data["created"] is True
    assert project["ref"] == f"P-{project['id']}" and project["slug"] == "homer"
    assert project["description"] == "Start page" and project["category_count"] == 2
    listed = {row["slug"]: row for row in tool_data(mcp.call("list_projects"))["projects"]}
    assert project == listed["homer"]
    slugs = set(Category.objects.filter(project_id=project["id"]).values_list("slug", flat=True))
    assert slugs == {"boards", "links"}


def test_upsert_project_updates_and_does_not_duplicate_categories(mcp):
    tool_data(mcp.call("upsert_project", name="Homer", categories=[{"name": "Dashboards", "slug": "boards"}]))
    data = tool_data(mcp.call(
        "upsert_project", name="homer", description="Tiles", categories=[{"name": "dashboards"}, {"name": "Links"}],
    ))
    assert data["created"] is False and data["project"]["description"] == "Tiles"
    assert data["project"]["category_count"] == 2
    assert Category.objects.filter(project__slug="homer").count() == 2


def test_upsert_project_requires_a_category_and_rolls_back(mcp):
    assert "at least one category" in tool_error_text(mcp.call("upsert_project", name="Homer"))
    assert "at least one category" in tool_error_text(mcp.call("upsert_project", name="Homer", categories=[]))
    assert not Project.objects.filter(name="Homer").exists()
    assert "slug" in tool_error_text(mcp.call(
        "upsert_project", name="Homer",
        categories=[{"name": "Dashboards", "slug": "boards"}, {"name": "Other", "slug": "boards"}],
    ))
    assert not Project.objects.filter(name="Homer").exists()


def test_upsert_category_creates_and_updates(mcp, homelab):
    data = tool_data(mcp.call(
        "upsert_category", project=homelab.ref, name="DNS", slug="dns", description="Resolvers",
    ))
    assert data["created"] is True
    assert data["category"]["project"] == "homelab" and data["category"]["slug"] == "dns"
    assert data["category"]["description"] == "Resolvers"
    listed = tool_data(mcp.call("list_categories", project="homelab"))["categories"]
    assert data["category"] == next(row for row in listed if row["slug"] == "dns")

    again = tool_data(mcp.call("upsert_category", project="Homelab", name="dns", slug="name-service", description=""))
    assert again["created"] is False and again["category"]["id"] == data["category"]["id"]
    assert again["category"]["slug"] == "name-service" and again["category"]["description"] == ""
    assert "Unknown project" in tool_error_text(mcp.call("upsert_category", project="nope", name="DNS"))


# -- update change --------------------------------------------------------------------


def test_update_change_touches_only_the_fields_given(mcp, change, brief):
    change.brief = brief
    change.source = "DocBot"
    change.save()
    original = (change.entry_date, change.source, change.ref, change.description)
    data = tool_data(mcp.call(
        "update_change", change=change.ref, title="Moved VLAN 30", hosts=["pve1", "pve2"], service="lablog-app",
        entry_date="2020-01-01", source="nope",
    ))
    updated = data["change"]
    assert updated == tool_data(mcp.call("get_change", ref=change.pk))["change"]
    assert updated["title"] == "Moved VLAN 30" and updated["hosts"] == ["pve1", "pve2"]
    assert updated["service"] == "lablog-app"
    assert updated["ref"] == original[2] and updated["description"] == original[3]
    assert updated["entry_date"] == original[0].isoformat() and updated["source"] == "DocBot"
    assert updated["brief"] == brief.slug
    by_id = tool_data(mcp.call("update_change", change=change.pk, rollback_path="revert the ports"))
    assert by_id["change"]["rollback_path"] == "revert the ports" and by_id["change"]["title"] == "Moved VLAN 30"
    assert "Unknown change" in tool_error_text(mcp.call("update_change", change="not-a-change", title="x"))


def test_update_change_unlinks_brief(mcp, change, brief):
    change.brief = brief
    change.save()
    data = tool_data(mcp.call("update_change", change=change.ref, brief_id=""))
    assert data["change"]["brief"] is None
    change.refresh_from_db()
    assert change.brief_id is None and change.ref == f"C-{change.pk}"


def test_update_change_rejects_a_brief_from_another_project(mcp, change, shakedown):
    other = Brief.objects.create(project=shakedown, title="Elsewhere", description="no")
    assert "belongs to" in tool_error_text(mcp.call("update_change", change=change.ref, brief_id=other.ref))
    assert "belongs to" in tool_error_text(mcp.call("update_change", change=change.pk, brief_id=other.slug))
    change.refresh_from_db()
    assert change.brief_id is None and change.project_id != shakedown.pk


def test_update_change_move_requires_a_category_in_the_target_project(mcp, change, shakedown, networking, brief):
    assert "needs a category" in tool_error_text(mcp.call("update_change", change=change.ref, project=shakedown.ref))
    assert "belongs to" in tool_error_text(mcp.call(
        "update_change", change=change.ref, project="shakedown-online", category=networking.slug,
    ))
    change.refresh_from_db()
    assert change.project_id != shakedown.pk and change.category_id == networking.pk

    change.brief = brief
    change.save()
    Category.objects.create(project=shakedown, name="Deploys", slug="deploys")
    assert "Pass brief_id" in tool_error_text(mcp.call(
        "update_change", change=change.ref, project=shakedown.slug, category="deploys",
    ))
    change.refresh_from_db()
    assert change.project_id != shakedown.pk

    moved = tool_data(mcp.call(
        "update_change", change=f"c{change.pk}", project=shakedown.name, category="Deploys", brief_id=None,
    ))["change"]
    assert moved["project"] == shakedown.slug and moved["category"] == "deploys" and moved["brief"] is None
    assert moved["ref"] == change.ref and moved["entry_date"] == change.entry_date.isoformat()
    assert moved["source"] == change.source


def _prompt_secret():
    return "password=" + "Ab12" * 3


def test_prompt_tools(mcp, make_token, mcp_factory, brief, homelab, shakedown):
    created = tool_data(mcp.call(
        "create_prompt", ref=brief.ref, title="Ship", text="alpha", target="lablog", author="Mark",
    ))
    ref = created["prompt"]["ref"]
    assert created["version"]["number"] == 1 and "text" not in created["version"]
    fetched = result_of(mcp.call("get_prompt", prompt=ref))
    assert fetched["content"][0]["text"] == "alpha"
    assert fetched["structuredContent"]["version"]["text"] == "alpha"
    second = tool_data(mcp.call("add_prompt_version", prompt=ref, text="beta", change_summary="second"))["version"]
    assert second["number"] == 2
    exact = result_of(mcp.call("get_prompt", prompt=f"{ref} v2"))
    assert exact["content"][0]["text"] == "beta"
    listed = tool_data(mcp.call("list_prompts", brief=brief.ref, status="draft", applied=False, target="lablog", q=ref, project=homelab.ref))
    assert listed["count"] == 1 and "text" not in listed["prompts"][0]
    v3 = tool_data(mcp.call("add_prompt_version", prompt=ref, text="gamma"))["version"]
    applied = tool_data(mcp.call(
        "update_prompt_status", prompt=f"{ref}.2", status="applied", result_summary="shipped", applied_by="Ada",
    ))
    assert applied["version"]["status"] == "applied" and applied["superseded"] == [1]
    from changelog.models import PromptVersion
    assert PromptVersion.objects.get(prompt__pk=int(ref.split("-")[1]), number=1).status == "superseded"
    assert PromptVersion.objects.get(prompt__pk=int(ref.split("-")[1]), number=3).status == "draft"
    change = tool_data(mcp.call(
        "log_change", project=homelab.slug, title="From the prompt", description="done", prompt_version=f"{ref} v2",
    ))["change"]
    assert change["prompt_version"] == f"{ref} v2" and change["brief"] == brief.slug
    other = Brief.objects.create(project=homelab, title="Other", slug="other-mcp-brief")
    assert "different brief" in tool_error_text(mcp.call(
        "update_change", change=change["ref"], brief_id=other.ref,
    ))
    assert "belongs to" in tool_error_text(mcp.call(
        "log_change", project=shakedown.slug, title="Nope", description="x", prompt_version=f"{ref} v2",
    ))
    unlinked = tool_data(mcp.call("update_change", change=change["ref"], prompt_version=""))["change"]
    assert unlinked["prompt_version"] is None
    relinked = tool_data(mcp.call("update_change", change=change["ref"], prompt_version=f"{ref}.2"))["change"]
    assert relinked["prompt_version"] == f"{ref} v2"
    found = tool_data(mcp.call("list_changes", prompt=ref))
    assert found["count"] == 1
    brief_body = tool_data(mcp.call("get_brief", ref=brief.ref))["brief"]
    assert brief_body["prompts"][0]["ref"] == ref and "text" not in brief_body["prompts"][0]
    assert "beta" not in str(brief_body["prompts"])
    secret = _prompt_secret()
    assert secret not in tool_error_text(mcp.call("create_prompt", ref=brief.ref, title="Bad", text=secret))
    _token, raw = make_token("ro", can_write=False)
    reader = mcp_factory(raw)
    assert reader.call("create_prompt", ref=brief.ref, title="x", text="y").status_code == 403
    assert reader.call("add_prompt_version", prompt=ref, text="z").status_code == 403
    assert reader.call("update_prompt_status", prompt=ref, status="sent").status_code == 403
    assert tool_data(reader.call("list_prompts"))["count"] >= 1
    assert result_of(reader.call("get_prompt", prompt=ref, include_text=False))["content"][0]["text"] != "beta"
    kept = result_of(reader.call("get_prompt", prompt=f"{ref} v{v3['number']}"))
    assert kept["content"][0]["text"] == "gamma"
