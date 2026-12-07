"""
Logger webhook performance for System → Status → Performance: every ingest request's server-side timing,
kept in Redis (the same DB as the logs, never SQLite).

- `lablog:perf:ingest`: a stream of samples (`ts_ms`, `total_ms`, `redis_ms`, `status`, `slug`), MAXLEN ~ 100000.
- `lablog:perf:ingest:m:<epoch minute>`: a hash per minute with `count`, `sum_ms`, `redis_sum_ms`, `redis_count`,
  `errors` and a fixed latency histogram (`h0`…`hN`, see HISTOGRAM_EDGES_MS) for percentile estimates. Its exact
  maximum is `…:m:<minute>:max`, a sorted set trimmed to its single highest score (a hash can't keep a max without
  a script). Both expire after 7 days.

A successful ingest queues its sample onto the same pipeline as the XADD (one round trip, transaction=False).
That sample's total_ms is the time up to the flush, so it does not include the shared round trip; the
Server-Timing header, stamped after the flush, does. Errors have no XADD, so their sample is still written
by a response closer after the reply has been sent. Nothing here changes what a script gets back.
"""

import json
import logging
import math
import time
import urllib.error
import urllib.request
import uuid
from bisect import bisect_left

from django.urls import reverse
from django.utils import timezone

from changelog.models import LogSpace, Project
from changelog.services import logs

logger = logging.getLogger(__name__)

STREAM = "lablog:perf:ingest"
BUCKET_PREFIX = "lablog:perf:ingest:m:"
STREAM_MAXLEN = 100_000
BUCKET_TTL_SECONDS = 7 * 24 * 3600
HISTOGRAM_EDGES_MS = (0.5, 1, 2, 3, 5, 7.5, 10, 15, 20, 30, 50, 75, 100, 150, 200, 300, 500, 750, 1000, 2000, 5000)
HISTOGRAM_FIELDS = len(HISTOGRAM_EDGES_MS) + 1
# Above this many samples in a window, stats come from the minute buckets (percentiles become estimates).
RAW_CAP = 20_000

WINDOWS = {
    "5m": {"label": "5 min", "ms": 5 * 60_000, "bucket_ms": 5_000, "poll_ms": 2_000, "source": "samples"},
    "1h": {"label": "1 hour", "ms": 3_600_000, "bucket_ms": 60_000, "poll_ms": 10_000, "source": "minutes"},
    "24h": {"label": "24 hours", "ms": 86_400_000, "bucket_ms": 900_000, "poll_ms": 60_000, "source": "minutes"},
}
DEFAULT_WINDOW = "1h"

PERF_CHECK_NAME = "perf-check"
SELF_TEST_RUNS = 20
SELF_TEST_TIMEOUT_SECONDS = 5


def minute_key(epoch_min):
    return f"{BUCKET_PREFIX}{epoch_min}"


def max_key(epoch_min):
    return f"{BUCKET_PREFIX}{epoch_min}:max"


def histogram_index(ms):
    """The histogram field a latency falls in: the first edge it doesn't exceed, or the overflow field."""
    return bisect_left(HISTOGRAM_EDGES_MS, ms)


# -- recording ------------------------------------------------------------------------


