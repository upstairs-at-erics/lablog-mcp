import json
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from io import StringIO

import fakeredis
import pytest
import redis
from django.core.management import call_command
from django.db import IntegrityError
from django.db.models import ProtectedError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from changelog.models import RESERVED_LOG_SLUGS, LogRetentionSetting, LogSpace, Project, generate_log_slug
from changelog.services import logs
from changelog.services.live import live_stamp, parse_keys
from changelog.tests.conftest import BearerClient
from changelog.tests.test_mcp import tool_data, tool_error_text


@pytest.fixture
def space(homelab):
    return LogSpace.objects.create(project=homelab, name="PBS sync", slug="pbsync", default_appname="pbs-backup")


@pytest.fixture
def other_space(shakedown):
    return LogSpace.objects.create(project=shakedown, name="Shakedown web", slug="shkweb")


def ingest(client, slug, data, path=None, **headers):
    """POST like a script would: JSON body, no auth header."""
    body = data if isinstance(data, (str, bytes)) else json.dumps(data)
    return client.post(path or f"/hooks/logs/{slug}/", body, content_type="application/json", **headers)


def seed(space, *entries):
    """Append entries (dicts, or plain messages) through the service, oldest first."""
    return [logs.append_log(space, e if isinstance(e, dict) else {"log": e}) for e in entries]


def add_at(client, slug, when, message):
    """An entry with an explicit stream ID (receive time), for retention tests."""
    ms = int(when.timestamp() * 1000)
    return client.xadd(logs.stream_key(slug), {"log": message, "date": when.isoformat(), "severity": "info"}, id=f"{ms}-0")


