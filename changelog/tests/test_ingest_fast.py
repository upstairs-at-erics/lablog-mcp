"""The lean webhook path: same responses as the view, a short cache, and the batch endpoint."""

import json

import pytest
from django.test import Client, RequestFactory, override_settings

from changelog.log_views import log_ingest
from changelog.middleware import LogIngestFastPathMiddleware, match_ingest
from changelog.models import LogRetentionSetting, LogSpace
from changelog.services import ingest_cache, logs


@pytest.fixture
def space(homelab):
    return LogSpace.objects.create(project=homelab, name="PBS sync", slug="pbsync")


def _body(payload):
    if isinstance(payload, (bytes, str)):
        return payload
    return json.dumps(payload)


def _post(client, path, payload):
    return client.post(path, _body(payload), content_type="application/json")


def _without_fast_path(settings):
    return [item for item in settings.MIDDLEWARE if item != "changelog.middleware.LogIngestFastPathMiddleware"]


@pytest.mark.parametrize(
    "case",
    ["ok", "bad-json", "unknown", "inactive", "get", "oversize"],
)
def test_fast_path_matches_the_view(space, settings, case):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 64
    path = f"/hooks/logs/{space.slug}/"
    payload = {"log": "hello", "severity": "info"}
    method = "post"
    if case == "bad-json":
        payload = "not json"
    elif case == "unknown":
        path = "/hooks/logs/nope/"
    elif case == "inactive":
        space.is_active = False
        space.save()
    elif case == "get":
        method = "get"
    elif case == "oversize":
        payload = b'{"log":"' + b"x" * 80 + b'"}'
    fast = getattr(Client(), method)(path, data=_body(payload) if method == "post" else None, content_type="application/json")
    with override_settings(MIDDLEWARE=_without_fast_path(settings), DATA_UPLOAD_MAX_MEMORY_SIZE=64):
        slow = getattr(Client(), method)(path, data=_body(payload) if method == "post" else None, content_type="application/json")
    assert fast.status_code == slow.status_code
    if case == "ok":
        assert fast.status_code == 201 and set(fast.json()) == set(slow.json()) == {"id", "slug", "severity", "date"}
        assert fast.json()["slug"] == slow.json()["slug"] == space.slug
    else:
        assert fast.content == slow.content


def test_api_alias_matches_the_view(space, settings):
    path = f"/api/v1/logs/{space.slug}/ingest/"
    fast = _post(Client(), path, {"log": "via api"})
    with override_settings(MIDDLEWARE=_without_fast_path(settings)):
        slow = _post(Client(), path, {"log": "via api"})
    assert fast.status_code == slow.status_code == 201
    assert fast.json()["slug"] == slow.json()["slug"] == space.slug


def test_other_paths_still_use_sessions_and_csrf(client, user):
    page = client.get("/login/")
    assert page.status_code == 200 and "lablog_csrftoken" in page.cookies
    denied = Client(enforce_csrf_checks=True).post("/login/", {"username": "mark", "password": "nope"})
    assert denied.status_code == 403
    client.force_login(user)
    assert "lablog_sessionid" in client.cookies
    assert match_ingest("/login/") is None
    assert match_ingest("/hooks/logs/pbsync/") == ("pbsync", False)
    assert match_ingest("/hooks/logs/pbsync/batch/") == ("pbsync", True)
    assert match_ingest("/api/v1/logs/pbsync/ingest/") == ("pbsync", False)


def test_view_callable_is_the_same_function(space):
    request = RequestFactory().post(
        f"/hooks/logs/{space.slug}/", data=b'{"log": "direct"}', content_type="application/json"
    )
    direct = log_ingest(request, space.slug)
    via = _post(Client(), f"/hooks/logs/{space.slug}/", {"log": "direct"})
    assert direct.status_code == via.status_code == 201
    assert json.loads(direct.content)["severity"] == via.json()["severity"] == "info"
    assert isinstance(LogIngestFastPathMiddleware(lambda request: None), LogIngestFastPathMiddleware)


def test_deactivating_or_deleting_a_space_is_immediate(client, space, fake_redis):
    assert _post(client, f"/hooks/logs/{space.slug}/", {"log": "on"}).status_code == 201
    space.is_active = False
    space.save()
    assert _post(client, f"/hooks/logs/{space.slug}/", {"log": "off"}).json()["detail"].endswith("disabled.")
    space.is_active = True
    space.save()
    assert _post(client, f"/hooks/logs/{space.slug}/", {"log": "back"}).status_code == 201
    space.delete()
    assert _post(client, f"/hooks/logs/{space.slug}/", {"log": "gone"}).status_code == 404


def test_unknown_slug_is_cached_and_a_later_save_clears_it(client, homelab, monkeypatch):
    assert _post(client, "/hooks/logs/nosuch/", {"log": "x"}).status_code == 404
    calls = []
    real = ingest_cache.LogSpace.objects.filter

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(ingest_cache.LogSpace.objects, "filter", counting)
    assert _post(client, "/hooks/logs/nosuch/", {"log": "x"}).status_code == 404
    assert calls == []
    LogSpace.objects.create(project=homelab, name="New", slug="nosuch")
    assert _post(client, "/hooks/logs/nosuch/", {"log": "x"}).status_code == 201