def _queue_ingest(pipe, ts_ms, total_ms, redis_ms, status, slug):
    epoch_min = int(ts_ms // 60_000)
    bucket, top = minute_key(epoch_min), max_key(epoch_min)
    pipe.xadd(
        STREAM,
        {
            "ts_ms": int(ts_ms),
            "total_ms": f"{total_ms:.3f}",
            "redis_ms": "" if redis_ms is None else f"{redis_ms:.3f}",
            "status": int(status),
            "slug": slug,
        },
        maxlen=STREAM_MAXLEN,
        approximate=True,
    )
    pipe.hincrby(bucket, "count", 1)
    pipe.hincrbyfloat(bucket, "sum_ms", round(total_ms, 3))
    if redis_ms is not None:
        pipe.hincrbyfloat(bucket, "redis_sum_ms", round(redis_ms, 3))
        pipe.hincrby(bucket, "redis_count", 1)
    if status >= 400:
        pipe.hincrby(bucket, "errors", 1)
    pipe.hincrby(bucket, f"h{histogram_index(total_ms)}", 1)
    pipe.zadd(top, {f"{total_ms:.3f}": total_ms})
    pipe.zremrangebyrank(top, 0, -2)
    pipe.expire(bucket, BUCKET_TTL_SECONDS)
    pipe.expire(top, BUCKET_TTL_SECONDS)


def record_ingest(ts_ms, total_ms, redis_ms, status, slug, pipe=None):
    """
    One sample plus its minute bucket. With `pipe`, the commands join the caller's pipeline (the ingest
    write); without one, they run here as their own round trip. Raises on Redis trouble.
    """
    if pipe is not None:
        _queue_ingest(pipe, ts_ms, total_ms, redis_ms, status, slug)
        return
    with logs._redis() as client:
        owned = client.pipeline(transaction=False)
        _queue_ingest(owned, ts_ms, total_ms, redis_ms, status, slug)
        owned.execute()


def _record_quietly(*sample):
    try:
        record_ingest(*sample)
    except Exception:  # noqa: BLE001 - perf data is best effort
        logger.warning("Could not record a webhook perf sample", exc_info=True)


def server_timing(total_ms, redis_ms):
    parts = [f"total;dur={total_ms:.2f}"]
    if redis_ms is not None:
        parts.append(f"redis;dur={redis_ms:.2f}")
    return ", ".join(parts)


def stamp_ingest(response, started, timings):
    """Stamp Server-Timing from a sample that was already queued with the write. Never raises."""
    try:
        total_ms = (time.perf_counter() - started) * 1000
        response["Server-Timing"] = server_timing(total_ms, timings.get("redis_ms"))
    except Exception:  # noqa: BLE001 - timing must never break ingest
        logger.warning("Could not time a webhook request", exc_info=True)
    return response


def finish_ingest(response, started, ts_ms, timings, slug):
    """Stamp Server-Timing and queue the sample for after the response is sent. Never raises."""
    try:
        total_ms = (time.perf_counter() - started) * 1000
        redis_ms = timings.get("redis_ms")
        response["Server-Timing"] = server_timing(total_ms, redis_ms)
        sample = (ts_ms, total_ms, redis_ms, response.status_code, slug)
        response._resource_closers.append(lambda: _record_quietly(*sample))
    except Exception:  # noqa: BLE001 - timing must never break ingest
        logger.warning("Could not time a webhook request", exc_info=True)
    return response


# -- reading --------------------------------------------------------------------------


def _number(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _samples(client, start_ms, cap=RAW_CAP):
    """Newest-first samples with ts >= start_ms; at most cap + 1, so callers can tell when it was capped."""
    samples = []
    for _entry_id, fields in client.xrevrange(STREAM, max="+", min=str(int(start_ms)), count=cap + 1):
        ts, total = _number(fields.get("ts_ms")), _number(fields.get("total_ms"))
        if ts is None or total is None or ts < start_ms:
            continue
        samples.append({
            "ts": ts,
            "total": total,
            "redis": _number(fields.get("redis_ms")),
            "status": int(_number(fields.get("status"), 0)),
            "slug": fields.get("slug", ""),
        })
    return samples


def _rank(sorted_values, q):
    """Nearest-rank percentile of an ascending list; None when empty."""
    if not sorted_values:
        return None
    return sorted_values[max(0, math.ceil(q * len(sorted_values)) - 1)]


class _Agg:
    """Counts, sums, histogram and max for one or more minute buckets."""

    def __init__(self):
        self.count = self.errors = self.redis_count = 0
        self.sum_ms = self.redis_sum_ms = 0.0
        self.hist = [0] * HISTOGRAM_FIELDS
        self.max_ms = None

    @classmethod
    def from_redis(cls, fields, top):
        agg = cls()
        agg.count = int(_number(fields.get("count"), 0))
        agg.errors = int(_number(fields.get("errors"), 0))
        agg.redis_count = int(_number(fields.get("redis_count"), 0))
        agg.sum_ms = _number(fields.get("sum_ms"), 0.0)
        agg.redis_sum_ms = _number(fields.get("redis_sum_ms"), 0.0)
        agg.hist = [int(_number(fields.get(f"h{i}"), 0)) for i in range(HISTOGRAM_FIELDS)]
        agg.max_ms = float(top[0][1]) if top else None
        return agg

    def merge(self, other):
        self.count += other.count
        self.errors += other.errors
        self.redis_count += other.redis_count
        self.sum_ms += other.sum_ms
        self.redis_sum_ms += other.redis_sum_ms
        self.hist = [a + b for a, b in zip(self.hist, other.hist)]
        if other.max_ms is not None:
            self.max_ms = other.max_ms if self.max_ms is None else max(self.max_ms, other.max_ms)

    def percentile(self, q):
        """Linear interpolation inside the histogram bucket holding the q-th sample, capped at the max."""
        total = sum(self.hist)
        if not total:
            return None
        target, seen = q * total, 0
        for index, n in enumerate(self.hist):
            if n and seen + n >= target:
                lower = HISTOGRAM_EDGES_MS[index - 1] if index else 0.0
                upper = HISTOGRAM_EDGES_MS[index] if index < len(HISTOGRAM_EDGES_MS) else (self.max_ms or lower)
                estimate = lower + (target - seen) / n * (upper - lower)
                return min(estimate, self.max_ms) if self.max_ms is not None else estimate
            seen += n
        return self.max_ms


def _minutes(client, first_min, last_min):
    """{epoch minute: _Agg} for the minutes in [first_min, last_min] that saw requests (one round trip)."""
    minutes = range(int(first_min), int(last_min) + 1)
    pipe = client.pipeline(transaction=False)
    for minute in minutes:
        pipe.hgetall(minute_key(minute))
        pipe.zrange(max_key(minute), -1, -1, withscores=True)
    results = pipe.execute()
    found = {}
    for index, minute in enumerate(minutes):
        fields, top = results[2 * index], results[2 * index + 1]
        if fields:
            found[minute] = _Agg.from_redis(fields, top)
    return found


def _r(value, digits=2):
    return None if value is None else round(value, digits)


def _bucket_from_samples(t, group):
    totals = sorted(s["total"] for s in group)
    redis = [s["redis"] for s in group if s["redis"] is not None]
    return {
        "t": t,
        "count": len(group),
        "avg_ms": _r(sum(totals) / len(totals)),
        "p95_ms": _r(_rank(totals, 0.95)),
        "max_ms": _r(totals[-1]),
        "errors": sum(1 for s in group if s["status"] >= 400),
        "redis_avg_ms": _r(sum(redis) / len(redis)) if redis else None,
    }


def _bucket_from_agg(t, agg):
    return {
        "t": t,
        "count": agg.count,
        "avg_ms": _r(agg.sum_ms / agg.count) if agg.count else None,
        "p95_ms": _r(agg.percentile(0.95)),
        "max_ms": _r(agg.max_ms),
        "errors": agg.errors,
        "redis_avg_ms": _r(agg.redis_sum_ms / agg.redis_count) if agg.redis_count else None,
    }


def _series_from_samples(samples, bucket_ms):
    groups = {}
    for sample in samples:
        groups.setdefault(int(sample["ts"] // bucket_ms * bucket_ms), []).append(sample)
    return [_bucket_from_samples(t, group) for t, group in sorted(groups.items())]


def _series_from_minutes(minutes, bucket_ms):
    groups = {}
    for minute, agg in minutes.items():
        t = minute * 60_000 // bucket_ms * bucket_ms
        groups.setdefault(t, _Agg()).merge(agg)
    return [_bucket_from_agg(t, agg) for t, agg in sorted(groups.items())]


def _ms_label(value):
    if value is None:
        return "—"
    if value < 10:
        return f"{value:.2f} ms"
    return f"{value:.1f} ms" if value < 100 else f"{value:,.0f} ms"


def _slowest(samples):
    by_slug = {}
    for sample in samples:
        by_slug.setdefault(sample["slug"], []).append(sample["total"])
    if not by_slug:
        return None
    slug, totals = max(by_slug.items(), key=lambda item: sum(item[1]) / len(item[1]))
    space = LogSpace.objects.filter(slug=slug).only("name").first()
    return {"slug": slug, "name": space.name if space else slug, "avg_ms": _r(sum(totals) / len(totals)), "requests": len(totals)}


def _stats_from_samples(samples):
    totals = sorted(s["total"] for s in samples)
    redis = [s["redis"] for s in samples if s["redis"] is not None]
    errors = sum(1 for s in samples if s["status"] >= 400)
    return {
        "requests": len(totals),
        "avg_ms": _r(sum(totals) / len(totals)) if totals else None,
        "p50_ms": _r(_rank(totals, 0.50)),
        "p95_ms": _r(_rank(totals, 0.95)),
        "p99_ms": _r(_rank(totals, 0.99)),
        "max_ms": _r(totals[-1]) if totals else None,
        "redis_avg_ms": _r(sum(redis) / len(redis)) if redis else None,
        "errors": errors,
        "slowest": _slowest(samples),
        "source": "samples",
    }


def _stats_from_minutes(minutes, recent_samples):
    agg = _Agg()
    for minute_agg in minutes.values():
        agg.merge(minute_agg)
    return {
        "requests": agg.count,
        "avg_ms": _r(agg.sum_ms / agg.count) if agg.count else None,
        "p50_ms": _r(agg.percentile(0.50)),
        "p95_ms": _r(agg.percentile(0.95)),
        "p99_ms": _r(agg.percentile(0.99)),
        "max_ms": _r(agg.max_ms),
        "redis_avg_ms": _r(agg.redis_sum_ms / agg.redis_count) if agg.redis_count else None,
        "errors": agg.errors,
        "slowest": _slowest(recent_samples),
        "source": "buckets",
    }


STAT_LABELS = [
    ("requests", "Requests"),
    ("rps", "Requests / sec"),
    ("avg", "Avg total"),
    ("p50", "p50"),
    ("p95", "p95"),
    ("p99", "p99"),
    ("max", "Max"),
    ("redis_avg", "Avg Redis XADD"),
    ("errors", "Errors"),
    ("slowest", "Slowest slug"),
]


def _stat_rows(stats):
    """The Stats card's rows, formatted once here for the page and the live updates alike."""
    requests = stats["requests"]
    slowest = stats["slowest"]
    values = {
        "requests": f"{requests:,}",
        "rps": f"{stats['rps']:.3g}/s" if requests else "0/s",
        "avg": _ms_label(stats["avg_ms"]),
        "p50": _ms_label(stats["p50_ms"]),
        "p95": _ms_label(stats["p95_ms"]),
        "p99": _ms_label(stats["p99_ms"]),
        "max": _ms_label(stats["max_ms"]),
        "redis_avg": _ms_label(stats["redis_avg_ms"]),
        "errors": f"{stats['errors']:,} ({stats['error_rate'] * 100:.1f}%)" if requests else "0",
        "slowest": f"{slowest['name']} ({slowest['slug']}) · {_ms_label(slowest['avg_ms'])} avg" if slowest else "—",
    }
    return [{"key": key, "label": label, "value": values[key]} for key, label in STAT_LABELS]


def window_data(window=DEFAULT_WINDOW, since_ms=None, now_ms=None):
    """
    The Performance tab's payload for one window: chart buckets (only those starting at or after `since_ms`
    when given, for live appends) and stats over the whole window. Raises KeyError for an unknown window and
    logs.LogError when Redis is down or unset.
    """
    spec = WINDOWS[window]
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    start_ms = now_ms - spec["ms"]
    bucket_ms = spec["bucket_ms"]
    fetch_from = max(start_ms, since_ms) if since_ms is not None else start_ms
    with logs._redis() as client:
        samples = _samples(client, start_ms)
        capped = len(samples) > RAW_CAP
        samples = samples[:RAW_CAP]
        if spec["source"] == "samples":
            buckets = _series_from_samples([s for s in samples if s["ts"] >= fetch_from], bucket_ms)
        else:
            minutes = _minutes(client, fetch_from // 60_000, now_ms // 60_000)
            buckets = _series_from_minutes(minutes, bucket_ms)
        if capped:
            stats = _stats_from_minutes(_minutes(client, start_ms // 60_000, now_ms // 60_000), samples)
        else:
            stats = _stats_from_samples(samples)
    if since_ms is not None:
        buckets = [b for b in buckets if b["t"] >= since_ms]
    stats["rps"] = stats["requests"] / (spec["ms"] / 1000)
    stats["error_rate"] = stats["errors"] / stats["requests"] if stats["requests"] else 0.0
    stats["rows"] = _stat_rows(stats)
    return {
        "ok": True,
        "window": window,
        "label": spec["label"],
        "window_ms": spec["ms"],
        "bucket_ms": bucket_ms,
        "poll_ms": spec["poll_ms"],
        "now_ms": now_ms,
        "since_ms": since_ms,
        "buckets": buckets,
        "stats": stats,
    }


def windows_config():
    return {key: {k: spec[k] for k in ("label", "ms", "bucket_ms", "poll_ms")} for key, spec in WINDOWS.items()}


# -- self-test ------------------------------------------------------------------------


def perf_check_space():
    """The hidden space self-tests write to (created on first use, under LabLog's own project if there is one)."""
    space = LogSpace.objects.filter(is_hidden=True, name=PERF_CHECK_NAME).first()
    if space is None:
        project = (
            Project.objects.filter(slug="lablog-app").first()
            or Project.objects.order_by("sort_order", "name").first()
            or Project.objects.create(name="LabLog", slug="lablog")
        )
        space = LogSpace.objects.create(
            project=project,
            name=PERF_CHECK_NAME,
            is_hidden=True,
            default_appname=PERF_CHECK_NAME,
            description="Target of the System → Status → Performance self-test; cleared before every run.",
        )
    elif not space.is_active:
        space.is_active = True
        space.save(update_fields=["is_active", "updated_at"])
    return space


def _post(url, payload):
    """POST JSON like a script would; (status, {lower-case header: value})."""
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=SELF_TEST_TIMEOUT_SECONDS) as response:
            response.read()
            return response.status, {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}


def parse_server_timing(header):
    """`total;dur=1.2, redis;dur=0.4` → {"total": 1.2, "redis": 0.4}."""
    timings = {}
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key == "dur" and _number(value) is not None:
                timings[name.strip()] = float(value)
    return timings


def _summary_row(label, values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return {"label": label, "min": "—", "avg": "—", "p50": "—", "p95": "—", "max": "—"}
    return {
        "label": label,
        "min": _ms_label(values[0]),
        "avg": _ms_label(sum(values) / len(values)),
        "p50": _ms_label(_rank(values, 0.50)),
        "p95": _ms_label(_rank(values, 0.95)),
        "max": _ms_label(values[-1]),
    }


def run_self_test(base_url, runs=SELF_TEST_RUNS):
    """
    Clear the hidden perf-check space, then POST `runs` entries to its webhook one after another through
    `base_url` (the running server), timing each round trip and reading Server-Timing. JSON-serialisable.
    """
    space = perf_check_space()
    logs.clear_log_space(space.slug)
    url = base_url.rstrip("/") + reverse("log_ingest", args=[space.slug])
    run_id = uuid.uuid4().hex[:8]
    results = []
    for n in range(1, runs + 1):
        payload = {
            "log": f"perf self-test {n}/{runs}",
            "severity": "debug",
            "appname": PERF_CHECK_NAME,
            "function": "self_test",
            "subfunction": run_id,
        }
        started = time.perf_counter()
        try:
            status, headers = _post(url, payload)
            error = ""
        except (OSError, ValueError) as exc:
            status, headers, error = 0, {}, str(exc)
        client_ms = (time.perf_counter() - started) * 1000
        timing = parse_server_timing(headers.get("server-timing"))
        results.append({
            "n": n, "status": status, "client_ms": _r(client_ms), "total_ms": _r(timing.get("total")),
            "redis_ms": _r(timing.get("redis")), "error": error,
        })
        if status == 0:
            break
    ok = sum(1 for r in results if r["status"] == 201)
    return {
        "run_at": timezone.now().isoformat(),
        "run_at_label": timezone.localtime().strftime("%-d %b %H:%M:%S"),
        "run_id": run_id,
        "space": {"name": space.name, "slug": space.slug},
        "url": url,
        "runs": runs,
        "sent": len(results),
        "ok": ok,
        "error": next((r["error"] for r in results if r["error"]), ""),
        "rows": [
            _summary_row("Round trip (client)", [r["client_ms"] for r in results if r["status"]]),
            _summary_row("Server total", [r["total_ms"] for r in results]),
            _summary_row("Redis XADD", [r["redis_ms"] for r in results]),
        ],
        "results": results,
    }
