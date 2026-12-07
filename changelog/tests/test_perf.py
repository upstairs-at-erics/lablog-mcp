import json
import re
import time
import urllib.error
from urllib.parse import urlsplit

import fakeredis
import pytest
from django.test import Client
from django.urls import reverse

from changelog.models import LogSpace
from changelog.services import logs, perf
from changelog.tests.conftest import McpClient

STATUS = reverse("system_status")
PERF_JSON = reverse("system_performance_json")
SELF_TEST = reverse("system_performance_self_test")


@pytest.fixture
def space(homelab):
    return LogSpace.objects.create(project=homelab, name="PBS sync", slug="pbsync")


def post_entry(client, path="/hooks/logs/pbsync/", body='{"log": "hello", "severity": "info"}'):
    return client.post(path, body, content_type="application/json")


def perf_samples(fake_redis):
    return [fields for _id, fields in fake_redis.xrange(perf.STREAM)]


def now_ms():
    return int(time.time() * 1000)


def _down_client():
    server = fakeredis.FakeServer()
    server.connected = False
    return fakeredis.FakeRedis(server=server, decode_responses=True)


# -- recording ------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/hooks/logs/pbsync/", "/api/v1/logs/pbsync/ingest/"])
def test_ingest_records_a_sample_and_its_minute_bucket(client, space, fake_redis, path):
    before = now_ms()
    response = post_entry(client, path)
    assert response.status_code == 201 and fake_redis.xlen("lablog:logs:pbsync") == 1
    [sample] = perf_samples(fake_redis)
    assert set(sample) == {"ts_ms", "total_ms", "redis_ms", "status", "slug"}
    assert sample["status"] == "201" and sample["slug"] == "pbsync"
    assert before <= int(sample["ts_ms"]) <= now_ms()
    total = float(sample["total_ms"])
    # The sample shares the XADD round trip, so its total stops at the flush and redis_ms is blank.
    # Server-Timing is stamped after the flush and includes that round trip.
    assert total > 0 and sample["redis_ms"] == ""
    header_total, header_redis = (float(v) for v in re.findall(r"dur=([\d.]+)", response["Server-Timing"]))
    assert 0 < header_redis <= header_total and header_total + 0.05 >= total
    minute = int(sample["ts_ms"]) // 60_000
    bucket = fake_redis.hgetall(perf.minute_key(minute))
    assert bucket["count"] == "1" and float(bucket["sum_ms"]) == pytest.approx(total, abs=0.01)
    assert "redis_count" not in bucket and "errors" not in bucket
    assert bucket[f"h{perf.histogram_index(total)}"] == "1"
    assert fake_redis.zrange(perf.max_key(minute), 0, -1, withscores=True)[0][1] == pytest.approx(total, abs=0.01)
    for key in (perf.minute_key(minute), perf.max_key(minute)):
        assert 0 < fake_redis.ttl(key) <= perf.BUCKET_TTL_SECONDS


def test_error_responses_are_recorded_as_errors_without_redis_time(client, space, fake_redis):
    assert post_entry(client, body="not json").status_code == 400
    assert post_entry(client, "/hooks/logs/nosuch/").status_code == 404
    samples = perf_samples(fake_redis)
    assert [(s["status"], s["slug"], s["redis_ms"]) for s in samples] == [("400", "pbsync", ""), ("404", "nosuch", "")]
    minute = int(samples[0]["ts_ms"]) // 60_000
    assert fake_redis.hget(perf.minute_key(minute), "errors") == "2"
    assert fake_redis.hget(perf.minute_key(minute), "redis_count") is None