def test_retention_change_is_picked_up_and_a_quiet_update_waits_for_the_ttl(space, fake_redis, monkeypatch):
    LogRetentionSetting(retention_value=1, retention_unit="days", auto_trim_enabled=False).save()
    from datetime import timedelta

    from django.utils import timezone

    old = timezone.now() - timedelta(days=5)
    fake_redis.xadd(logs.stream_key(space.slug), {"log": "expired"}, id=f"{int(old.timestamp() * 1000)}-0")
    logs._last_trim.clear()
    logs.append_log(space, {"log": "kept"})
    assert [entry["log"] for entry in logs.read_logs(space.slug)["entries"]] == ["kept", "expired"]

    LogRetentionSetting.objects.filter(pk=1).update(auto_trim_enabled=True)
    logs._last_trim.clear()
    logs.append_log(space, {"log": "still cached"})
    assert "expired" in [entry["log"] for entry in logs.read_logs(space.slug)["entries"]]

    generation, _expires, setting = ingest_cache._retention
    ingest_cache._retention = (generation, __import__("time").monotonic() - 1, setting)
    logs._last_trim.clear()
    logs.append_log(space, {"log": "trimmed"})
    assert [entry["log"] for entry in logs.read_logs(space.slug)["entries"]] == ["trimmed", "still cached", "kept"]


def test_batch_mixed_entries_land_in_order(client, space, fake_redis):
    response = _post(
        client,
        f"/hooks/logs/{space.slug}/batch/",
        [{"log": "one"}, {"severity": "info"}, {"log": "two", "severity": "warning"}, "nope"],
    )
    body = response.json()
    assert response.status_code == 201
    assert body["accepted"] == 2 and [item["index"] for item in body["rejected"]] == [1, 3]
    assert body["rejected"][0]["detail"]
    stored = [fields["log"] for _id, fields in fake_redis.xrange(logs.stream_key(space.slug))]
    assert stored == ["one", "two"]
    assert body["ids"] == [entry_id for entry_id, _fields in fake_redis.xrange(logs.stream_key(space.slug))]


def test_batch_limits_and_all_invalid(client, space, fake_redis, settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 3 * 1024 * 1024
    empty = _post(client, f"/hooks/logs/{space.slug}/batch/", [])
    assert empty.status_code == 400 and empty.json()["accepted"] == 0
    bad = _post(client, f"/hooks/logs/{space.slug}/batch/", [{"log": ""}, {"log": "   "}])
    assert bad.status_code == 400 and bad.json()["accepted"] == 0 and len(bad.json()["rejected"]) == 2
    assert _post(client, f"/hooks/logs/{space.slug}/batch/", {"log": "not a list"}).status_code == 400
    too_many = _post(client, f"/hooks/logs/{space.slug}/batch/", [{"log": "x"}] * 501)
    assert too_many.status_code == 400 and "500" in too_many.json()["detail"]
    huge = b'[{"log": "' + b"x" * (2 * 1024 * 1024) + b'"}]'
    over = client.post(f"/hooks/logs/{space.slug}/batch/", huge, content_type="application/json")
    assert over.status_code == 400 and "2 MB" in over.json()["detail"]
    assert fake_redis.xlen(logs.stream_key(space.slug)) == 0
    space.is_active = False
    space.save()
    assert _post(client, f"/hooks/logs/{space.slug}/batch/", [{"log": "x"}]).status_code == 403
    assert _post(client, "/hooks/logs/nosuch/batch/", [{"log": "x"}]).status_code == 404


def test_batch_posts_share_one_pipeline(client, space, fake_redis, monkeypatch):
    logs._last_trim[logs.stream_key(space.slug)] = __import__("time").monotonic()
    calls = []
    real = fake_redis.pipeline

    def wrapped(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "pipeline", wrapped)
    assert _post(client, f"/hooks/logs/{space.slug}/batch/", [{"log": "a"}, {"log": "b"}]).status_code == 201
    assert calls == [{"transaction": False}]
    assert fake_redis.xlen(logs.stream_key(space.slug)) == 2


def test_mcp_post_log_entries(mcp, space, fake_redis):
    result = mcp.call(
        "post_log",
        space="pbsync",
        entries=[{"log": "first", "severity": "info"}, {"log": ""}, {"log": "third", "severity": "error"}],
    ).json()["result"]
    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["accepted"] == 2 and data["rejected"][0]["index"] == 1
    assert [fields["log"] for _id, fields in fake_redis.xrange("lablog:logs:pbsync")] == ["first", "third"]
    tools = {tool["name"]: tool for tool in mcp.rpc("tools/list").json()["result"]["tools"]}
    assert "entries" in tools["post_log"]["inputSchema"]["properties"]
    assert mcp.call("post_log", space="pbsync", entries=[{"log": ""}]).json()["result"]["isError"] is True
    assert mcp.call("post_log", space="pbsync").json()["result"]["isError"] is True