class DownRedis:
    """Stands in for an unreachable Redis: every command raises ConnectionError."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.exceptions.ConnectionError("Error 111 connecting to redis.example:6379. Connection refused.")

        return fail


@pytest.fixture
def redis_down(monkeypatch):
    monkeypatch.setattr(logs, "get_client", lambda: DownRedis())


# -- isolation ------------------------------------------------------------------------


def test_tests_never_use_live_redis(fake_redis, settings):
    assert isinstance(logs.get_client(), fakeredis.FakeRedis)
    assert settings.REDIS_URL == "redis://127.0.0.1:1/15"


def test_unconfigured_redis_is_reported():
    with pytest.raises(logs.RedisUnavailable, match="REDIS_URL"):
        logs._connect("")


# -- models ---------------------------------------------------------------------------


def test_log_space_basics(space):
    assert space.ref == f"L-{space.pk}"
    assert space.stream_key == "lablog:logs:pbsync"
    assert space.get_absolute_url() == "/logs/pbsync/"
    assert str(space) == "PBS sync"
    assert space.is_active


SIX = re.compile(r"^[a-z0-9]{6}$")


def test_generated_slug_is_six_random_chars(homelab):
    slugs = {LogSpace.objects.create(project=homelab, name="Backups").slug for _ in range(25)}
    assert len(slugs) == 25 and all(SIX.match(slug) for slug in slugs)
    assert LogSpace.objects.create(project=homelab, name="Setup").slug not in RESERVED_LOG_SLUGS


def test_generated_slug_skips_taken_and_reserved(homelab, monkeypatch):
    LogSpace.objects.create(project=homelab, name="Taken", slug="aaaaaa")
    monkeypatch.setattr("changelog.models.RESERVED_LOG_SLUGS", {"cccccc"})
    picks = iter("aaaaaa" + "cccccc" + "bbbbbb")
    monkeypatch.setattr("changelog.models.secrets.choice", lambda alphabet: next(picks))
    assert generate_log_slug() == "bbbbbb"


@pytest.mark.parametrize("slug", ["abc", "abcdefg", "ab-cd1", "ABCDEF", "abc de", ""])
def test_model_rejects_bad_slugs(homelab, slug):
    from django.core.exceptions import ValidationError

    space = LogSpace(project=homelab, name="x", slug=slug)
    with pytest.raises(ValidationError) as exc:
        space.full_clean()
    assert "slug" in exc.value.message_dict


def test_model_accepts_six_char_slug(homelab):
    space = LogSpace(project=homelab, name="x", slug="k3x9qa")
    space.full_clean()
    space.save()
    assert space.slug == "k3x9qa" and space.stream_key == "lablog:logs:k3x9qa"


def test_slug_is_unique(space, shakedown):
    with pytest.raises(IntegrityError):
        LogSpace.objects.create(project=shakedown, name="Clash", slug="pbsync")


def test_project_with_log_spaces_is_protected(space, homelab):
    with pytest.raises(ProtectedError):
        Project.objects.filter(pk=homelab.pk).delete()
    assert LogSpace.objects.filter(pk=space.pk).exists()


def test_retention_singleton(db):
    setting = LogRetentionSetting.load()
    assert (setting.pk, setting.retention_value, setting.retention_unit, setting.auto_trim_enabled) == (1, 30, "days", True)
    LogRetentionSetting(retention_value=2, retention_unit="weeks").save()
    assert LogRetentionSetting.objects.count() == 1 and LogRetentionSetting.load().retention_value == 2


@pytest.mark.parametrize(
    "value,unit,expected",
    [
        (30, "days", datetime(2026, 11, 4, 12, tzinfo=dt_timezone.utc)),
        (2, "weeks", datetime(2026, 11, 20, 12, tzinfo=dt_timezone.utc)),
        (1, "months", datetime(2026, 11, 4, 12, tzinfo=dt_timezone.utc)),
        (13, "months", datetime(2025, 11, 4, 12, tzinfo=dt_timezone.utc)),
    ],
)
def test_retention_cutoff(db, value, unit, expected):
    now = datetime(2026, 12, 4, 12, tzinfo=dt_timezone.utc)
    setting = LogRetentionSetting(retention_value=value, retention_unit=unit)
    assert setting.cutoff(now) == expected
    assert setting.cutoff_ms(now) == int(expected.timestamp() * 1000)


def test_month_cutoff_clamps_to_month_end(db):
    now = datetime(2026, 3, 31, 9, tzinfo=dt_timezone.utc)
    assert LogRetentionSetting(retention_value=1, retention_unit="months").cutoff(now) == datetime(2026, 2, 28, 9, tzinfo=dt_timezone.utc)


# -- ingest webhook -------------------------------------------------------------------


@pytest.mark.parametrize("severity", logs.SEVERITIES)
def test_ingest_each_severity(client, space, fake_redis, severity):
    payload = {
        "log": f"{severity} happened", "date": "2026-12-04T00:45:00Z", "severity": severity.upper(),
        "appname": "pbs-backup", "function": "run_backup", "subfunction": "verify_chunks",
    }
    response = ingest(client, space.slug, payload)
    assert response.status_code == 201, response.content
    body = response.json()
    assert body["slug"] == "pbsync" and body["severity"] == severity
    assert body["date"] == "2026-12-04T00:45:00+00:00"
    [(entry_id, fields)] = fake_redis.xrange("lablog:logs:pbsync")
    assert entry_id == body["id"]
    assert fields == {
        "log": f"{severity} happened", "date": "2026-12-04T00:45:00+00:00", "severity": severity,
        "appname": "pbs-backup", "function": "run_backup", "subfunction": "verify_chunks",
    }


def test_ingest_defaults_severity_and_date(client, space, fake_redis):
    before = timezone.now()
    body = ingest(client, space.slug, {"log": "hello"}).json()
    assert body["severity"] == "info"
    assert before - timedelta(seconds=1) <= datetime.fromisoformat(body["date"]) <= timezone.now()
    fields = fake_redis.xrange("lablog:logs:pbsync")[0][1]
    assert fields["appname"] == fields["function"] == fields["subfunction"] == ""


def test_ingest_naive_date_is_local_time(client, space):
    body = ingest(client, space.slug, {"log": "x", "date": "2026-07-01T10:00:00"}).json()
    assert body["date"] == "2026-07-01T10:00:00+01:00"


@pytest.mark.parametrize(
    "payload,message",
    [
        ({"log": "x", "severity": "fatal"}, "severity"),
        ({"log": "x", "severity": "warn"}, "severity"),
        ({"log": "   "}, "log"),
        ({"severity": "info"}, "log"),
        ({"log": ["a"]}, "log"),
        ({"log": "x", "date": "yesterday"}, "date"),
        ({"log": "x", "appname": {"a": 1}}, "appname"),
        ({"log": "x" * (logs.LOG_MAX_CHARS + 1)}, "log"),
        ([{"log": "x"}], "JSON object"),
    ],
)
def test_ingest_validation(client, space, fake_redis, payload, message):
    response = ingest(client, space.slug, payload)
    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert fake_redis.xlen("lablog:logs:pbsync") == 0


def test_ingest_rejects_non_json(client, space):
    response = ingest(client, space.slug, "log=hello")
    assert response.status_code == 400 and "JSON" in response.json()["detail"]


def test_ingest_needs_no_auth_header(client, space, other_space, fake_redis):
    response = ingest(client, space.slug, {"log": "no header"})
    assert response.status_code == 201 and "WWW-Authenticate" not in response
    assert response.json()["slug"] == "pbsync"
    assert ingest(client, other_space.slug, {"log": "other"}).status_code == 201
    assert [fields["log"] for _id, fields in fake_redis.xrange("lablog:logs:pbsync")] == ["no header"]
    assert [fields["log"] for _id, fields in fake_redis.xrange("lablog:logs:shkweb")] == ["other"]


def test_ingest_ignores_stray_auth_headers(client, space, fake_redis):
    for headers in ({"HTTP_AUTHORIZATION": "Bearer garbage"}, {"HTTP_X_LOG_TOKEN": "llt_old"}):
        assert ingest(client, space.slug, {"log": "x"}, **headers).status_code == 201
    assert fake_redis.xlen("lablog:logs:pbsync") == 2


def test_ingest_slug_is_exact(client, space, fake_redis):
    for slug in ("PBSYNC", "pbsyn", "pbsync1", "zzzzzz"):
        assert ingest(client, slug, {"log": "x"}).status_code == 404, slug
    assert fake_redis.xlen("lablog:logs:pbsync") == 0


def test_ingest_unknown_inactive_and_method(client, space, fake_redis):
    assert ingest(client, "nope", {"log": "x"}).status_code == 404
    space.is_active = False
    space.save()
    assert ingest(client, space.slug, {"log": "x"}).status_code == 403
    assert ingest(client, space.slug, {"log": "x"}, path=f"/api/v1/logs/{space.slug}/ingest/").status_code == 403
    assert ingest(client, "zzzzzz", {"log": "x"}, path="/api/v1/logs/zzzzzz/ingest/").status_code == 404
    response = client.get(f"/hooks/logs/{space.slug}/")
    assert response.status_code == 405 and response["Allow"] == "POST"
    assert fake_redis.xlen("lablog:logs:pbsync") == 0


def test_ingest_api_alias(client, space, fake_redis):
    response = ingest(client, space.slug, {"log": "via api"}, path=f"/api/v1/logs/{space.slug}/ingest/")
    assert response.status_code == 201
    assert fake_redis.xrange("lablog:logs:pbsync")[0][1]["log"] == "via api"


def test_ingest_is_csrf_exempt(space):
    response = ingest(Client(enforce_csrf_checks=True), space.slug, {"log": "x"})
    assert response.status_code == 201


def test_ingest_redis_down_is_503(client, space, redis_down):
    response = ingest(client, space.slug, {"log": "x"})
    assert response.status_code == 503 and "unreachable" in response.json()["detail"]


def test_xadd_uses_approximate_maxlen_cap(space, fake_redis, settings, monkeypatch):
    settings.LABLOG_LOG_MAXLEN = 1234
    calls = []
    real_pipeline = fake_redis.pipeline

    def wrapped(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)
        real_eval = pipe.eval

        def spy(script, numkeys, *rest):
            calls.append((script, rest))
            return real_eval(script, numkeys, *rest)

        pipe.eval = spy
        return pipe

    monkeypatch.setattr(fake_redis, "pipeline", wrapped)
    seed(space, "x")
    script, rest = calls[0]
    assert "MAXLEN" in script and "'~'" in script and rest[1] == "1234"


# -- reading & filtering --------------------------------------------------------------


@pytest.fixture
def mixed(space):
    return seed(
        space,
        {"log": "starting backup", "severity": "debug", "appname": "pbs-backup", "function": "run_backup", "date": "2026-12-01T08:00:00Z"},
        {"log": "copied 42 chunks", "severity": "info", "appname": "pbs-backup", "function": "run_backup", "subfunction": "copy", "date": "2026-12-02T08:00:00Z"},
        {"log": "slow disk", "severity": "warning", "appname": "pbs-backup", "function": "verify", "subfunction": "verify_chunks", "date": "2026-12-03T08:00:00Z"},
        {"log": "checksum mismatch", "severity": "error", "appname": "pbs-backup", "function": "verify", "subfunction": "verify_chunks", "date": "2026-12-03T09:00:00Z"},
        {"log": "datastore offline", "severity": "critical", "appname": "Zfs-Watch", "function": "poll", "date": "2026-12-04T08:00:00Z"},
    )


def messages_of(**filters):
    return [e["log"] for e in logs.read_logs("pbsync", **filters)["entries"]]


def test_read_newest_first_with_total(mixed):
    result = logs.read_logs("pbsync")
    assert [e["log"] for e in result["entries"]] == [
        "datastore offline", "checksum mismatch", "slow disk", "copied 42 chunks", "starting backup",
    ]
    assert result["total"] == 5 and result["complete"]
    first = result["entries"][0]
    assert first["id"] == mixed[-1]["id"] and first["severity"] == "critical" and first["received_at"]


def test_read_filters(mixed):
    assert messages_of(severity="error") == ["checksum mismatch"]
    assert messages_of(severity="warning,error") == ["checksum mismatch", "slow disk"]
    assert messages_of(severity="all") == messages_of()
    assert messages_of(appname="zfs-watch") == ["datastore offline"]
    assert messages_of(function="run_backup") == ["copied 42 chunks", "starting backup"]
    assert messages_of(subfunction="VERIFY_CHUNKS") == ["checksum mismatch", "slow disk"]
    assert messages_of(q="CHUNK") == ["checksum mismatch", "slow disk", "copied 42 chunks"]
    assert messages_of(q="zfs") == ["datastore offline"]
    assert messages_of(limit=2) == ["datastore offline", "checksum mismatch"]
    assert messages_of(function="verify", severity="warning") == ["slow disk"]
    assert messages_of(date_from="2026-12-03") == ["datastore offline", "checksum mismatch", "slow disk"]
    assert messages_of(date_to="2026-12-02") == ["copied 42 chunks", "starting backup"]
    assert messages_of(date_from="2026-12-03T08:30:00Z", date_to="2026-12-03T09:00:00Z") == ["checksum mismatch"]


def test_read_filter_validation(mixed):
    with pytest.raises(logs.LogValidationError):
        logs.read_logs("pbsync", severity="loud")
    with pytest.raises(logs.LogValidationError):
        logs.read_logs("pbsync", date_from="12/03/2026")
    with pytest.raises(logs.LogValidationError):
        logs.read_logs("pbsync", limit="lots")
    assert len(logs.read_logs("pbsync", limit=99999)["entries"]) == 5


def test_filtered_read_pages_through_the_stream(space, monkeypatch):
    monkeypatch.setattr(logs, "SCAN_BATCH", 3)
    seed(space, *[{"log": f"m{i}", "severity": "error" if i % 4 == 0 else "info"} for i in range(12)])
    assert messages_of(severity="error") == ["m8", "m4", "m0"]
    assert messages_of(severity="error", limit=2) == ["m8", "m4"]


def test_scan_cap_reports_incomplete(space, monkeypatch):
    monkeypatch.setattr(logs, "SCAN_BATCH", 2)
    monkeypatch.setattr(logs, "MAX_SCAN", 4)
    seed(space, *[f"m{i}" for i in range(10)])
    result = logs.read_logs("pbsync", q="m0")
    assert result["entries"] == [] and result["complete"] is False


def test_read_missing_stream_is_empty(space):
    assert logs.read_logs("pbsync") == {"entries": [], "total": 0, "scanned": 0, "complete": True}


# -- live refresh ---------------------------------------------------------------------


def test_stream_stamp_moves_on_ingest(client, space):
    before = logs.stream_stamp("pbsync")
    assert before == "0-0:0"
    body = ingest(client, space.slug, {"log": "new"}).json()
    after = logs.stream_stamp("pbsync")
    assert after == f"{body['id']}:1"
    assert live_stamp(["logs:pbsync"]) == after


def test_live_stamp_endpoint_for_log_keys(client, space):
    url = reverse("live_stamp")
    first = client.get(url, {"keys": "logs:pbsync"}).json()["stamp"]
    ingest(client, space.slug, {"log": "new"})
    assert client.get(url, {"keys": "logs:pbsync"}).json()["stamp"] != first


def test_parse_keys_accepts_log_keys_only_when_well_formed():
    assert parse_keys("changes,logs:pbsync,logs:,logs:a b,bogus") == ["changes", "logs:pbsync"]


def test_live_stamp_when_redis_down(redis_down):
    assert live_stamp(["logs:pbsync"]) == "unavailable"


# -- retention ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,unit,old_days,new_days",
    [(30, "days", 40, 10), (2, "weeks", 20, 10), (1, "months", 40, 20)],
)
def test_trim_by_retention(space, fake_redis, value, unit, old_days, new_days):
    LogRetentionSetting(retention_value=value, retention_unit=unit).save()
    now = timezone.now()
    add_at(fake_redis, space.slug, now - timedelta(days=old_days + 1), "older")
    add_at(fake_redis, space.slug, now - timedelta(days=old_days), "old")
    add_at(fake_redis, space.slug, now - timedelta(days=new_days), "recent")
    assert logs.trim_log_space(space.slug) == 2
    assert messages_of() == ["recent"]
    assert logs.trim_log_space(space.slug) == 0


def test_trim_all_and_command(space, other_space, fake_redis):
    now = timezone.now()
    for s in (space, other_space):
        add_at(fake_redis, s.slug, now - timedelta(days=90), "ancient")
        add_at(fake_redis, s.slug, now - timedelta(days=1), "fresh")
    assert logs.trim_all_log_spaces() == {"pbsync": 1, "shkweb": 1}
    out = StringIO()
    call_command("trim_logs", stdout=out)
    assert "pbsync: removed 0" in out.getvalue() and "Trimmed 2 log space(s)" in out.getvalue()
    assert messages_of() == ["fresh"]


def test_trim_logs_command_fails_cleanly_when_redis_down(space, redis_down):
    from django.core.management.base import CommandError

    with pytest.raises(CommandError, match="unreachable"):
        call_command("trim_logs", stdout=StringIO())


def test_auto_trim_on_write(space, fake_redis):
    LogRetentionSetting(retention_value=1, retention_unit="days").save()
    add_at(fake_redis, space.slug, timezone.now() - timedelta(days=5), "expired")
    seed(space, "fresh")
    assert messages_of() == ["fresh"]


def test_auto_trim_disabled(space, fake_redis):
    LogRetentionSetting(retention_value=1, retention_unit="days", auto_trim_enabled=False).save()
    add_at(fake_redis, space.slug, timezone.now() - timedelta(days=5), "expired")
    seed(space, "fresh")
    assert messages_of() == ["fresh", "expired"]


def test_auto_trim_is_throttled(space, fake_redis, settings):
    settings.LABLOG_LOG_TRIM_INTERVAL = 3600
    seed(space, "first write trims (nothing to do)")
    LogRetentionSetting(retention_value=1, retention_unit="days").save()
    fake_redis.xadd(logs.stream_key(space.slug), {"log": "x"}, id="9999999999998-0")
    calls = []
    real_pipeline = fake_redis.pipeline

    def wrapped(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)
        real_xtrim = pipe.xtrim

        def spy(*xargs, **xkwargs):
            calls.append(xkwargs)
            return real_xtrim(*xargs, **xkwargs)

        pipe.xtrim = spy
        return pipe

    fake_redis.pipeline = wrapped
    seed(space, "second write within the interval")
    assert calls == []


# -- web: navigation ------------------------------------------------------------------


def _nav(html):
    return html[html.index('id="navbarMain"'):html.index('id="project-focus"')]


def test_navbar_has_single_logger_entry(auth_client, space):
    html = auth_client.get(reverse("changelog")).content.decode()
    nav = _nav(html)
    labels = re.findall(r'class="nav-link[^"]*"[^>]*>\s*<i[^>]*></i>\s*([A-Za-z]+)', nav)
    assert labels[:6] == ["Changelog", "Briefs", "Prompts", "Milestones", "Logger", "Dashboard"]
    assert "AppLogs" not in html and "App Logs" not in html
    assert nav.count('href="/logs/setup/"') == 1 and 'href="/logs/"' not in nav
    assert 'href="/system/logs/"' in nav and "Log Rotation" in nav
    footer = html[html.index("<footer"):]
    assert footer.index(">Milestones<") < footer.index(">Logger<") and 'href="/logs/setup/"' in footer


@pytest.mark.parametrize("url", ["/logs/setup/", "/logs/pbsync/", "/logs/pbsync/edit/"])
def test_logger_nav_active(auth_client, space, url):
    assert 'class="nav-link active" href="/logs/setup/"' in auth_client.get(url).content.decode()


def test_nothing_links_to_old_logs_index(auth_client, space, mixed):
    for url in ("/", "/logs/setup/", "/logs/pbsync/", "/logs/pbsync/edit/", "/system/logs/"):
        assert 'href="/logs/"' not in auth_client.get(url).content.decode(), url


# -- web: viewer ----------------------------------------------------------------------


def test_logs_index_redirects_to_log_spaces_list(client, auth_client, space):
    assert auth_client.get("/logs/").url == "/logs/setup/"
    assert client.get("/logs/").url == "/logs/setup/"


def test_viewer_is_open_and_live(client, space, mixed):
    response = client.get(reverse("log_view", args=[space.slug]))
    assert response.status_code == 200
    html = response.content.decode()
    for text in ("datastore offline", "checksum mismatch", "verify_chunks", "Zfs-Watch", "sev-critical"):
        assert text in html
    assert 'data-keys="logs:pbsync"' in html and 'data-live-interval="2000"' in html
    assert 'id="live-pause"' in html and 'id="log-rows" data-live-part' in html
    assert f'data-entry="{mixed[-1]["id"]}"' in html
    assert "bi-dash-circle" not in html


def test_drop_removes_one_log_line(auth_client, space, mixed, fake_redis):
    html = auth_client.get("/logs/pbsync/").content.decode()
    row = html[html.index('<tr class="log-row'):html.index("</tr>", html.index('<tr class="log-row'))]
    assert row.index("bi-dash-circle") < row.index("log-time")
    entry_id = mixed[-1]["id"]
    assert f'name="entry" value="{entry_id}"' in html
    gone = auth_client.post("/logs/pbsync/drop/", {"entry": entry_id, "next": "/logs/pbsync/?severity=critical"}, follow=True)
    assert gone.redirect_chain[-1][0] == "/logs/pbsync/?severity=critical"
    assert "datastore offline" not in gone.content.decode()
    assert fake_redis.xlen("lablog:logs:pbsync") == 4
    kept = auth_client.post("/logs/pbsync/drop/", {"entry": "not-an-id", "next": "/logs/pbsync/"})
    assert kept.url == "/logs/pbsync/" and fake_redis.xlen("lablog:logs:pbsync") == 4
    auth_client.post("/logs/pbsync/drop/", {"entry": mixed[0]["id"], "next": "https://evil.example/"})
    assert fake_redis.xlen("lablog:logs:pbsync") == 3


def test_viewer_header_identity_left_selector_right(auth_client, space, mixed):
    html = auth_client.get("/logs/pbsync/").content.decode()
    header = html[html.index('id="log-header"'):html.index('id="log-filters"')]
    identity = header[header.index('id="log-identity"'):header.index('id="log-switcher"')]
    assert "PBS sync" in identity and space.ref in identity and 'data-copy-text="pbsync"' in identity
    assert '<div class="dropdown ms-auto d-flex align-items-center" id="log-switcher">' in header
    assert header.index('id="log-identity"') < header.index('id="log-switcher"')
    content = html[html.index("<main"):html.index("<footer")]
    assert "lablog:logs:" not in content and "stream_key" not in content
    assert "slug <code>" not in content and content.count('data-copy-text="pbsync"') == 1
    assert "Setup &amp; example" not in content and "Setup example" not in content
    assert 'href="/logs/pbsync/edit/"' not in content


def test_filters_render_below_severity_selector(client, space, mixed):
    html = client.get("/logs/pbsync/").content.decode()
    form = html[html.index('id="log-filters"'):html.index('id="log-total"')]
    assert form.index('id="severity-pills"') < form.index('id="log-filter-row"')
    row = form[form.index('id="log-filter-row"'):]
    positions = [row.index(f'name="{name}"') for name in ("q", "appname", "function", "subfunction")]
    assert positions == sorted(positions)
    assert row.count("form-control-sm") >= 4 and "<label" not in row
    assert html.index('id="log-header"') < html.index('id="log-filters"') < html.index('id="log-rows"')


COLUMN_ORDER = ["time", "severity", "appname", "function", "subfunction", "message"]


def _rows_fragment(html):
    return html[html.index('<div id="log-rows" data-live-part>'):html.index("</table>")]


def _row_cells(row_html):
    """Classify each <td> of one entry row, in order."""
    kinds = []
    for attrs, body in re.findall(r"<td([^>]*)>(.*?)</td>", row_html, flags=re.S):
        if "log-time" in attrs:
            kinds.append("time")
        elif "sev-badge" in body:
            kinds.append("severity")
        elif "log-msg" in attrs:
            kinds.append("message")
        else:
            kinds.append(body.strip())
    return kinds


def test_viewer_column_order(client, space):
    seed(space, {"log": "the message", "severity": "success", "appname": "app1", "function": "fn1", "subfunction": "sub1"})
    fragment = _rows_fragment(client.get("/logs/pbsync/").content.decode())
    headers = re.findall(r"<th[^>]*>([A-Za-z]+)</th>", fragment)
    assert headers == ["Time", "Severity", "App", "Function", "Subfunction", "Message"]
    row = fragment[fragment.index('<tr class="log-row'):]
    row = row[:row.index("</tr>")]
    assert _row_cells(row) == ["time", "severity", "app1", "fn1", "sub1", "message"]
    message = row[row.index("log-msg"):]
    assert "fn1" not in message and "sub1" not in message and "the message" in message


def test_live_poller_rows_use_the_same_markup_and_order(client, space):
    seed(space, {"log": "first", "appname": "a", "function": "f", "subfunction": "s"})
    before = _rows_fragment(client.get("/logs/pbsync/").content.decode())
    seed(space, {"log": "second", "appname": "a", "function": "f", "subfunction": "s"})
    after = _rows_fragment(client.get("/logs/pbsync/").content.decode())
    rows = re.findall(r'<tr class="log-row[^"]*" data-entry="[^"]+">(.*?)</tr>', after, flags=re.S)
    assert len(rows) == 2 and "second" in rows[0]
    assert _row_cells(rows[0]) == _row_cells(rows[1]) == ["time", "severity", "a", "f", "s", "message"]
    assert re.sub(r'data-entry="[^"]+"', "", rows[1]) == re.sub(r'data-entry="[^"]+"', "", re.findall(
        r'<tr class="log-row[^"]*" data-entry="[^"]+">(.*?)</tr>', before, flags=re.S)[0])


def test_no_other_page_lists_entries_out_of_order(auth_client, space, mixed):
    for url in ("/", "/dashboard/", "/logs/setup/", "/logs/pbsync/edit/", "/system/logs/"):
        assert 'class="log-row' not in auth_client.get(url, follow=True).content.decode(), url


# -- web: live highlight (B-84) ---------------------------------------------------------


def _filter_form(html):
    return html[html.index('<form method="get" id="log-filters"'):html.index("</form>", html.index('id="log-filters"'))]


def test_highlight_input_sits_at_end_of_filter_row_detached_from_form(client, space, mixed):
    html = client.get("/logs/pbsync/").content.decode()
    row = html[html.index('id="log-filter-row"'):html.index("</form>", html.index('id="log-filter-row"'))]
    assert row.index('name="subfunction"') < row.index('name="date_to"') < row.index('name="limit"') < row.index('id="log-highlight"')
    assert 'class="d-flex align-items-center gap-2 ms-auto flex-nowrap" id="log-highlight"' in row
    assert "flex-xl-nowrap" in html[html.index('id="log-filter-row"') - 80:html.index('id="log-filter-row"')]
    field = re.search(r'<input type="text" id="log-hl-input"[^>]*>', row).group(0)
    assert 'form="log-hl-detached"' in field and "name=" not in field and 'placeholder="Highlight…"' in field
    assert "form-control-sm" in field and 'data-space="pbsync"' in field
    assert 'id="log-hl-detached"' not in html
    assert 'id="log-hl-clear"' in row and 'form="log-hl-detached"' in row[row.index('id="log-hl-clear"') - 120:]
    assert re.search(r'<span[^>]*id="log-hl-count"[^>]*hidden></span>', row)
    assert re.search(r'id="log-hl-clear"[^>]*hidden>', row)
    assert "bi-highlighter" in row


def test_highlight_term_is_echoed_escaped_and_carried(client, space, other_space, mixed):
    html = client.get("/logs/pbsync/", {"hl": '<b>"x"</b> & y'}).content.decode()
    field = re.search(r'<input type="text" id="log-hl-input"[^>]*>', html).group(0)
    assert 'value="&lt;b&gt;&quot;x&quot;&lt;/b&gt; &amp; y"' in field and "<b>" not in field
    carry = re.search(r'<input type="hidden" name="hl"[^>]*>', _filter_form(html)).group(0)
    assert 'value="&lt;b&gt;&quot;x&quot;&lt;/b&gt; &amp; y"' in carry and "disabled" not in carry
    switcher = _switcher(html)
    assert 'href="/logs/pbsync/?hl=%3Cb%3E%22x%22%3C%2Fb%3E+%26+y"' in switcher
    assert 'href="/logs/shkweb/?hl=%3Cb%3E%22x%22%3C%2Fb%3E+%26+y"' in switcher
    assert not re.search(r'id="log-hl-clear"[^>]*hidden>', html)


def test_no_highlight_means_no_carry_and_plain_switcher_links(client, space, other_space, mixed):
    html = client.get("/logs/pbsync/").content.decode()
    carry = re.search(r'<input type="hidden" name="hl"[^>]*>', _filter_form(html)).group(0)
    assert "disabled" in carry
    assert 'href="/logs/shkweb/"' in _switcher(html)


def test_highlight_does_not_filter_entries(client, space, mixed):
    plain = [e["id"] for e in client.get("/logs/pbsync/", {"q": ""}).context["entries"]]
    for term in ("offline", "zzz-no-match", "42"):
        response = client.get("/logs/pbsync/", {"q": "", "hl": term})
        assert [e["id"] for e in response.context["entries"]] == plain, term
        assert response.context["filters"]["q"] == "" and not response.context["filtered"]
        assert response.context["highlight"] == term
    assert len(plain) == 5


def test_highlight_is_not_remembered_as_a_filter_but_rides_along(client, space, mixed):
    client.get("/logs/pbsync/", {"severity": "error"})
    response = client.get("/logs/pbsync/", {"hl": "disk"})
    assert response.status_code == 302 and response.url == "/logs/pbsync/?severity=error&hl=disk"
    assert client.session["lablog_filters:logs:pbsync"] == {"severity": "error"}
    page = client.get(response.url)
    assert [e["log"] for e in page.context["entries"]] == ["checksum mismatch"]
    assert page.context["highlight"] == "disk"
    assert client.get("/logs/pbsync/", {"reset": "1", "hl": "disk"}).url == "/logs/pbsync/?hl=disk"


def test_highlight_markup_hooks_for_the_script(client, space):
    seed(space, "plain text", json.dumps({"k": "v"}))
    html = client.get("/logs/pbsync/").content.decode()
    assert '<span class="log-json-preview">{&quot;k&quot;:&quot;v&quot;}</span>' in html
    assert '<span class="log-text">plain text</span>' in html
    script = html[html.index("// Highlight:"):]
    for hook in ("[data-hl-target]", '".log-text, .log-json-preview, .log-json-pretty"', 'hlTarget === "message"',
                 "createTreeWalker", "splitText", "normalize()", "log-hl-hit", "lablog:live-updated", "replaceState",
                 "localStorage"):
        assert hook in script, hook
    assert "innerHTML" not in script and ".log-msg .log-text" not in script
    assert 'dispatchEvent(new CustomEvent("lablog:live-updated"' in html
    assert "mark.log-hl" in html


def _hl_targets(fragment):
    """For each entry row: [(column, data-hl-target value or None)] in COLUMN_ORDER."""
    rows = re.findall(r'<tr class="log-row.*?</tr>', fragment, flags=re.S)
    result = []
    for row in rows:
        cells = re.findall(r"<td([^>]*)>.*?</td>", row, flags=re.S)
        assert len(cells) == len(COLUMN_ORDER)
        result.append([
            (column, (re.search(r'data-hl-target="([^"]*)"', attrs) or [None, None])[1])
            for column, attrs in zip(COLUMN_ORDER, cells)
        ])
    return result


EXPECTED_HL_TARGETS = [
    ("time", None), ("severity", None), ("appname", None),
    ("function", "function"), ("subfunction", "subfunction"), ("message", "message"),
]


def test_row_columns_are_in_the_expected_order(client, space, mixed):
    row = re.search(r'<tr class="log-row.*?</tr>', client.get("/logs/pbsync/").content.decode(), flags=re.S).group(0)
    assert _row_cells(row)[:2] == ["time", "severity"] and _row_cells(row)[-1] == "message"


def test_highlight_targets_only_message_function_and_subfunction(client, space, mixed):
    seed(space, {"log": json.dumps({"k": "v"}), "appname": "app", "function": "fn", "subfunction": "sub"})
    rows = _hl_targets(_rows_fragment(client.get("/logs/pbsync/").content.decode()))
    assert len(rows) == 6 and all(row == EXPECTED_HL_TARGETS for row in rows)


def test_highlight_targets_survive_the_live_poll(client, space, mixed):
    url = "/logs/pbsync/?hl=verify"
    before = _rows_fragment(client.get(url).content.decode())
    seed(space, {"log": "new after poll", "appname": "pbs-backup", "function": "verify", "subfunction": "verify_chunks"})
    after = _rows_fragment(client.get(url).content.decode())
    assert after != before and "new after poll" in after
    rows = _hl_targets(after)
    assert len(rows) == 6 and all(row == EXPECTED_HL_TARGETS for row in rows)
    assert after.count('data-hl-target="') == 3 * 6
    assert "<mark" not in after


def test_truncated_tag_cells_keep_their_title_and_unhide_on_a_hit(client, space):
    long_name = "verify_chunks_" + "x" * 60
    seed(space, {"log": "m", "function": long_name, "subfunction": "sub"})
    html = client.get("/logs/pbsync/").content.decode()
    assert f'<td class="log-tag px-1" title="{long_name}" data-hl-target="function">{long_name}</td>' in html
    assert ".log-tag.log-hl-hit { white-space: normal; overflow: visible; overflow-wrap: anywhere; }" in html


def test_viewer_shows_tag_columns(client, space, mixed):
    html = client.get("/logs/pbsync/").content.decode()
    for col in ("appname", "function", "subfunction"):
        assert f'data-col="{col}"' in html
    assert 'title="verify_chunks" data-hl-target="subfunction">verify_chunks</td>' in html
    assert 'title="Zfs-Watch">Zfs-Watch</td>' in html
    assert "d-none d-lg-table-cell" not in html and "log-tags-inline" not in html


def test_viewer_always_shows_app_function_subfunction_columns(client, space):
    seed(space, {"log": "bare message"})
    html = client.get("/logs/pbsync/").content.decode()
    for col in ("appname", "function", "subfunction"):
        assert f'data-col="{col}"' in html
    row = html[html.index('<tr class="log-row'):]
    row = row[:row.index("</tr>")]
    assert row.count('class="log-tag') == 3 and "bare message" in row


def test_severity_buttons_are_spaced_not_grouped(client, space):
    html = client.get("/logs/pbsync/").content.decode()
    pills = html[html.index('id="severity-pills"') - 80:html.index('id="log-filter-row"')]
    assert 'class="d-flex flex-wrap gap-1" role="radiogroup"' in pills and "btn-group" not in pills


def test_clear_button_in_severity_row_for_logged_in_users(auth_client, client, space, fake_redis):
    seed(space, "a", "b")
    html = auth_client.get("/logs/pbsync/").content.decode()
    row = html[html.index('id="severity-row"'):html.index('id="log-filter-row"')]
    assert row.index('id="severity-pills"') < row.index('id="log-clear-button"')
    assert 'form="log-clear"' in row and "ms-auto" in row and "bi-trash3" in row
    form = html[html.index('id="log-clear"'):]
    form = form[:form.index("</form>")]
    assert 'action="/logs/pbsync/clear/"' in html and 'data-confirm="Clear every entry in PBS sync?' in html
    assert 'name="next" value="/logs/pbsync/"' in form and "csrfmiddlewaretoken" in form
    assert 'id="log-clear' not in client.get("/logs/pbsync/").content.decode()


def test_clear_from_viewer_returns_to_the_live_log(auth_client, space, fake_redis):
    seed(space, "a", "b")
    response = auth_client.post("/logs/pbsync/clear/", {"next": "/logs/pbsync/?severity=error"})
    assert response.url == "/logs/pbsync/?severity=error" and fake_redis.xlen("lablog:logs:pbsync") == 0
    seed(space, "c")
    assert auth_client.post("/logs/pbsync/clear/", {"next": "https://evil.example/"}).url == "/logs/pbsync/edit/"


def test_viewer_renders_json_messages(client, space):
    seed(space, "plain line one\nline two",
         json.dumps({"job": "<b>backup</b>", "ok": True, "n": 3, "items": [1, None]}),
         "[1, 2]", "{not json", '"just a string"')
    html = client.get("/logs/pbsync/").content.decode()
    rows = html[html.index('id="log-rows"'):]
    assert rows.count('<details class="log-json"') == 2
    assert "plain line one\nline two</span>" in rows and "{not json</span>" in rows
    assert "&quot;just a string&quot;</span>" in rows
    assert "<b>backup</b>" not in rows
    assert '<span class="json-key">&quot;job&quot;</span>' in rows
    assert '<span class="json-str">&quot;&lt;b&gt;backup&lt;/b&gt;&quot;</span>' in rows
    assert '<span class="json-lit">true</span>' in rows and '<span class="json-num">3</span>' in rows
    assert 'class="btn btn-sm btn-outline-light log-json-copy"' in rows
    assert '{&quot;job&quot;:&quot;&lt;b&gt;backup&lt;/b&gt;&quot;,&quot;ok&quot;:true' in rows


def test_json_preview_is_truncated(client, space):
    seed(space, json.dumps({"data": "x" * 500}))
    entry = client.get("/logs/pbsync/").context["entries"][0]
    assert len(entry["json"]["preview"]) == 160 and entry["json"]["preview"].endswith("…")
    assert json.loads(entry["json"]["pretty"]) == {"data": "x" * 500}


def test_log_message_urls_are_links(client, space):
    seed(
        space,
        "see https://example.com/docs, then http://files.example/a/b.",
        "not a link: javascript:alert(1) or www.example.com",
        json.dumps({"page": "https://example.com/job?x=1", "note": "<script>"}),
        json.dumps({"cut": "https://example.com/" + "x" * 400}),
    )
    page = client.get("/logs/pbsync/").content.decode()
    html = page[page.index('id="log-rows"'):page.index("</table>", page.index('id="log-rows"'))]
    assert '<a href="https://example.com/docs" target="_blank" rel="noopener noreferrer">https://example.com/docs</a>,' in html
    assert '<a href="http://files.example/a/b" target="_blank" rel="noopener noreferrer">http://files.example/a/b</a>.' in html
    assert "javascript:alert(1)" in html and 'href="javascript:' not in html
    assert "www.example.com" in html and 'href="http://www.example.com"' not in html and 'href="https://www.example.com"' not in html
    assert '<span class="json-str">&quot;<a href="https://example.com/job?x=1" target="_blank" rel="noopener noreferrer">https://example.com/job?x=1</a>&quot;</span>' in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    previews = re.findall(r'class="log-json-preview">(.*?)</span>', html)
    assert any('href="https://example.com/job?x=1"' in preview for preview in previews)
    assert all("<a " not in preview for preview in previews if preview.endswith("…"))


def test_log_message_drops_blank_lines(client, space):
    seed(space, "one\n\n \n\ntwo\r\n\r\nhttps://example.com/x\n")
    page = client.get("/logs/pbsync/").content.decode()
    span = page[page.index('class="log-text"'):page.index("</span>", page.index('class="log-text"'))]
    assert span == (
        'class="log-text">one\ntwo\n'
        '<a href="https://example.com/x" target="_blank" rel="noopener noreferrer">https://example.com/x</a>'
    )


def test_json_highlight_escapes_everything():
    from changelog.templatetags.lablog import json_highlight

    html = str(json_highlight('{\n  "<k>": "</pre><script>x</script>",\n  "n": -1.5e3\n}'))
    assert "<script>" not in html and "</pre>" not in html
    assert '<span class="json-key">&quot;&lt;k&gt;&quot;</span>' in html
    assert '<span class="json-num">-1.5e3</span>' in html


def test_viewer_filters(client, space, mixed):
    url = reverse("log_view", args=[space.slug])
    entries = lambda **params: [e["log"] for e in client.get(url, params).context["entries"]]  # noqa: E731
    assert entries(severity="error") == ["checksum mismatch"]
    assert entries(appname="zfs-watch") == ["datastore offline"]
    assert entries(function="verify", subfunction="verify_chunks") == ["checksum mismatch", "slow disk"]
    assert entries(q="42") == ["copied 42 chunks"]
    assert entries(limit="1") == ["datastore offline"]
    assert entries(date_from="2026-12-04") == ["datastore offline"]
    response = client.get(url, {"severity": "loud"})
    assert response.status_code == 200 and "severity" in response.context["filter_error"]


def _switcher(html):
    return html[html.index('id="log-switcher"'):html.index('id="log-filters"')]


def test_viewer_switcher_scoped_to_focus(client, space, other_space, mixed):
    switcher = _switcher(client.get(reverse("log_view", args=[space.slug])).content.decode())
    assert "pbsync" in switcher and "shkweb" in switcher and ">5<" in switcher
    assert "Homelab" in switcher
    client.post("/focus/homelab/")
    assert "shkweb" not in _switcher(client.get(reverse("log_view", args=[space.slug])).content.decode())


def _radios(html):
    group = html[html.index('id="severity-pills"'):html.index('id="log-filter-row"')]
    tags = re.findall(r'<input type="radio" class="btn-check" name="severity" value="([a-z]*)" id="sev-[a-z]+"([^>]*)>', group)
    return [(value, " checked" in rest) for value, rest in tags]


def test_severity_selector_is_a_radio_group_defaulting_to_all(client, space, mixed):
    html = client.get("/logs/pbsync/").content.decode()
    assert 'role="radiogroup"' in html and 'type="checkbox" class="btn-check"' not in html
    radios = _radios(html)
    assert [value for value, _ in radios] == ["", "debug", "info", "success", "warning", "error", "critical"]
    assert [value for value, checked in radios if checked] == [""]
    labels = re.findall(r'<label class="btn btn-sm sev-chip sev-chip-[a-z]+" for="sev-[a-z]+"[^>]*>([a-z]+)</label>', html)
    assert labels == ["all", "debug", "info", "success", "warning", "error", "critical"]


def test_today_pill_filters_the_current_day_and_is_remembered(client, space, mixed, monkeypatch):
    from datetime import date

    monkeypatch.setattr("changelog.log_views.timezone.localdate", lambda: date(2026, 12, 4))
    response = client.get("/logs/pbsync/", {"span": "today"})
    assert [entry["log"] for entry in response.context["entries"]] == ["datastore offline"]
    assert response.context["day"] == "today" and response.context["filtered"]
    html = response.content.decode()
    row = html[html.index('id="severity-row"'):html.index('id="log-filter-row"')]
    assert row.index('id="severity-pills"') < row.index('id="day-pills"')
    pills = row[row.index('id="day-pills"') - 90:]
    assert 'class="d-flex gap-1 ms-3" role="radiogroup"' in pills and 'name="span" value="today"' in pills
    assert 'id="span-today"' in pills and " checked" in pills[pills.index('id="span-today"'):pills.index('id="span-today"') + 180]
    remembered = client.get("/logs/pbsync/")
    assert remembered.status_code == 302 and remembered.url == "/logs/pbsync/?span=today"
    assert client.session["lablog_filters:logs:pbsync"] == {"span": "today"}
    assert [entry["log"] for entry in client.get(remembered.url).context["entries"]] == ["datastore offline"]
    ranged = client.get("/logs/pbsync/", {"span": "today", "date_from": "2026-12-03", "date_to": "2026-12-03"})
    assert ranged.context["day"] == ""
    assert [entry["log"] for entry in ranged.context["entries"]] == ["checksum mismatch", "slow disk"]
    assert client.get("/logs/pbsync/", {"reset": "1"}).url == "/logs/pbsync/"


def test_selecting_one_severity_filters_to_it_alone(client, space, mixed):
    response = client.get("/logs/pbsync/", {"severity": "warning", "appname": "pbs-backup"})
    assert [e["log"] for e in response.context["entries"]] == ["slow disk"]
    assert [value for value, checked in _radios(response.content.decode()) if checked] == ["warning"]
    all_response = client.get("/logs/pbsync/", {"severity": ""})
    assert len(all_response.context["entries"]) == 5
    assert [value for value, checked in _radios(all_response.content.decode()) if checked] == [""]


def test_viewer_rejects_several_severities(client, space, mixed):
    response = client.get("/logs/pbsync/", {"severity": "error,warning"})
    assert response.status_code == 200 and "severity" in response.context["filter_error"]
    assert response.context["entries"] == [] and response.context["filters"]["severity"] == ""
    assert 'id="filter-error"' in response.content.decode()


def test_live_poll_refetch_keeps_the_single_severity(client, space, mixed):
    url = "/logs/pbsync/?severity=error"
    html = client.get(url).content.decode()
    assert 'data-keys="logs:pbsync"' in html
    seed(space, {"log": "new failure", "severity": "error"}, {"log": "new info", "severity": "info"})
    stamp = client.get("/live/stamp/", {"keys": "logs:pbsync"}).json()["stamp"]
    assert stamp and f'data-stamp="{stamp}"' not in html
    rows = _rows_fragment(client.get(url).content.decode())
    assert "new failure" in rows and "new info" not in rows and "checksum mismatch" in rows


def test_viewer_when_redis_down(client, space, redis_down):
    response = client.get(reverse("log_view", args=[space.slug]))
    assert response.status_code == 200
    assert "unreachable" in response.content.decode()


def test_focus_switch_away_from_log_space(client, space, shakedown):
    assert client.post(f"/focus/{shakedown.slug}/", {"next": "/logs/pbsync/"})["Location"] == "/logs/setup/"
    assert client.post("/focus/homelab/", {"next": "/logs/pbsync/"})["Location"] == "/logs/pbsync/"


# -- web: setup -----------------------------------------------------------------------


LOGIN_ONLY_GET = ["/logs/setup/", "/logs/pbsync/edit/", "/system/logs/"]
LOGIN_ONLY_POST = [
    "/logs/pbsync/toggle/", "/logs/pbsync/clear/", "/logs/pbsync/trim/",
    "/logs/pbsync/delete/", "/logs/pbsync/drop/", "/system/logs/trim/",
]


def test_setup_pages_need_login(client, space):
    for url in LOGIN_ONLY_GET + LOGIN_ONLY_POST:
        response = client.post(url) if url in LOGIN_ONLY_POST else client.get(url)
        assert response.status_code == 302 and response.url.startswith(reverse("login")), url
    assert LogSpace.objects.filter(pk=space.pk, is_active=True).exists()


def test_create_shows_plain_webhook_examples(auth_client, homelab, fake_redis):
    response = auth_client.post(
        "/logs/setup/", {"project": homelab.pk, "name": "ZFS watch", "slug": "", "default_appname": "zfs-watch", "is_active": "on"}
    )
    space = LogSpace.objects.get(name="ZFS watch")
    slug = space.slug
    assert SIX.match(slug) and response.url == "/logs/setup/"
    listing = auth_client.get(response.url).content.decode()
    assert f"Created log space ZFS watch (slug {slug})." in listing
    assert f'href="/logs/{slug}/edit/" title="Setup &amp; examples"' in listing
    html = auth_client.get(f"/logs/{slug}/edit/").content.decode()
    assert f"http://testserver/hooks/logs/{slug}/" in html
    examples = html[html.index('id="example-'):]
    assert examples.count(f"/hooks/logs/{slug}/") == 5
    assert "LabLogger" in examples and "/batch/" in examples
    for text in ("curl -sS -X POST", "Content-Type: application/json", "import requests", "urllib.request",
                 "&quot;subfunction&quot;", "zfs-watch", "verify_chunks", "run_backup", "&quot;date&quot;",
                 "&quot;severity&quot;", "Python · urllib"):
        assert text in html, text
    for gone in ("Authorization", "X-Log-Token", "LABLOG_LOG_TOKEN", "LABLOG_TOKEN", "llt_", "Rotate token",
                 "token-reveal", "Ingest token"):
        assert gone not in html, gone
    assert ingest(Client(), slug, {"log": "works"}).status_code == 201


def test_examples_have_no_auth():
    snippets = logs.examples("http://lab/hooks/logs/abc123/", appname="cron")
    assert [s["key"] for s in snippets] == ["curl", "requests", "urllib", "curl-batch", "python-batch", "client"]
    for snippet in snippets:
        assert "abc123" in snippet["code"] and "cron" in snippet["code"]
        if snippet["key"] != "client":
            assert "http://lab/hooks/logs/abc123/" in snippet["code"]
        assert "Authorization" not in snippet["code"] and "TOKEN" not in snippet["code"]
    assert "-H 'Content-Type: application/json'" in snippets[0]["code"]


def test_create_with_custom_slug(auth_client, homelab):
    response = auth_client.post("/logs/setup/", {"project": homelab.pk, "name": "Cron", "slug": " Cron01 ", "is_active": "on"})
    assert response.url == "/logs/setup/"
    assert LogSpace.objects.get(name="Cron").slug == "cron01"


@pytest.mark.parametrize("slug", ["setup", "new", "pbsync", "abc", "abcdefg", "ab-cd1", "abc_de"])
def test_create_rejects_bad_and_duplicate_slugs(auth_client, space, homelab, slug):
    response = auth_client.post("/logs/setup/", {"project": homelab.pk, "name": "X", "slug": slug, "is_active": "on"})
    assert response.status_code == 200 and response.context["form"].errors["slug"], slug
    assert LogSpace.objects.count() == 1


def test_manage_page_has_add_modal_and_full_width_list(auth_client, space):
    html = auth_client.get("/logs/setup/").content.decode()
    content = html[html.index("<main"):html.index("<footer")]
    assert 'data-bs-toggle="modal" data-bs-target="#add-log-space"' in content and "Add Log Space" in content
    modal = content[content.index('class="modal fade" id="add-log-space"'):]
    assert "data-open-on-load" not in modal[:modal.index(">")]
    assert 'name="slug"' in modal and 'name="name"' in modal and 'name="project"' in modal
    assert 'name="slug"' not in content[:content.index('id="add-log-space"')]
    assert 'class="col-lg-8"' not in content and 'class="col-lg-4"' not in content
    assert content.index('id="log-space-list"') < content.index('id="add-log-space"')
    row = content[content.index("<code>pbsync</code>"):]
    row = row[:row.index("</tr>")]
    assert 'href="/logs/pbsync/edit/" title="Setup &amp; examples"' in row and "/logs/pbsync/toggle/" in row
    assert 'href="/logs/pbsync/"' in content


def test_invalid_create_reopens_modal_with_errors(auth_client, space, homelab):
    response = auth_client.post("/logs/setup/", {"project": homelab.pk, "name": "", "slug": "abc"})
    assert response.status_code == 200
    html = response.content.decode()
    modal = html[html.index('class="modal fade" id="add-log-space"'):]
    assert "data-open-on-load" in modal[:modal.index(">")] and 'id="add-log-space-errors"' in modal
    assert "Use exactly 6 lowercase letters or digits" in modal and "This field is required." in modal
    assert 'value="abc"' in modal
    assert not list(response.context["messages"])
    assert LogSpace.objects.count() == 1


def test_create_form_offers_six_char_slug(auth_client, db):
    html = auth_client.get("/logs/setup/").content.decode()
    field = re.search(r'<input[^>]*name="slug"[^>]*>', html).group(0)
    assert 'maxlength="6"' in field and 'pattern="[a-z0-9]{6}"' in field
    assert "disabled" not in field and "readonly" not in field


def test_edit_page_shows_slug_read_only_with_copy(auth_client, space):
    html = auth_client.get("/logs/pbsync/edit/").content.decode()
    block = html[html.index('id="slug-field"'):]
    field = re.search(r'<input[^>]*name="slug"[^>]*>', block).group(0)
    assert 'value="pbsync"' in field and "disabled" in field and "readonly" in field
    assert 'data-copy-text="pbsync"' in block[:block.index("</div>\n            <div class=\"form-text\">")]
    assert "slug <code" in html and "lablog:logs:pbsync" not in html


def test_slug_shown_on_switcher_setup_list_and_examples(auth_client, space, other_space):
    viewer = auth_client.get("/logs/pbsync/").content.decode()
    switcher = _switcher(viewer)
    assert 'data-slug>pbsync</span>' in switcher and "data-slug>shkweb</span>" in switcher
    header = viewer[viewer.index('id="log-header"'):viewer.index('id="log-switcher"')]
    assert '<span class="input-group-text font-monospace py-0">pbsync</span>' in header
    setup = auth_client.get("/logs/setup/").content.decode()
    assert "<code>pbsync</code>" in setup and "<code>shkweb</code>" in setup
    edit = auth_client.get("/logs/pbsync/edit/").content.decode()
    assert edit.count("http://testserver/hooks/logs/pbsync/") >= 4


def test_edit_keeps_slug(auth_client, space, shakedown):
    response = auth_client.post(
        "/logs/pbsync/edit/", {"project": shakedown.pk, "name": "Renamed", "slug": "hijack", "description": "d"}
    )
    assert response.status_code == 302
    space.refresh_from_db()
    assert (space.name, space.slug, space.project, space.is_active) == ("Renamed", "pbsync", shakedown, False)


def test_rotate_token_route_is_gone(auth_client, space):
    assert auth_client.post("/logs/pbsync/rotate-token/").status_code == 404
    assert not hasattr(space, "rotate_ingest_token") and not hasattr(space, "ingest_token_hash")


def test_toggle_clear_trim_delete(auth_client, space, fake_redis):
    auth_client.post("/logs/pbsync/toggle/", {"next": "https://evil.example/"})
    space.refresh_from_db()
    assert not space.is_active

    LogRetentionSetting(auto_trim_enabled=False).save()
    add_at(fake_redis, space.slug, timezone.now() - timedelta(days=400), "ancient")
    seed(space, "a", "b")
    response = auth_client.post("/logs/pbsync/trim/", follow=True)
    assert "removed 1 expired entry" in response.content.decode()
    response = auth_client.post("/logs/pbsync/clear/", follow=True)
    assert "removed 2 entries" in response.content.decode() and fake_redis.xlen("lablog:logs:pbsync") == 0

    seed(space, "c")
    assert auth_client.post("/logs/pbsync/delete/").url == "/logs/setup/"
    assert not LogSpace.objects.exists() and not fake_redis.exists("lablog:logs:pbsync")


def test_setup_row_has_edit_and_description_before_the_other_actions(auth_client, space, settings, tmp_path):
    settings.BS_ICONS_CACHE = str(tmp_path)
    html = auth_client.get("/logs/setup/").content.decode()
    start = html.index('data-bs-target="#edit-log-pbsync"')
    row = html[start:html.index("</tr>", start)]
    assert 'data-bs-target="#describe-log-pbsync"' in row
    edit = html[html.index('aria-label="Edit PBS sync"') - 180:html.index('aria-label="Edit PBS sync"')]
    describe = html[html.index('aria-label="Description of PBS sync"') - 200:html.index('aria-label="Description of PBS sync"')]
    assert "icon-bare text-warning" in edit and "btn-outline" not in edit
    assert "icon-bare text-success" in describe and "btn-outline" not in describe
    assert "btn-outline" not in row
    name_cell = html[html.index('href="/logs/pbsync/"'):html.index("</td>", html.index('href="/logs/pbsync/"'))]
    assert name_cell.index("PBS sync") < name_cell.index(space.ref)
    assert row.index("mdi-pencil-outline") < row.index("mdi-eye-outline") < row.index("mdi-code-tags") < row.index("mdi-pause-circle-outline") < row.index("mdi-delete-outline")
    assert 'aria-label="Delete PBS sync"' in row and "disabled" not in row[row.index("mdi-delete-outline") - 180:row.index("mdi-delete-outline")]
    space.is_active = False
    space.save(update_fields=["is_active"])
    disabled = auth_client.get("/logs/setup/").content.decode()
    toggle = disabled[disabled.index('aria-label="Enable PBS sync"') - 160:disabled.index('aria-label="Enable PBS sync"')]
    assert "icon-bare text-success" in toggle and "mdi-play-circle-outline" in disabled and "btn-outline" not in toggle
    cached = {path.name for path in tmp_path.iterdir()}
    assert any(name.startswith("pencil-outline_") for name in cached)
    assert any(name.startswith("eye-outline_") for name in cached)
    assert any(name.startswith("code-tags_") for name in cached)
    assert any(name.startswith("pause-circle-outline_") for name in cached)
    assert any(name.startswith("play-circle-outline_") for name in cached)
    assert any(name.startswith("delete-outline_") for name in cached)


def test_setup_delete_is_only_enabled_when_the_log_is_empty(auth_client, space, fake_redis):
    seed(space, "still here")
    html = auth_client.get("/logs/setup/").content.decode()
    button = html[html.index('aria-label="Delete PBS sync unavailable"') - 220:html.index('aria-label="Delete PBS sync unavailable"')]
    assert "disabled" in button and "empty_only" not in button
    refused = auth_client.post("/logs/pbsync/delete/", {"empty_only": "1"}, follow=True)
    assert "still has entries" in refused.content.decode()
    assert LogSpace.objects.filter(slug="pbsync").exists() and fake_redis.xlen("lablog:logs:pbsync") == 1
    fake_redis.delete("lablog:logs:pbsync")
    gone = auth_client.post("/logs/pbsync/delete/", {"empty_only": "1"})
    assert gone.url == "/logs/setup/" and not LogSpace.objects.filter(slug="pbsync").exists()


def test_setup_edit_modal_saves_and_keeps_the_slug(auth_client, space, shakedown):
    response = auth_client.post("/logs/setup/", {
        "edit_slug": "pbsync", "project": shakedown.pk, "name": "Renamed",
        "default_appname": "pb", "description": "from the modal", "is_active": "on",
    })
    assert response.status_code == 302 and response.url == "/logs/setup/"
    space.refresh_from_db()
    assert (space.name, space.slug, space.project, space.description, space.is_active) == (
        "Renamed", "pbsync", shakedown, "from the modal", True,
    )


def test_setup_edit_modal_stays_open_when_the_name_is_missing(auth_client, space):
    response = auth_client.post("/logs/setup/", {
        "edit_slug": "pbsync", "project": space.project_id, "name": "", "default_appname": "pb",
    })
    assert response.status_code == 200
    html = response.content.decode()
    modal = html[html.index('id="edit-log-pbsync"'):html.index('id="describe-log-pbsync"')]
    assert "data-open-on-load" in modal and "Could not save that log space" in modal
    space.refresh_from_db()
    assert space.name == "PBS sync"


def test_setup_description_modal_saves_only_the_description(auth_client, space):
    response = auth_client.post("/logs/setup/", {"describe_slug": "pbsync", "description": "Watch the backups"})
    assert response.status_code == 302 and response.url == "/logs/setup/"
    space.refresh_from_db()
    assert space.description == "Watch the backups" and space.name == "PBS sync"
    shown = auth_client.get("/logs/setup/").content.decode()
    area = shown[shown.index('id="describe-pbsync"'):shown.index("</textarea>", shown.index('id="describe-pbsync"'))]
    assert "Watch the backups" in area


def test_setup_list_shows_counts(auth_client, space, mixed):
    html = auth_client.get("/logs/setup/").content.decode()
    assert "pbsync" in html and ">5<" in html


def test_setup_list_shows_severity_counts_highest_first(auth_client, space, other_space, mixed, fake_redis):
    fake_redis.xadd(logs.stream_key(space.slug), {"log": "no severity stored"})
    html = auth_client.get("/logs/setup/").content.decode()
    row = html[html.index('data-severities="pbsync"'):html.index("</tr>", html.index('data-severities="pbsync"'))]
    assert re.findall(r"sev-count-([a-z]+)", row) == ["critical", "error", "warning", "info", "debug"]
    assert row.count(">1<") == 4 and ">2<" in row
    assert "sev-badge" not in row
    empty = html[html.index('data-severities="shkweb"'):html.index("</tr>", html.index('data-severities="shkweb"'))]
    assert "sev-count" not in empty and ">—<" in empty


def _setup_names(html):
    table = html[html.index("<tbody>"):html.index("</tbody>")]
    return re.findall(r'href="/logs/([a-z0-9]+)/"[^>]*>([^<]+)</a>', table)


def test_setup_sort_is_persistent_and_flips(auth_client, space, other_space, mixed):
    other_space.is_active = False
    other_space.save(update_fields=["is_active"])
    chosen = auth_client.get("/logs/setup/?sort=name")
    assert chosen.status_code == 200
    assert auth_client.get("/logs/setup/").url == "/logs/setup/?sort=name"
    html = chosen.content.decode()
    assert _setup_names(html) == [("pbsync", "PBS sync"), ("shkweb", "Shakedown web")]
    assert 'href="?sort=-name"' in html and 'aria-sort="ascending"' in html
    flipped = auth_client.get("/logs/setup/?sort=-name").content.decode()
    assert _setup_names(flipped) == [("shkweb", "Shakedown web"), ("pbsync", "PBS sync")]
    assert 'href="?sort=name"' in flipped and 'aria-sort="descending"' in flipped
    by_entries = auth_client.get("/logs/setup/?sort=entries").content.decode()
    assert [slug for slug, _name in _setup_names(by_entries)] == ["shkweb", "pbsync"]
    by_count = auth_client.get("/logs/setup/?sort=-entries").content.decode()
    assert [slug for slug, _name in _setup_names(by_count)] == ["pbsync", "shkweb"]
    by_status = auth_client.get("/logs/setup/?sort=status").content.decode()
    assert [slug for slug, _name in _setup_names(by_status)] == ["pbsync", "shkweb"]
    projects = auth_client.get("/logs/setup/?sort=project").content.decode()
    table = projects[projects.index("<tbody>"):projects.index("</tbody>")]
    names = [space.project.name, other_space.project.name]
    assert table.index(min(names)) < table.index(max(names))
    assert auth_client.get("/logs/setup/?sort=nope").url == "/logs/setup/"


def test_setup_severity_counts_are_unknown_when_redis_is_down(auth_client, space, redis_down):
    cell = auth_client.get("/logs/setup/").content.decode()
    cell = cell[cell.index('data-severities="pbsync"'):cell.index("</tr>", cell.index('data-severities="pbsync"'))]
    assert "sev-count" not in cell and ">?</span>" in cell
    assert 'aria-label="Delete PBS sync unavailable"' in cell and "empty_only" not in cell


def test_project_delete_mentions_log_spaces(auth_client, space, homelab):
    homelab.changes.all().delete()
    homelab.briefs.all().delete()
    response = auth_client.post(reverse("project_delete", args=[homelab.slug]), follow=True)
    assert "log spaces" in response.content.decode()


# -- web: log rotation ----------------------------------------------------------------


def test_rotation_page_saves_settings(auth_client, space):
    assert auth_client.get("/system/logs/").status_code == 200
    response = auth_client.post("/system/logs/", {"retention_value": "2", "retention_unit": "weeks"})
    assert response.status_code == 302
    setting = LogRetentionSetting.load()
    assert (setting.retention_value, setting.retention_unit, setting.auto_trim_enabled) == (2, "weeks", False)
    bad = auth_client.post("/system/logs/", {"retention_value": "0", "retention_unit": "days", "auto_trim_enabled": "on"})
    assert bad.status_code == 200 and bad.context["form"].errors["retention_value"]


def test_rotation_trim_all_reports_counts(auth_client, space, other_space, fake_redis):
    now = timezone.now()
    add_at(fake_redis, space.slug, now - timedelta(days=60), "old")
    add_at(fake_redis, space.slug, now - timedelta(days=50), "old")
    add_at(fake_redis, space.slug, now - timedelta(days=1), "new")
    response = auth_client.post("/system/logs/trim/", follow=True)
    html = response.content.decode()
    assert "removed 2 expired entries" in html
    rows = {row["space"].slug: row for row in response.context["rows"]}
    assert rows["pbsync"]["length"] == 1 and rows["pbsync"]["trimmed"] == 2
    assert rows["shkweb"]["length"] == 0 and rows["shkweb"]["trimmed"] == 0


def test_rotation_streams_sort_and_remember(auth_client, space, other_space, fake_redis):
    now = timezone.now()
    add_at(fake_redis, space.slug, now - timedelta(days=3), "older")
    add_at(fake_redis, space.slug, now - timedelta(days=2), "newer")
    add_at(fake_redis, other_space.slug, now - timedelta(days=1), "only")
    names = lambda sort: [row["space"].name for row in auth_client.get("/system/logs/", {"sort": sort}).context["rows"]]
    assert names("space") == ["PBS sync", "Shakedown web"]
    assert names("-entries")[0] == "PBS sync"
    assert names("oldest")[0] == "PBS sync"
    page = auth_client.get("/system/logs/", {"sort": "project"}).content.decode()
    assert "mdi-sort-ascending" in page and "sort-head" in page and "col-lg-8" not in page
    assert page.index("Retention") < page.index('id="stream-sizes"')
    assert "mdi-information-outline" in page and 'id="retention-explainer"' in page
    assert "Trim entries older than the retention period as new ones arrive." in page
    assert "Automatic trims run at most once a minute per stream." in page
    assert auth_client.get("/system/logs/").status_code == 302
    remembered = auth_client.get("/system/logs/", follow=True)
    assert remembered.redirect_chain[-1][0].endswith("sort=project")
    assert auth_client.get("/system/logs/", {"sort": "nope"}).url == "/system/logs/"


def test_rotation_page_when_redis_down(auth_client, space, redis_down):
    response = auth_client.get("/system/logs/")
    assert response.status_code == 200 and "unreachable" in response.content.decode()
    response = auth_client.post("/system/logs/trim/", follow=True)
    assert "unreachable" in response.content.decode()


# -- resolution -----------------------------------------------------------------------


def _by_log(slug):
    return {entry["log"]: entry for entry in logs.read_logs(slug, limit=50)["entries"]}


def test_success_resolves_the_same_key_and_leaves_the_failure_in_the_stream(space):
    logs.append_log(space, {"log": "failed", "severity": "error", "key": "Job:A"})
    ok = logs.append_log(space, {"log": "ok", "severity": "success", "key": "job:a"})
    failure = _by_log(space.slug)["failed"]
    assert failure["resolved"] is True and failure["resolved_by"] == "auto" and failure["resolved_by_id"] == ok["id"]
    assert failure["key"] == "job:a" and failure["severity"] == "error"
    assert logs.open_failure_counts([space.slug])[space.slug] == 0


def test_a_different_key_does_not_resolve(space):
    logs.append_log(space, {"log": "failed", "severity": "warning", "key": "job:a"})
    logs.append_log(space, {"log": "other", "severity": "success", "key": "job:b"})
    assert _by_log(space.slug)["failed"]["resolved"] is False
    assert logs.open_failure_counts([space.slug])[space.slug] == 1


def test_info_does_not_resolve_unless_asked(space):
    logs.append_log(space, {"log": "failed", "severity": "critical", "key": "job:a"})
    logs.append_log(space, {"log": "started", "severity": "info", "key": "job:a"})
    assert _by_log(space.slug)["failed"]["resolved"] is False
    logs.append_log(space, {"log": "recovered", "severity": "info", "key": "job:a", "resolves": True})
    assert _by_log(space.slug)["failed"]["resolved"] is True


def test_resolves_false_on_success_leaves_the_failure_open(space):
    logs.append_log(space, {"log": "failed", "severity": "error", "key": "job:a"})
    logs.append_log(space, {"log": "step", "severity": "success", "key": "job:a", "resolves": False})
    assert _by_log(space.slug)["failed"]["resolved"] is False


def test_batch_resolves_in_order(client, space):
    first = ingest(client, space.slug, [
        {"log": "failed", "severity": "error", "key": "job:a"},
        {"log": "ok", "severity": "success", "key": "job:a"},
    ], path=f"/hooks/logs/{space.slug}/batch/")
    assert first.status_code == 201 and _by_log(space.slug)["failed"]["resolved"] is True
    logs.clear_log_space(space.slug)
    second = ingest(client, space.slug, [
        {"log": "ok", "severity": "success", "key": "job:a"},
        {"log": "failed", "severity": "error", "key": "job:a"},
    ], path=f"/hooks/logs/{space.slug}/batch/")
    assert second.status_code == 201 and _by_log(space.slug)["failed"]["resolved"] is False


def test_keyless_entries_are_unchanged_and_not_open_failures(space):
    logs.append_log(space, {"log": "plain", "severity": "error"})
    logs.append_log(space, {"log": "fine", "severity": "success"})
    rows = _by_log(space.slug)
    assert rows["plain"]["key"] == "" and rows["plain"]["resolved"] is False
    assert logs.open_failure_counts([space.slug])[space.slug] == 0
    assert [entry["log"] for entry in logs.read_logs(space.slug, unresolved="1")["entries"]] == ["fine", "plain"]


def test_unresolved_filter_hides_resolved_failures_only(client, space):
    logs.append_log(space, {"log": "failed", "severity": "error", "key": "job:a"})
    logs.append_log(space, {"log": "note", "severity": "info"})
    logs.append_log(space, {"log": "ok", "severity": "success", "key": "job:a"})
    assert [entry["log"] for entry in logs.read_logs(space.slug, unresolved="1")["entries"]] == ["ok", "note"]
    page = client.get(f"/logs/{space.slug}/", {"unresolved": "1"})
    body = page.content.decode()
    assert "failed" not in body and "note" in body and 'id="unresolved-only"' in body


def test_manual_resolve_and_unresolve_web_api_and_mcp(auth_client, api, mcp, space):
    failure = logs.append_log(space, {"log": "failed", "severity": "error", "key": "job:a"})
    before = logs.stream_stamp(space.slug)
    page = auth_client.post(f"/logs/{space.slug}/resolve/", {"entry": failure["id"], "next": f"/logs/{space.slug}/"}, follow=True)
    assert page.status_code == 200 and "resolved manually" in page.content.decode()
    resolved_stamp = logs.stream_stamp(space.slug)
    assert resolved_stamp != before
    again = api.post(f"/api/v1/log-spaces/{space.slug}/entries/{failure['id']}/resolve/")
    assert again.status_code == 200 and again.json()["entry"]["resolved_by"] == "manual"
    assert logs.stream_stamp(space.slug) == resolved_stamp
    opened = api.post(f"/api/v1/log-spaces/{space.slug}/entries/{failure['id']}/unresolve/")
    assert opened.status_code == 200 and opened.json()["entry"]["resolved"] is False
    assert logs.open_failure_counts([space.slug])[space.slug] == 1
    closed = tool_data(mcp.call("resolve_log", space=space.slug, entry=failure["id"]))
    assert closed["entry"]["resolved"] is True
    assert tool_data(mcp.call("unresolve_log", space=space.slug, entry=failure["id"]))["entry"]["resolved"] is False
    assert "No log entry" in tool_error_text(mcp.call("resolve_log", space=space.slug, entry="1-0"))


def test_open_failure_count_on_the_space(api, space):
    assert api.get(f"/api/v1/log-spaces/{space.slug}/").json()["open_failure_count"] == 0
    logs.append_log(space, {"log": "failed", "severity": "error", "key": "job:a"})
    logs.append_log(space, {"log": "loose", "severity": "error"})
    assert api.get(f"/api/v1/log-spaces/{space.slug}/").json()["open_failure_count"] == 1
    logs.append_log(space, {"log": "ok", "severity": "success", "key": "job:a"})
    assert api.get(f"/api/v1/log-spaces/{space.slug}/").json()["open_failure_count"] == 0


def test_trim_drop_and_clear_drop_resolution_state(space, fake_redis):
    LogRetentionSetting(retention_value=1, retention_unit="days", auto_trim_enabled=False).save()
    ms = int((timezone.now() - timedelta(days=5)).timestamp() * 1000)
    aged = f"{ms}-0"
    fake_redis.xadd(logs.stream_key(space.slug), {"log": "aged", "severity": "error", "key": "job:old"}, id=aged)
    fake_redis.sadd(logs.open_keys_key(space.slug), "job:old")
    fake_redis.sadd(logs.open_key(space.slug, "job:old"), aged)
    fake_redis.hset(logs.resolved_key(space.slug), aged, "1-0|1|auto")
    fresh = logs.append_log(space, {"log": "fresh", "severity": "error", "key": "job:a"})
    assert logs.trim_log_space(space.slug) >= 1
    assert aged not in (fake_redis.hgetall(logs.resolved_key(space.slug)) or {})
    assert "job:old" not in fake_redis.smembers(logs.open_keys_key(space.slug))
    assert not fake_redis.exists(logs.open_key(space.slug, "job:old"))
    logs.delete_entry(space.slug, fresh["id"])
    assert "job:a" not in fake_redis.smembers(logs.open_keys_key(space.slug))
    assert logs.open_failure_counts([space.slug])[space.slug] == 0
    logs.append_log(space, {"log": "again", "severity": "error", "key": "job:a"})
    logs.clear_log_space(space.slug)
    assert not fake_redis.exists(logs.stream_key(space.slug))
    assert not fake_redis.exists(logs.resolved_key(space.slug))
    assert not fake_redis.exists(logs.open_keys_key(space.slug))
    assert not fake_redis.exists(logs.open_key(space.slug, "job:a"))


def test_bad_key_is_rejected(space):
    with pytest.raises(logs.LogValidationError):
        logs.append_log(space, {"log": "x", "key": "has space"})


# -- REST API -------------------------------------------------------------------------


def test_api_requires_auth(client, space):
    assert client.get("/api/v1/log-spaces/").status_code == 401
    assert client.get("/api/v1/log-spaces/pbsync/entries/").status_code == 401


def test_api_list_and_retrieve(api, space, other_space, mixed):
    body = api.get("/api/v1/log-spaces/").json()
    assert body["count"] == 2
    row = next(r for r in body["results"] if r["slug"] == "pbsync")
    assert row["entry_count"] == 5 and row["ref"] == space.ref and row["project"] == "homelab"
    assert row["stream_key"] == "lablog:logs:pbsync" and row["ingest_url"] == "http://testserver/hooks/logs/pbsync/"
    assert not any("token" in key for key in row)
    assert [r["slug"] for r in api.get("/api/v1/log-spaces/", {"project": "shakedown-online"}).json()["results"]] == ["shkweb"]
    for key in ("pbsync", space.ref, str(space.pk)):
        assert api.get(f"/api/v1/log-spaces/{key}/").json()["slug"] == "pbsync"
    assert api.get("/api/v1/log-spaces/nope/").status_code == 404


def test_api_create_returns_slug_and_webhook(api, client, homelab):
    response = api.post("/api/v1/log-spaces/", {"project": homelab.ref, "name": "Cron jobs"})
    assert response.status_code == 201
    body = response.json()
    slug = body["slug"]
    assert SIX.match(slug) and body["ingest_url"] == f"http://testserver/hooks/logs/{slug}/"
    assert not any("token" in key for key in body)
    assert ingest(client, slug, {"log": "x"}).status_code == 201
    blank = api.post("/api/v1/log-spaces/", {"project": "homelab", "name": "Blank", "slug": ""}).json()
    assert SIX.match(blank["slug"]) and blank["slug"] != slug


@pytest.mark.parametrize("slug", ["pbsync", "setup", "abc", "abcdefg", "ab-cd1", "abc_de"])
def test_api_create_rejects_bad_slugs(api, space, slug):
    response = api.post("/api/v1/log-spaces/", {"project": "homelab", "name": "x", "slug": slug})
    assert response.status_code == 400 and "slug" in response.json(), slug
    assert LogSpace.objects.count() == 1


def test_api_create_validation(api, space):
    assert api.post("/api/v1/log-spaces/", {"project": "nope", "name": "x"}).status_code == 400


def test_api_create_custom_slug(api):
    body = api.post("/api/v1/log-spaces/", {"project": "homelab", "name": "x", "slug": "CRON01"}).json()
    assert body["slug"] == "cron01" and body["stream_key"] == "lablog:logs:cron01"


# -- default app name (test-app) ------------------------------------------------------


def test_add_modal_prefills_default_app_name(auth_client, db):
    html = auth_client.get("/logs/setup/").content.decode()
    modal = html[html.index('id="add-log-space"'):]
    field = re.search(r'<input[^>]*name="default_appname"[^>]*>', modal).group(0)
    assert 'value="test-app"' in field
    assert "Default app name" in modal


@pytest.mark.parametrize(("posted", "saved"), [("", "test-app"), ("   ", "test-app"), ("zfs-watch", "zfs-watch")])
def test_create_default_app_name(auth_client, homelab, posted, saved):
    response = auth_client.post(
        "/logs/setup/", {"project": homelab.pk, "name": "ZFS watch", "slug": "", "default_appname": posted, "is_active": "on"}
    )
    assert response.status_code == 302
    space = LogSpace.objects.get(name="ZFS watch")
    assert space.default_appname == saved
    examples = {e["key"]: e["code"] for e in auth_client.get(f"/logs/{space.slug}/edit/").context["examples"]}
    assert f'"appname": "{saved}"' in examples["curl"]
    assert all(f'appname="{saved}"' in examples[key] for key in ("requests", "urllib"))


@pytest.mark.parametrize("extra", [{}, {"default_appname": ""}, {"default_appname": "  "}])
def test_api_create_defaults_app_name(api, extra):
    body = api.post("/api/v1/log-spaces/", {"project": "homelab", "name": "Cron", **extra}).json()
    assert body["default_appname"] == "test-app"
    assert LogSpace.objects.get(slug=body["slug"]).default_appname == "test-app"


def test_api_create_keeps_custom_app_name(api):
    assert api.post("/api/v1/log-spaces/", {"project": "homelab", "name": "Cron", "default_appname": "cronny"}).json()[
        "default_appname"
    ] == "cronny"


def test_editing_keeps_existing_app_name(auth_client, api, space, other_space):
    html = auth_client.get("/logs/pbsync/edit/").content.decode()
    field = re.search(r'<input[^>]*name="default_appname"[^>]*>', html).group(0)
    assert 'value="pbs-backup"' in field and "test-app" not in field
    blank_field = re.search(r'<input[^>]*name="default_appname"[^>]*>', auth_client.get("/logs/shkweb/edit/").content.decode()).group(0)
    assert 'value="' not in blank_field or 'value=""' in blank_field
    auth_client.post("/logs/pbsync/edit/", {"project": space.project.pk, "name": "PBS", "default_appname": "pbs-backup", "is_active": "on"})
    auth_client.post("/logs/shkweb/edit/", {"project": other_space.project.pk, "name": "Web", "default_appname": "", "is_active": "on"})
    assert api.patch("/api/v1/log-spaces/pbsync/", {"name": "PBS 2"}).status_code == 200
    assert api.patch("/api/v1/log-spaces/shkweb/", {"default_appname": ""}).status_code == 200
    assert dict(LogSpace.objects.values_list("slug", "default_appname")) == {"pbsync": "pbs-backup", "shkweb": ""}


def test_api_patch_and_delete(api, space, fake_redis):
    assert api.patch("/api/v1/log-spaces/pbsync/", {"is_active": False, "name": "PBS"}).status_code == 200
    space.refresh_from_db()
    assert not space.is_active and space.name == "PBS"
    for slug in ("other1", "OTHER1", ""):
        assert api.patch("/api/v1/log-spaces/pbsync/", {"slug": slug}).status_code == 400, slug
    assert api.patch("/api/v1/log-spaces/pbsync/", {"slug": "pbsync", "name": "PBS2"}).status_code == 200
    space.refresh_from_db()
    assert space.slug == "pbsync" and space.name == "PBS2"
    seed(space, "x")
    assert api.delete(f"/api/v1/log-spaces/{space.ref}/").status_code == 204
    assert not LogSpace.objects.exists() and not fake_redis.exists("lablog:logs:pbsync")


def test_api_entries(api, space, mixed):
    url = "/api/v1/log-spaces/pbsync/entries/"
    body = api.get(url).json()
    assert body["count"] == 5 and body["returned"] == 5 and body["entries"][0]["log"] == "datastore offline"
    assert set(body["entries"][0]) == {
        "id", "log", "date", "severity", "appname", "function", "subfunction", "key",
        "resolved", "resolved_at", "resolved_by", "resolved_by_id", "received_at",
    }
    logs_of = lambda **p: [e["log"] for e in api.get(url, p).json()["entries"]]  # noqa: E731
    assert logs_of(severity="error") == ["checksum mismatch"]
    assert logs_of(appname="ZFS-WATCH") == ["datastore offline"]
    assert logs_of(function="verify") == ["checksum mismatch", "slow disk"]
    assert logs_of(subfunction="copy") == ["copied 42 chunks"]
    assert logs_of(q="disk") == ["slow disk"]
    assert logs_of(limit=2) == ["datastore offline", "checksum mismatch"]
    assert logs_of(**{"from": "2026-12-04"}) == ["datastore offline"]
    assert api.get(url, {"severity": "loud"}).status_code == 400


def test_api_entries_redis_down(api, space, redis_down):
    assert api.get("/api/v1/log-spaces/pbsync/entries/").status_code == 503
    assert api.get("/api/v1/log-spaces/pbsync/").json()["entry_count"] is None


def test_api_scopes(make_token, space, mixed):
    _t, ro_raw = make_token("ro", can_write=False)
    ro = BearerClient(ro_raw)
    assert ro.get("/api/v1/log-spaces/").status_code == 200
    assert ro.get("/api/v1/log-spaces/pbsync/entries/").status_code == 200
    assert ro.post("/api/v1/log-spaces/", {"project": "homelab", "name": "x"}).status_code == 403
    assert ro.patch("/api/v1/log-spaces/pbsync/", {"name": "x"}).status_code == 403
    assert ro.delete("/api/v1/log-spaces/pbsync/").status_code == 403
    _t, wo_raw = make_token("wo", can_read=False)
    assert BearerClient(wo_raw).get("/api/v1/log-spaces/pbsync/entries/").status_code == 403
    assert LogSpace.objects.get().name == "PBS sync"


def test_api_project_delete_409_mentions_log_spaces(api, space, homelab):
    homelab.changes.all().delete()
    homelab.briefs.all().delete()
    response = api.delete(f"/api/v1/projects/{homelab.slug}/")
    assert response.status_code == 409 and "log spaces" in response.json()["detail"]


# -- MCP ------------------------------------------------------------------------------


def test_mcp_list_log_spaces(mcp, space, other_space, mixed):
    data = tool_data(mcp.call("list_log_spaces"))
    rows = {row["slug"]: row for row in data["log_spaces"]}
    assert rows["pbsync"]["entry_count"] == 5 and rows["shkweb"]["entry_count"] == 0
    assert [r["slug"] for r in tool_data(mcp.call("list_log_spaces", project="P-%d" % space.project_id))["log_spaces"]] == ["pbsync"]
    other_space.is_active = False
    other_space.save()
    assert [r["slug"] for r in tool_data(mcp.call("list_log_spaces"))["log_spaces"]] == ["pbsync"]
    assert len(tool_data(mcp.call("list_log_spaces", include_inactive=True))["log_spaces"]) == 2
    assert "Unknown project" in tool_error_text(mcp.call("list_log_spaces", project="nope"))


def test_mcp_read_logs(mcp, space, mixed):
    data = tool_data(mcp.call("read_logs", space="pbsync"))
    assert data["count"] == 5 and data["entries"][0]["log"] == "datastore offline"
    assert [e["log"] for e in tool_data(mcp.call("read_logs", space=space.ref, severity="error"))["entries"]] == ["checksum mismatch"]
    assert [e["log"] for e in tool_data(mcp.call("read_logs", space=space.pk, function="verify", limit=1))["entries"]] == ["checksum mismatch"]
    assert [e["log"] for e in tool_data(mcp.call("read_logs", space="pbsync", q="offline"))["entries"]] == ["datastore offline"]
    assert "severity" in tool_error_text(mcp.call("read_logs", space="pbsync", severity="loud"))
    assert "Unknown log space" in tool_error_text(mcp.call("read_logs", space="nope"))


def test_format_entry_line_order_and_empty_tags():
    entry = {"date": "2026-12-04T09:00:00+00:00", "severity": "error", "appname": "app", "function": "fn",
             "subfunction": "sub", "log": "boom"}
    assert logs.format_entry_line(entry) == "2026-12-04T09:00:00+00:00 error app fn sub | boom"
    assert logs.format_entry_line({**entry, "appname": "", "subfunction": ""}) == "2026-12-04T09:00:00+00:00 error fn | boom"
    assert logs.format_entry_line({**entry, "log": "a\nb"}).endswith("| a\n    b")


def test_mcp_read_logs_text_lines(mcp, space):
    seed(space,
         {"log": "copied", "severity": "info", "appname": "pbs", "function": "run", "subfunction": "copy", "date": "2026-12-01T08:00:00Z"},
         {"log": "only fn", "severity": "success", "function": "verify", "date": "2026-12-02T08:00:00Z"})
    result = mcp.call("read_logs", space="pbsync").json()["result"]
    lines = result["content"][0]["text"].splitlines()
    assert lines[0] == "Log space pbsync: 2 of 2 entries, newest first."
    assert lines[1:] == [
        "2026-12-02T08:00:00+00:00 success verify | only fn",
        "2026-12-01T08:00:00+00:00 info pbs run copy | copied",
    ]
    assert result["structuredContent"]["entries"][0]["function"] == "verify"


def test_mcp_post_log(mcp, space, fake_redis):
    data = tool_data(mcp.call("post_log", space="pbsync", log="from a bot", severity="warning", appname="docbot", function="f"))
    assert data["entry"]["severity"] == "warning" and data["entry"]["id"]
    assert fake_redis.xrange("lablog:logs:pbsync")[0][1]["appname"] == "docbot"
    assert "severity" in tool_error_text(mcp.call("post_log", space="pbsync", log="x", severity="loud"))
    assert "log" in tool_error_text(mcp.call("post_log", space="pbsync", log=" "))
    space.is_active = False
    space.save()
    assert "disabled" in tool_error_text(mcp.call("post_log", space="pbsync", log="x"))
    assert fake_redis.xlen("lablog:logs:pbsync") == 1


def test_mcp_redis_down(mcp, space, redis_down):
    assert "unreachable" in tool_error_text(mcp.call("read_logs", space="pbsync"))
    assert "unreachable" in tool_error_text(mcp.call("post_log", space="pbsync", log="x"))
    assert tool_data(mcp.call("list_log_spaces"))["log_spaces"][0]["entry_count"] is None


# -- success severity -------------------------------------------------------------------


def test_success_severity_sits_between_info_and_warning():
    assert logs.SEVERITIES == ["debug", "info", "success", "warning", "error", "critical"]
    assert logs.normalize_severity(" SuCcEsS ") == "success"
    assert logs.parse_severities("success,ERROR") == {"success", "error"}


def test_success_ingest_filter_and_badge(client, api, space, mixed, fake_redis):
    response = ingest(client, space.slug, {"log": "backup ok", "severity": "Success", "appname": "pbs-backup"})
    assert response.status_code == 201 and response.json()["severity"] == "success"
    assert fake_redis.xrevrange("lablog:logs:pbsync", count=1)[0][1]["severity"] == "success"

    url = "/logs/pbsync/"
    assert [e["log"] for e in client.get(url, {"severity": "success"}).context["entries"]] == ["backup ok"]
    assert [e["log"] for e in client.get(url, {"severity": "SUCCESS"}).context["entries"]] == ["backup ok"]
    html = Client().get(url).content.decode()
    assert '<span class="badge font-monospace text-uppercase sev-badge sev-success text-bg-success">success</span>' in html
    assert 'class="log-row sev-row-success"' in html
    assert '<label class="btn btn-sm sev-chip sev-chip-success" for="sev-success"' in html

    api_logs = [e["log"] for e in api.get("/api/v1/log-spaces/pbsync/entries/", {"severity": "success"}).json()["entries"]]
    assert api_logs == ["backup ok"]


def test_success_in_mcp_tools_and_examples(mcp, space, fake_redis):
    data = tool_data(mcp.call("post_log", space="pbsync", log="deploy done", severity="success"))
    assert data["entry"]["severity"] == "success"
    assert [e["log"] for e in tool_data(mcp.call("read_logs", space="pbsync", severity="success"))["entries"]] == ["deploy done"]
    tools = {t["name"]: t for t in mcp.rpc("tools/list").json()["result"]["tools"]}
    assert "success" in tools["post_log"]["inputSchema"]["properties"]["severity"]["enum"]
    assert "success" in tools["post_log"]["description"] and "success" in tools["read_logs"]["description"]
    assert "success" in tools["read_logs"]["inputSchema"]["properties"]["severity"]["description"]
    snippets = {s["key"]: s["code"] for s in logs.examples("http://lab/hooks/logs/abc123/")}
    assert '"severity": "success"' in snippets["curl"] and 'severity="success"' in snippets["requests"]


def test_setup_help_lists_success(auth_client, space):
    assert "<code>success</code>" in auth_client.get("/logs/pbsync/edit/").content.decode()


def test_mcp_log_scopes(make_token, mcp_factory, space):
    ro = mcp_factory(make_token("ro", can_write=False)[1])
    assert tool_data(ro.call("read_logs", space="pbsync"))["count"] == 0
    assert ro.call("post_log", space="pbsync", log="x").status_code == 403
    wo = mcp_factory(make_token("wo", can_read=False)[1])
    assert wo.call("list_log_spaces").status_code == 403
    assert wo.call("read_logs", space="pbsync").status_code == 403
    assert tool_data(wo.call("post_log", space="pbsync", log="ok"))["entry"]["log"] == "ok"


def test_mcp_instructions_mention_logs(mcp):
    instructions = mcp.rpc("initialize", {"protocolVersion": "2025-06-18"}).json()["result"]["instructions"]
    assert "post_log" in instructions and "read_logs" in instructions