def test_max_bucket_keeps_only_the_highest(fake_redis):
    ts = now_ms()
    for total in (5.0, 42.0, 7.0):
        perf.record_ingest(ts, total, 1.0, 201, "pbsync")
    assert fake_redis.zrange(perf.max_key(ts // 60_000), 0, -1, withscores=True) == [("42.000", 42.0)]


def test_broken_recorder_still_returns_201(client, space, fake_redis, monkeypatch):
    def boom(*args):
        raise RuntimeError("perf store exploded")

    monkeypatch.setattr(perf, "record_ingest", boom)
    response = post_entry(client)
    assert response.status_code == 201 and json.loads(response.content)["slug"] == "pbsync"
    assert fake_redis.xlen("lablog:logs:pbsync") == 1 and not fake_redis.exists(perf.STREAM)
    assert "Server-Timing" in response


def test_broken_timer_still_returns_201(client, space, fake_redis, monkeypatch):
    monkeypatch.setattr(perf, "server_timing", lambda *a: 1 / 0)
    response = post_entry(client)
    assert response.status_code == 201 and fake_redis.xlen("lablog:logs:pbsync") == 1
    assert "Server-Timing" not in response


def test_perf_commands_share_the_write_pipeline(client, space, fake_redis, monkeypatch):
    logs._last_trim[logs.stream_key("pbsync")] = time.monotonic()
    calls = []
    real = fake_redis.pipeline

    def wrapped(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "pipeline", wrapped)
    assert post_entry(client).status_code == 201
    assert calls == [{"transaction": False}]
    assert fake_redis.xlen("lablog:logs:pbsync") == 1 and fake_redis.xlen(perf.STREAM) == 1


def test_server_timing_header(client, space):
    response = post_entry(client)
    assert re.fullmatch(r"total;dur=\d+\.\d{2}, redis;dur=\d+\.\d{2}", response["Server-Timing"])
    total, redis_ms = (float(v) for v in re.findall(r"dur=([\d.]+)", response["Server-Timing"]))
    assert redis_ms <= total
    missing = post_entry(client, "/hooks/logs/nosuch/")
    assert re.fullmatch(r"total;dur=\d+\.\d{2}", missing["Server-Timing"])
    assert perf.parse_server_timing(response["Server-Timing"]) == {"total": total, "redis": redis_ms}


# -- performance.json -----------------------------------------------------------------


@pytest.fixture
def samples(space):
    """Four requests: two 10 s ago, an error 200 s ago and one 400 s ago (outside the 5 min window)."""
    now = now_ms()
    for ago_s, total, status in ((10, 10.0, 201), (10, 30.0, 201), (200, 50.0, 500), (400, 90.0, 201)):
        perf.record_ingest(now - ago_s * 1000, total, 2.0 if status == 201 else None, status, "pbsync")
    return now


@pytest.mark.parametrize(("window", "window_ms", "bucket_ms", "poll_ms"), [
    ("5m", 300_000, 5_000, 2_000),
    ("1h", 3_600_000, 60_000, 10_000),
    ("24h", 86_400_000, 900_000, 60_000),
])
def test_performance_json_window_shape(client, samples, window, window_ms, bucket_ms, poll_ms):
    data = client.get(PERF_JSON, {"window": window}).json()
    assert data["ok"] and data["window"] == window
    assert (data["window_ms"], data["bucket_ms"], data["poll_ms"]) == (window_ms, bucket_ms, poll_ms)
    assert data["now_ms"] - data["window_ms"] <= min(b["t"] + bucket_ms for b in data["buckets"])
    for bucket in data["buckets"]:
        assert set(bucket) == {"t", "count", "avg_ms", "p95_ms", "max_ms", "errors", "redis_avg_ms"}
        assert bucket["t"] % bucket_ms == 0
    assert [b["t"] for b in data["buckets"]] == sorted(b["t"] for b in data["buckets"])
    stats = data["stats"]
    expected = 3 if window == "5m" else 4
    assert stats["requests"] == sum(b["count"] for b in data["buckets"]) == expected
    assert stats["errors"] == sum(b["errors"] for b in data["buckets"]) == 1
    assert {row["key"] for row in stats["rows"]} == {key for key, _ in perf.STAT_LABELS}


def test_performance_json_5m_stats_are_exact(client, samples):
    data = client.get(PERF_JSON, {"window": "5m"}).json()
    stats = data["stats"]
    assert (stats["avg_ms"], stats["p50_ms"], stats["p95_ms"], stats["p99_ms"], stats["max_ms"]) == (30.0, 30.0, 50.0, 50.0, 50.0)
    assert stats["redis_avg_ms"] == 2.0 and stats["error_rate"] == pytest.approx(1 / 3)
    assert stats["rps"] == pytest.approx(3 / 300) and stats["source"] == "samples"
    assert stats["slowest"] == {"slug": "pbsync", "name": "PBS sync", "avg_ms": 30.0, "requests": 3}
    rows = {row["key"]: row["value"] for row in stats["rows"]}
    assert rows["requests"] == "3" and rows["errors"] == "1 (33.3%)" and rows["max"] == "50.0 ms"
    assert rows["slowest"] == "PBS sync (pbsync) · 30.0 ms avg"
    recent = [b for b in data["buckets"] if b["count"] == 2]
    assert recent and recent[0]["avg_ms"] == 20.0 and recent[0]["p95_ms"] == 30.0 and recent[0]["max_ms"] == 30.0
    assert [b["errors"] for b in data["buckets"] if b["max_ms"] == 50.0] == [1]


def test_performance_json_since_returns_only_new_buckets(client, samples):
    full = client.get(PERF_JSON, {"window": "5m"}).json()["buckets"]
    last = full[-1]["t"]
    newer = client.get(PERF_JSON, {"window": "5m", "since": last}).json()
    assert [b["t"] for b in newer["buckets"]] == [last] and newer["since_ms"] == last
    assert newer["stats"]["requests"] == 3


def test_performance_json_empty_window(client, db):
    for window in perf.WINDOWS:
        response = client.get(PERF_JSON, {"window": window})
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] and data["buckets"] == []
        assert data["stats"]["requests"] == 0 and data["stats"]["avg_ms"] is None and data["stats"]["slowest"] is None
        assert {r["key"]: r["value"] for r in data["stats"]["rows"]}["p95"] == "—"


def test_performance_json_rejects_bad_params(client, db):
    assert client.get(PERF_JSON, {"window": "7d"}).status_code == 400
    assert client.get(PERF_JSON, {"window": "1h", "since": "soon"}).status_code == 400
    assert client.get(PERF_JSON).json()["window"] == perf.DEFAULT_WINDOW


def test_performance_json_redis_down(client, db, monkeypatch):
    monkeypatch.setattr(logs, "get_client", _down_client)
    response = client.get(PERF_JSON, {"window": "1h"})
    assert response.status_code == 503 and not response.json()["ok"] and "unreachable" in response.json()["error"]


def test_busy_window_falls_back_to_bucket_estimates(client, samples, monkeypatch):
    monkeypatch.setattr(perf, "RAW_CAP", 2)
    stats = client.get(PERF_JSON, {"window": "1h"}).json()["stats"]
    assert stats["source"] == "buckets" and stats["requests"] == 4 and stats["max_ms"] == 90.0
    assert 30 <= stats["p50_ms"] <= 50 and 75 <= stats["p99_ms"] <= 90


def test_histogram_percentile_estimate():
    agg = perf._Agg()
    for total in [1.5] * 90 + [40.0] * 9 + [400.0]:
        agg.hist[perf.histogram_index(total)] += 1
    agg.count, agg.max_ms = 100, 400.0
    assert 1 < agg.percentile(0.5) <= 2
    assert 30 < agg.percentile(0.95) <= 50
    assert agg.percentile(1.0) <= 400.0


# -- tab ------------------------------------------------------------------------------


def test_performance_tab_renders(client, samples):
    response = client.get(STATUS, {"tab": "performance"})
    assert [t["key"] for t in response.context["tabs"]] == ["platform", "database", "redis", "performance", "api"]
    assert next(t for t in response.context["tabs"] if t["active"])["key"] == "performance"
    html = response.content.decode()
    pane = html[html.index('id="system-performance"'):]
    assert "bi-speedometer2" in html
    for hook in ('id="perf-chart-card"', 'id="perf-stats-card"', 'id="perf-chart"', 'id="perf-avg"', 'id="perf-p95"',
                 'id="perf-bars"', 'id="perf-clip"', f'data-endpoint="{PERF_JSON}"', 'data-window="1h"',
                 'id="perf-initial"', 'id="perf-windows"', "visibilityState", "perf-poll-note"):
        assert hook in pane, hook
    assert pane.count('class="col-lg-6"') >= 2
    radios = re.findall(r'<input type="radio" class="btn-check" name="perf-window"[^>]*>', pane)
    assert [re.search(r'value="([^"]+)"', r).group(1) for r in radios] == ["5m", "1h", "24h"]
    assert [("checked" in r) for r in radios] == [False, True, False]
    stats = pane[pane.index('id="perf-stats"'):]
    assert '<td class="pe-4 font-monospace small" data-stat="requests">4</td>' in stats
    assert "PBS sync (pbsync)" in stats
    script = pane[pane.index("// Live latency chart"):]
    script = script[:script.index("</script>")]
    assert "innerHTML" not in script and "createElementNS" in script and "since" in script
    assert 'WINDOW_KEY = "lablog:perf:window"' in script and "localStorage.setItem(WINDOW_KEY" in script
    initial = json.loads(re.search(r'<script id="perf-initial" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert initial["window"] == "1h" and len(initial["buckets"]) >= 1
    windows = json.loads(re.search(r'<script id="perf-windows" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert {k: v["poll_ms"] for k, v in windows.items()} == {"5m": 2000, "1h": 10000, "24h": 60000}
    assert 'action="/system/status/performance/self-test/"' not in pane and "to run the self-test" in pane


@pytest.mark.parametrize("tab", ["performance", "platform", "database", "redis", "api"])
def test_performance_tab_redis_down(client, db, monkeypatch, tab):
    monkeypatch.setattr(logs, "get_client", _down_client)
    response = client.get(STATUS, {"tab": tab})
    assert response.status_code == 200
    html = response.content.decode()
    warning = html[html.index('id="perf-warning"'):]
    assert "Performance data unavailable" in warning and "Redis is unreachable" in warning
    assert 'id="perf-chart"' not in html
    for other in ('id="db-size-card"', 'id="redis-warning"', "/system/tokens/"):
        assert other in html


# -- self-test ------------------------------------------------------------------------


def in_process_post(url, payload):
    response = Client().post(urlsplit(url).path, json.dumps(payload), content_type="application/json")
    return response.status_code, {k.lower(): v for k, v in response.headers.items()}


def test_self_test_requires_login(client, space):
    for method in (client.post, client.get):
        response = method(SELF_TEST)
        assert response.status_code in (302, 405)
    assert client.post(SELF_TEST).url.startswith("/login/")
    assert not LogSpace.objects.filter(is_hidden=True).exists() and not logs.get_client().exists(perf.STREAM)


def test_self_test_writes_only_to_the_hidden_perf_check_space(auth_client, space, fake_redis, monkeypatch):
    post_entry(Client())
    fake_redis.delete(perf.STREAM)
    monkeypatch.setattr(perf, "_post", in_process_post)
    response = auth_client.post(SELF_TEST)
    assert response.status_code == 302 and response.url == f"{STATUS}?tab=performance"

    check = LogSpace.objects.get(is_hidden=True)
    assert check.name == "perf-check" and check.is_active
    assert fake_redis.xlen(check.stream_key) == perf.SELF_TEST_RUNS
    assert fake_redis.xlen("lablog:logs:pbsync") == 1
    assert sorted(k for k in fake_redis.keys("lablog:logs:*")) == sorted(["lablog:logs:pbsync", check.stream_key])
    samples = perf_samples(fake_redis)
    assert len(samples) == perf.SELF_TEST_RUNS and {s["slug"] for s in samples} == {check.slug}

    result = auth_client.session["lablog_perf_self_test"]
    assert result["ok"] == result["sent"] == perf.SELF_TEST_RUNS and result["space"]["slug"] == check.slug
    assert all(r["status"] == 201 and r["total_ms"] is not None and r["redis_ms"] is not None for r in result["results"])
    assert [row["label"] for row in result["rows"]] == ["Round trip (client)", "Server total", "Redis XADD"]

    html = auth_client.get(STATUS, {"tab": "performance"}).content.decode()
    block = html[html.index('id="perf-self-test"'):]
    assert 'action="/system/status/performance/self-test/"' in block and "20/20 accepted" in block
    assert f'href="/logs/{check.slug}/"' in block

    auth_client.post(SELF_TEST)
    assert LogSpace.objects.filter(is_hidden=True).count() == 1
    assert fake_redis.xlen(check.stream_key) == perf.SELF_TEST_RUNS


def test_perf_check_space_is_hidden_from_logger_lists(auth_client, api, space, monkeypatch, rw_token):
    monkeypatch.setattr(perf, "_post", in_process_post)
    auth_client.post(SELF_TEST)
    check = LogSpace.objects.get(is_hidden=True)
    setup = auth_client.get("/logs/setup/").content.decode()
    assert "PBS sync" in setup and check.slug not in setup
    viewer = auth_client.get("/logs/pbsync/").content.decode()
    assert check.slug not in viewer[viewer.index('id="log-switcher"'):viewer.index('id="log-filters"')]
    listing = api.get("/api/v1/log-spaces/").json()
    rows = listing["results"] if isinstance(listing, dict) else listing
    assert [s["slug"] for s in rows] == ["pbsync"]
    listed = McpClient(rw_token).call("list_log_spaces").json()
    assert check.slug not in json.dumps(listed) and "pbsync" in json.dumps(listed)
    assert auth_client.get(f"/logs/{check.slug}/").status_code == 200
    redis_tab = auth_client.get(STATUS, {"tab": "redis"}).content.decode()
    assert f'<tr data-stream="{check.slug}">' in redis_tab and "Self-test</span>" in redis_tab


def test_self_test_reports_an_unreachable_server(auth_client, space, monkeypatch):
    def refused(url, payload):
        raise urllib.error.URLError("Connection refused")

    monkeypatch.setattr(perf, "_post", refused)
    auth_client.post(SELF_TEST)
    result = auth_client.session["lablog_perf_self_test"]
    assert (result["sent"], result["ok"]) == (1, 0) and "Connection refused" in result["error"]
    html = auth_client.get(STATUS, {"tab": "performance"}).content.decode()
    assert "0/20 accepted" in html and "Connection refused" in html


def test_self_test_with_redis_down(auth_client, space, monkeypatch):
    monkeypatch.setattr(logs, "get_client", _down_client)
    response = auth_client.post(SELF_TEST, follow=True)
    assert response.status_code == 200 and "Self-test could not start" in response.content.decode()
