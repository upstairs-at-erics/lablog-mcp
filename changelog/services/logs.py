"""
Logger (formerly AppLogs): machine logs in Redis Streams, one stream per LogSpace at `lablog:logs:<slug>`.

Every entry carries `log`, `date` (ISO-8601), `severity`, `appname`, `function` and `subfunction`. Writes
are capped with an approximate MAXLEN and, when enabled, trimmed by age (exact `XTRIM MINID`) at most once per
`LABLOG_LOG_TRIM_INTERVAL` seconds per stream. Retention goes by stream ID, i.e. when LabLog received the
entry, not the `date` the sender claimed.

redis-py is imported lazily so a missing package or an unset REDIS_URL surfaces as RedisUnavailable
(shown in the UI / API) instead of breaking every page.
"""

import logging
import re
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.utils import timezone

from changelog.models import LOG_STREAM_PREFIX, LogRetentionSetting, LogSpace
from changelog.services import ingest_cache

SEVERITIES = ["debug", "info", "success", "warning", "error", "critical"]
DEFAULT_SEVERITY = "info"
ENTRY_FIELDS = ("log", "date", "severity", "appname", "function", "subfunction")
TAG_FIELDS = ("appname", "function", "subfunction")
FAILURE_SEVERITIES = ("warning", "error", "critical")
KEY_MAX_CHARS = 200
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_.-]*$")
LOG_MAX_CHARS = 32768
TAG_MAX_CHARS = 200
DEFAULT_READ_LIMIT = 200
MAX_READ_LIMIT = 1000
SCAN_BATCH = 500
# Filtered reads walk the stream newest-first; stop after this many entries so a rare match can't stall a page.
MAX_SCAN = 50000
BATCH_MAX_ENTRIES = 500

logger = logging.getLogger(__name__)


class LogError(Exception):
    """Base for AppLogs errors; the message is fit to show the caller."""


class RedisUnavailable(LogError):
    pass


class LogValidationError(LogError):
    pass


def stream_key(slug):
    return f"{LOG_STREAM_PREFIX}{slug}"


def resolved_key(slug):
    return f"{stream_key(slug)}:resolved"


def open_key(slug, job):
    return f"{stream_key(slug)}:open:{job}"


def open_keys_key(slug):
    return f"{stream_key(slug)}:open-keys"


def rev_key(slug):
    return f"{stream_key(slug)}:rev"


# -- connection -----------------------------------------------------------------------

_clients = {}


def _connect(url):
    if not url:
        raise RedisUnavailable("AppLogs needs Redis: REDIS_URL is not set.")
    if url not in _clients:
        try:
            import redis
        except ImportError as exc:
            raise RedisUnavailable("The redis package is not installed; rebuild the image.") from exc
        _clients[url] = redis.Redis.from_url(
            url, decode_responses=True, socket_connect_timeout=2, socket_timeout=3, health_check_interval=30
        )
    return _clients[url]


def get_client():
    return _connect(settings.REDIS_URL)


def _is_redis_error(exc):
    try:
        from redis.exceptions import RedisError
    except ImportError:
        return False
    return isinstance(exc, RedisError)


@contextmanager
def _redis():
    """Yields the client; any Redis failure becomes RedisUnavailable."""
    client = get_client()
    try:
        yield client
    except LogError:
        raise
    except Exception as exc:
        if _is_redis_error(exc) or isinstance(exc, OSError):
            raise RedisUnavailable(f"Redis is unreachable: {exc}") from exc
        raise


def redis_status():
    """(ok, message) for status panels."""
    try:
        with _redis() as client:
            client.ping()
    except LogError as exc:
        return False, str(exc)
    return True, "Connected"


# -- validation -----------------------------------------------------------------------


def _text(value, field, max_chars):
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise LogValidationError(f"`{field}` must be a string.")
    text = str(value).strip()
    if len(text) > max_chars:
        raise LogValidationError(f"`{field}` is too long ({max_chars} characters at most).")
    return text


def normalize_severity(value, *, default=DEFAULT_SEVERITY):
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text not in SEVERITIES:
        raise LogValidationError(f"`severity` must be one of {', '.join(SEVERITIES)} (got '{value}').")
    return text


def parse_timestamp(value, field="date"):
    """An aware datetime from ISO-8601 text (`Z` allowed); naive values are taken as LabLog's local time."""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        try:
            parsed = datetime.fromisoformat(text.replace("z", "Z"))
        except ValueError as exc:
            raise LogValidationError(f"`{field}` must be an ISO-8601 timestamp, e.g. 2026-12-04T00:45:00Z.") from exc
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def normalize_key(value):
    """Optional job key, stored lower-case. Blank means this entry does not take part in resolution."""
    if value in (None, ""):
        return ""
    text = _text(value, "key", KEY_MAX_CHARS).lower()
    if text and not _KEY_RE.match(text):
        raise LogValidationError("`key` must start with a letter or digit and contain only letters, digits and : _ . -.")
    return text


def _resolves(value, *, severity, key):
    """Whether this entry closes open failures for its key. Omitted + success + a key resolves; omitted otherwise does not."""
    if not key:
        return False
    if value in (None, ""):
        return severity == "success"
    if isinstance(value, bool):
        flag = value
    elif isinstance(value, (int, float)) and value in (0, 1) and not isinstance(value, bool):
        flag = bool(value)
    elif isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
        flag = value.strip().lower() in ("true", "1", "yes")
    else:
        raise LogValidationError("`resolves` must be true or false.")
    return flag


def normalize_entry(data):
    """Validate an incoming entry; returns the field dict to store. Raises LogValidationError."""
    if not isinstance(data, dict):
        raise LogValidationError("Send a JSON object with at least a `log` field.")
    log = _text(data.get("log"), "log", LOG_MAX_CHARS)
    if not log:
        raise LogValidationError("`log` is required and must not be blank.")
    raw_date = data.get("date")
    moment = parse_timestamp(raw_date) if raw_date not in (None, "") else timezone.now()
    entry = {
        "log": log,
        "date": moment.isoformat(),
        "severity": normalize_severity(data.get("severity")),
    }
    for field in TAG_FIELDS:
        entry[field] = _text(data.get(field), field, TAG_MAX_CHARS)
    key = normalize_key(data.get("key"))
    if key:
        entry["key"] = key
    entry["_resolves"] = _resolves(data.get("resolves") if "resolves" in data else None, severity=entry["severity"], key=key)
    return entry


# -- writing & trimming ---------------------------------------------------------------

_last_trim = {}
_last_trim_trimmed = {}


def append_log(space, data, timings=None, perf_timing=None):
    """
    Validate and XADD one entry to the space's stream; returns the stored entry including its stream `id`.
    Pass a dict as `timings` to get the Redis round trip back as `timings["redis_ms"]` and `timings["sampled"]`
    when a perf sample shared that round trip. `perf_timing` is `(started, ts_ms, status)` for that sample.
    """
    [stored] = _append_many(space, [normalize_entry(data)], timings, perf_timing)
    return stored


def accept_entries(space, items, timings=None, perf_timing=None):
    """
    Validate a batch and XADD the valid entries in one pipeline, in order.

    Returns {"accepted", "rejected", "ids"}. `rejected` is {"index", "detail"} for each bad element.
    Raises LogValidationError when `items` isn't a list or is longer than BATCH_MAX_ENTRIES. Every element
    being invalid is not an exception: accepted is 0 and the caller chooses the status code.
    """
    if not isinstance(items, list):
        raise LogValidationError("Send a JSON array of log entries.")
    if len(items) > BATCH_MAX_ENTRIES:
        raise LogValidationError(f"Send at most {BATCH_MAX_ENTRIES} entries.")
    valid, rejected = [], []
    for index, item in enumerate(items):
        try:
            valid.append(normalize_entry(item))
        except LogValidationError as exc:
            rejected.append({"index": index, "detail": str(exc)})
    ids = []
    if valid:
        ids = [entry["id"] for entry in _append_many(space, valid, timings, perf_timing)]
    return {"accepted": len(ids), "rejected": rejected, "ids": ids}


# One EVAL appends the batch and updates resolution indexes. XTRIM stays a pipeline command so the
# existing throttle can see it; pruning IDs the trim removed happens after that command returns.
_APPEND_SCRIPT = """
local stream = KEYS[1]
local resolved = stream .. ':resolved'
local open_keys = stream .. ':open-keys'
local maxlen = ARGV[1]
local n = tonumber(ARGV[2])
local arg = 3
local ids = {}
local before = redis.call('XLEN', stream)
local now = nil
for i = 1, n do
  local severity = ARGV[arg]; arg = arg + 1
  local job = ARGV[arg]; arg = arg + 1
  local resolves = ARGV[arg]; arg = arg + 1
  local nfields = tonumber(ARGV[arg]); arg = arg + 1
  local fields = {}
  for f = 1, nfields * 2 do
    fields[#fields + 1] = ARGV[arg]; arg = arg + 1
  end
  local id = redis.call('XADD', stream, 'MAXLEN', '~', maxlen, '*', unpack(fields))
  ids[#ids + 1] = id
  if job ~= '' then
    local openk = stream .. ':open:' .. job
    if resolves == '1' then
      local members = redis.call('SMEMBERS', openk)
      if #members > 0 then
        if now == nil then now = tostring(redis.call('TIME')[1]) end
        for _, mid in ipairs(members) do
          redis.call('HSET', resolved, mid, id .. '|' .. now .. '|auto')
        end
        redis.call('DEL', openk)
        redis.call('SREM', open_keys, job)
      end
    end
    if severity == 'warning' or severity == 'error' or severity == 'critical' then
      redis.call('SADD', openk, id)
      redis.call('SADD', open_keys, job)
    end
  end
end
if redis.call('XLEN', stream) < before + n then
  local live = {}
  for _, row in ipairs(redis.call('XRANGE', stream, '-', '+')) do live[row[1]] = true end
  local hash = redis.call('HGETALL', resolved)
  for i = 1, #hash, 2 do
    if not live[hash[i]] then redis.call('HDEL', resolved, hash[i]) end
  end
  for _, job in ipairs(redis.call('SMEMBERS', open_keys)) do
    local openk = stream .. ':open:' .. job
    local left = 0
    for _, mid in ipairs(redis.call('SMEMBERS', openk)) do
      if live[mid] then left = left + 1 else redis.call('SREM', openk, mid) end
    end
    if left == 0 then
      redis.call('DEL', openk)
      redis.call('SREM', open_keys, job)
    end
  end
end
return ids
"""


def _stored_fields(entry):
    return {key: value for key, value in entry.items() if not key.startswith("_")}


def _append_many(space, entries, timings, perf_timing):
    """XADD `entries` (already normalized), resolution, the throttled trim and the perf sample in one pipeline."""
    key = stream_key(space.slug)
    argv = [str(settings.LABLOG_LOG_MAXLEN), str(len(entries))]
    stored = []
    for entry in entries:
        fields = _stored_fields(entry)
        stored.append(fields)
        argv.extend([
            fields.get("severity") or DEFAULT_SEVERITY,
            fields.get("key") or "",
            "1" if entry.get("_resolves") else "0",
            str(len(fields)),
        ])
        for name, value in fields.items():
            argv.extend([name, value])
    with _redis() as client:
        pipe = client.pipeline(transaction=False)
        pipe.eval(_APPEND_SCRIPT, 1, key, *argv)
        record_history = _queue_auto_trim(pipe, key)
        sampled = _queue_perf(pipe, space.slug, perf_timing)
        started = time.perf_counter()
        results = pipe.execute()
        if record_history and _last_trim_trimmed.get(key):
            _prune_resolution(client, space.slug)
        if timings is not None:
            timings["redis_ms"] = (time.perf_counter() - started) * 1000
            timings["sampled"] = sampled
    if record_history:
        _record_stream_history()
    ids = results[0]
    return [{"id": ids[index], **fields} for index, fields in enumerate(stored)]


def _queue_perf(pipe, slug, perf_timing):
    """Queue the B-85 sample onto `pipe`. False when there is nothing to record or queueing failed."""
    if not perf_timing:
        return False
    started, ts_ms, status = perf_timing
    try:
        from changelog.services import perf

        perf.record_ingest(ts_ms, (time.perf_counter() - started) * 1000, None, status, slug, pipe=pipe)
    except Exception:  # noqa: BLE001 - a perf sample must never lose the log entry
        logger.warning("Could not queue a webhook perf sample", exc_info=True)
        return False
    return True


def _queue_auto_trim(pipe, key):
    """
    Queue one exact XTRIM when the per-stream throttle has elapsed and automatic trimming is on.
    Returns whether this write should also refresh the hourly stream snapshots (once per throttle window).
    """
    now = time.monotonic()
    last = _last_trim.get(key)
    if last is not None and now - last < settings.LABLOG_LOG_TRIM_INTERVAL:
        _last_trim_trimmed[key] = False
        return False
    _last_trim[key] = now
    retention = ingest_cache.get_retention()
    _last_trim_trimmed[key] = bool(retention.auto_trim_enabled)
    if retention.auto_trim_enabled:
        # Exact, not `~`: approximate trims only drop whole ~100-entry stream nodes, so a quiet log would
        # never expire. The throttle above keeps this to one cheap XTRIM per stream per interval.
        pipe.xtrim(key, minid=f"{retention.cutoff_ms()}-0", approximate=False)
    return True


def _record_stream_history():
    """This hour's LogStreamSnapshot set, if missing; never raises for Redis trouble."""
    from changelog.services.system import record_stream_snapshots  # system imports this module

    record_stream_snapshots()


def _prune_resolution(client, slug):
    """Drop resolution state for stream IDs an XTRIM or MAXLEN already removed."""
    live = {entry_id for entry_id, _fields in client.xrange(stream_key(slug), min="-", max="+")}
    resolved = client.hgetall(resolved_key(slug))
    stale = [entry_id for entry_id in resolved if entry_id not in live]
    if stale:
        client.hdel(resolved_key(slug), *stale)
    for job in list(client.smembers(open_keys_key(slug))):
        bucket = open_key(slug, job)
        members = client.smembers(bucket)
        gone = [entry_id for entry_id in members if entry_id not in live]
        if gone:
            client.srem(bucket, *gone)
        if len(members) == len(gone):
            client.delete(bucket)
            client.srem(open_keys_key(slug), job)


def trim_log_space(slug, retention=None):
    """Remove entries older than the retention period (exactly, so the count is meaningful); returns how many."""
    retention = retention or LogRetentionSetting.load()
    with _redis() as client:
        removed = int(client.xtrim(stream_key(slug), minid=f"{retention.cutoff_ms()}-0", approximate=False) or 0)
        _prune_resolution(client, slug)
        return removed


def trim_all_log_spaces():
    """Trim every log space's stream; returns {slug: entries removed}."""
    retention = LogRetentionSetting.load()
    removed = {slug: trim_log_space(slug, retention) for slug in LogSpace.objects.values_list("slug", flat=True)}
    _record_stream_history()
    return removed


_ENTRY_ID = re.compile(r"^\d+-\d+$")


def _forget_entry(client, slug, entry_id, fields):
    client.hdel(resolved_key(slug), entry_id)
    job = (fields or {}).get("key") or ""
    if not job:
        return
    bucket = open_key(slug, job)
    client.srem(bucket, entry_id)
    if client.scard(bucket) == 0:
        client.delete(bucket)
        client.srem(open_keys_key(slug), job)


def delete_entry(slug, entry_id):
    """Remove one stream entry. Returns how many Redis deleted (0 when it was already gone)."""
    if not _ENTRY_ID.match(str(entry_id or "")):
        raise LogValidationError("That is not a log entry id.")
    with _redis() as client:
        key = stream_key(slug)
        rows = client.xrange(key, min=entry_id, max=entry_id)
        removed = int(client.xdel(key, entry_id) or 0)
        _forget_entry(client, slug, entry_id, rows[0][1] if rows else {})
        return removed


def clear_log_space(slug):
    """Delete the whole stream and its resolution indexes; returns how many entries it held."""
    with _redis() as client:
        key = stream_key(slug)
        jobs = client.smembers(open_keys_key(slug))
        count = client.xlen(key)
        client.delete(key, resolved_key(slug), rev_key(slug), open_keys_key(slug), *[open_key(slug, job) for job in jobs])
    _last_trim.pop(stream_key(slug), None)
    return int(count or 0)


# -- reading --------------------------------------------------------------------------


def id_to_datetime(entry_id):
    try:
        ms = int(str(entry_id).split("-", 1)[0])
    except ValueError:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=dt_timezone.utc)


def _parse_marker(marker):
    """`<resolver id>|<unix seconds>|<auto|manual>` → (resolver id, iso timestamp, how)."""
    resolver, _, rest = str(marker or "").partition("|")
    ts, _, how = rest.partition("|")
    resolved_at = ""
    try:
        resolved_at = datetime.fromtimestamp(int(ts), tz=dt_timezone.utc).isoformat()
    except (TypeError, ValueError):
        resolved_at = ""
    return resolver, resolved_at, how if how in ("auto", "manual") else ""


def _entry(entry_id, fields, marker=None):
    received = id_to_datetime(entry_id)
    resolver, resolved_at, how = _parse_marker(marker) if marker else ("", "", "")
    return {
        "id": entry_id,
        "log": fields.get("log", ""),
        "date": fields.get("date") or (received.isoformat() if received else ""),
        "severity": fields.get("severity") or DEFAULT_SEVERITY,
        "appname": fields.get("appname", ""),
        "function": fields.get("function", ""),
        "subfunction": fields.get("subfunction", ""),
        "key": fields.get("key") or "",
        "resolved": bool(marker),
        "resolved_at": resolved_at,
        "resolved_by": how,
        "resolved_by_id": resolver,
        "received_at": received.isoformat() if received else "",
    }


def format_entry_line(entry):
    """`time severity appname function subfunction | message`; empty tags are left out, the order never changes."""
    head = [entry.get("date") or entry.get("received_at") or "", entry.get("severity") or DEFAULT_SEVERITY]
    head += [entry[field] for field in TAG_FIELDS if entry.get(field)]
    message = (entry.get("log") or "").replace("\n", "\n    ")
    return f"{' '.join(part for part in head if part)} | {message}"


def entry_datetime(entry):
    """The entry's own `date` as an aware datetime (falls back to when LabLog received it)."""
    try:
        return parse_timestamp(entry["date"])
    except LogValidationError:
        return id_to_datetime(entry["id"])


def _bound(value, *, end):
    """A date filter as an aware datetime; a bare date covers that whole (local) day. None when blank."""
    if value in (None, ""):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        day = value
    else:
        text = str(value).strip()
        try:
            day = date.fromisoformat(text) if len(text) == 10 else None
        except ValueError as exc:
            raise LogValidationError(f"Use YYYY-MM-DD or an ISO-8601 timestamp for the date range (got '{value}').") from exc
        if day is None:
            moment = parse_timestamp(text, "from" if not end else "to")
            return moment + timedelta(microseconds=1) if end else moment
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    return start + timedelta(days=1) if end else start


def parse_severities(value):
    """`error` or `warning,error` → a set; None for all."""
    if value in (None, "", "all"):
        return None
    items = value if isinstance(value, (list, tuple, set)) else str(value).split(",")
    return {normalize_severity(item) for item in items if str(item).strip()} or None


def clamp_limit(value, default=DEFAULT_READ_LIMIT, maximum=MAX_READ_LIMIT):
    try:
        number = int(value) if value not in (None, "") else default
    except (TypeError, ValueError) as exc:
        raise LogValidationError("`limit` must be an integer.") from exc
    return max(1, min(maximum, number))


def _unresolved_only(value):
    return str(value or "").strip().lower() in ("1", "true", "yes")


def read_logs(slug, *, limit=DEFAULT_READ_LIMIT, severity=None, appname=None, function=None, subfunction=None,
              q=None, date_from=None, date_to=None, unresolved=None):
    """
    Newest-first entries matching every filter (tags match exactly, ignoring case; `q` searches the message
    and tags). Returns {"entries", "total" (XLEN), "scanned", "complete"}; `complete` is False when the
    scan stopped at MAX_SCAN before reaching the start of the stream.
    """
    limit = clamp_limit(limit)
    severities = parse_severities(severity)
    tags = {field: str(value).strip().lower() for field, value in
            (("appname", appname), ("function", function), ("subfunction", subfunction)) if str(value or "").strip()}
    needle = str(q or "").strip().lower()
    start, end = _bound(date_from, end=False), _bound(date_to, end=True)
    hide_resolved = _unresolved_only(unresolved)
    filtering = bool(severities or tags or needle or start or end or hide_resolved)

    def matches(entry):
        if severities and entry["severity"] not in severities:
            return False
        if any(entry[field].lower() != value for field, value in tags.items()):
            return False
        if needle and not any(needle in entry[field].lower() for field in ("log", *TAG_FIELDS)):
            return False
        if hide_resolved and entry["resolved"]:
            return False
        if start or end:
            moment = entry_datetime(entry)
            if moment is None or (start and moment < start) or (end and moment >= end):
                return False
        return True

    key = stream_key(slug)
    entries, scanned, upper, exhausted = [], 0, "+", False
    with _redis() as client:
        total = int(client.xlen(key) or 0)
        markers = client.hgetall(resolved_key(slug))
        while len(entries) < limit and scanned < MAX_SCAN:
            count = SCAN_BATCH if filtering else limit - len(entries)
            batch = client.xrevrange(key, max=upper, min="-", count=count)
            for entry_id, fields in batch:
                scanned += 1
                entry = _entry(entry_id, fields, markers.get(entry_id))
                if matches(entry):
                    entries.append(entry)
                    if len(entries) >= limit:
                        break
            if len(batch) < count:
                exhausted = True
                break
            upper = f"({batch[-1][0]}"
    return {"entries": entries, "total": total, "scanned": scanned, "complete": exhausted or scanned >= total}


def stream_stamp(slug):
    """`<latest id>:<length>` plus `:<rev>` once a manual resolve has changed the stream without a new id."""
    key = stream_key(slug)
    with _redis() as client:
        pipe = client.pipeline(transaction=False)
        pipe.xrevrange(key, max="+", min="-", count=1)
        pipe.xlen(key)
        pipe.get(rev_key(slug))
        latest, length, rev = pipe.execute()
    stamp = f"{latest[0][0] if latest else '0-0'}:{int(length or 0)}"
    if int(rev or 0):
        stamp += f":{int(rev)}"
    return stamp


def open_failure_counts(slugs):
    """{slug: unresolved warning/error/critical entries that carry a key}. Keyless errors are not counted."""
    slugs = list(slugs)
    if not slugs:
        return {}
    with _redis() as client:
        pipe = client.pipeline(transaction=False)
        for slug in slugs:
            pipe.smembers(open_keys_key(slug))
        key_sets = pipe.execute()
        pipe = client.pipeline(transaction=False)
        owners = []
        for slug, jobs in zip(slugs, key_sets):
            for job in jobs or []:
                pipe.scard(open_key(slug, job))
                owners.append(slug)
        counts = {slug: 0 for slug in slugs}
        if owners:
            for slug, size in zip(owners, pipe.execute()):
                counts[slug] += int(size or 0)
        return counts


def resolve_entry(slug, entry_id):
    """Mark one entry resolved by hand. None when that id is not in the stream. Already resolved is unchanged."""
    return _set_resolution(slug, entry_id, resolve=True)


def unresolve_entry(slug, entry_id):
    """Clear a manual or automatic resolution. None when that id is not in the stream. Already open is unchanged."""
    return _set_resolution(slug, entry_id, resolve=False)


def _set_resolution(slug, entry_id, *, resolve):
    if not _ENTRY_ID.match(str(entry_id or "")):
        raise LogValidationError("That is not a log entry id.")
    with _redis() as client:
        rows = client.xrange(stream_key(slug), min=entry_id, max=entry_id)
        if not rows:
            return None
        fields = rows[0][1] or {}
        marker = client.hget(resolved_key(slug), entry_id)
        if (resolve and marker) or (not resolve and not marker):
            return _entry(entry_id, fields, marker)
        job = fields.get("key") or ""
        failure = (fields.get("severity") or "") in FAILURE_SEVERITIES
        if resolve:
            marker = f"|{int(time.time())}|manual"
            client.hset(resolved_key(slug), entry_id, marker)
            if job and failure:
                bucket = open_key(slug, job)
                client.srem(bucket, entry_id)
                if client.scard(bucket) == 0:
                    client.delete(bucket)
                    client.srem(open_keys_key(slug), job)
        else:
            client.hdel(resolved_key(slug), entry_id)
            marker = None
            if job and failure:
                client.sadd(open_key(slug, job), entry_id)
                client.sadd(open_keys_key(slug), job)
        client.incr(rev_key(slug))
        return _entry(entry_id, fields, marker)


def stream_lengths(slugs):
    """{slug: XLEN} in one round trip; raises RedisUnavailable."""
    slugs = list(slugs)
    if not slugs:
        return {}
    with _redis() as client:
        pipe = client.pipeline(transaction=False)
        for slug in slugs:
            pipe.xlen(stream_key(slug))
        return {slug: int(n or 0) for slug, n in zip(slugs, pipe.execute())}


def severity_history(slugs):
    """
    One pass over each stream: {"totals": Counter, "by_day": {date: Counter}, "days": set}.
    An entry's own `date` decides the day (local); a missing or unreadable date uses when it was received.
    """
    slugs = list(slugs)
    totals, by_day = Counter(), defaultdict(Counter)
    if not slugs:
        return {"totals": totals, "by_day": by_day, "days": set()}
    with _redis() as client:
        pipe = client.pipeline(transaction=False)
        for slug in slugs:
            pipe.xrange(stream_key(slug), min="-", max="+")
        streams = pipe.execute()
    for entries in streams:
        for entry_id, fields in entries or []:
            fields = fields or {}
            severity = str(fields.get("severity") or DEFAULT_SEVERITY).strip().lower() or DEFAULT_SEVERITY
            totals[severity] += 1
            moment = None
            raw = fields.get("date")
            if raw not in (None, ""):
                try:
                    moment = parse_timestamp(raw)
                except LogValidationError:
                    moment = None
            if moment is None:
                moment = id_to_datetime(entry_id)
            if moment is None:
                continue
            by_day[timezone.localtime(moment).date()][severity] += 1
    return {"totals": totals, "by_day": by_day, "days": set(by_day)}


def stream_severity_counts(slugs):
    """
    {slug: [(severity, count), ...]} for every entry currently in the stream, highest severity first.
    A missing `severity` counts as info. Severities with no entries are left out. One pipelined round trip.
    """
    slugs = list(slugs)
    if not slugs:
        return {}
    with _redis() as client:
        pipe = client.pipeline(transaction=False)
        for slug in slugs:
            pipe.xrange(stream_key(slug), min="-", max="+")
        streams = pipe.execute()
    counts = {}
    for slug, entries in zip(slugs, streams):
        tally = {}
        for _entry_id, fields in entries or []:
            severity = str((fields or {}).get("severity") or DEFAULT_SEVERITY).strip().lower() or DEFAULT_SEVERITY
            tally[severity] = tally.get(severity, 0) + 1
        ordered = [(severity, tally[severity]) for severity in reversed(SEVERITIES) if tally.get(severity)]
        ordered += [(severity, tally[severity]) for severity in sorted(tally) if severity not in SEVERITIES]
        counts[slug] = ordered
    return counts


def stream_stats(slugs):
    """
    {slug: {"entries", "memory_bytes", "oldest", "newest"}} for System → Redis, in one pipelined round trip.
    `memory_bytes` (MEMORY USAGE … SAMPLES 0) and the times are None when the stream doesn't exist yet.
    """
    slugs = list(slugs)
    with _redis() as client:
        if not slugs:
            client.ping()
            return {}
        pipe = client.pipeline(transaction=False)
        for slug in slugs:
            key = stream_key(slug)
            pipe.xlen(key)
            pipe.memory_usage(key, samples=0)
            pipe.xrange(key, min="-", max="+", count=1)
            pipe.xrevrange(key, max="+", min="-", count=1)
        # A per-command error (e.g. a server without MEMORY) shows as a dash; a dead connection still raises.
        results = [None if isinstance(r, Exception) else r for r in pipe.execute(raise_on_error=False)]
    stats = {}
    for index, slug in enumerate(slugs):
        length, memory, oldest, newest = results[index * 4:index * 4 + 4]
        stats[slug] = {
            "entries": int(length or 0),
            "memory_bytes": int(memory) if memory is not None else None,
            "oldest": id_to_datetime(oldest[0][0]) if oldest else None,
            "newest": id_to_datetime(newest[0][0]) if newest else None,
        }
    return stats


def redis_url_label(url=None):
    """REDIS_URL with any password masked, e.g. `redis://:***@redis.example:6379/0`; "" when unset."""
    url = settings.REDIS_URL if url is None else url
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{parts.username or ''}:***@{host}{f':{parts.port}' if parts.port else ''}"
    return urlunsplit(parts._replace(netloc=netloc))


def stream_info(slugs):
    """{slug: {"length", "oldest", "newest"}} (datetimes from stream IDs) for the rotation page."""
    info = {}
    with _redis() as client:
        for slug in slugs:
            key = stream_key(slug)
            oldest = client.xrange(key, min="-", max="+", count=1)
            newest = client.xrevrange(key, max="+", min="-", count=1)
            info[slug] = {
                "length": int(client.xlen(key) or 0),
                "oldest": id_to_datetime(oldest[0][0]) if oldest else None,
                "newest": id_to_datetime(newest[0][0]) if newest else None,
            }
    return info


def delete_stream(slug):
    """Best effort: drop a deleted space's stream; returns False when Redis is unavailable."""
    try:
        clear_log_space(slug)
    except LogError:
        return False
    return True


# -- examples -------------------------------------------------------------------------


def examples(url, *, appname=""):
    """Ready-to-paste curl / requests / urllib snippets that post one entry to `url` (no auth header needed)."""
    app = appname or "my-script"
    curl = f"""curl -sS -X POST '{url}' \\
  -H 'Content-Type: application/json' \\
  --data @- <<EOF
{{"log": "Backup completed in 42s", "date": "$(date -u +%Y-%m-%dT%H:%M:%SZ)", "severity": "success", "appname": "{app}", "function": "run_backup", "subfunction": "verify_chunks"}}
EOF"""
    requests_snippet = f"""import datetime

import requests

LABLOG_URL = "{url}"


def lablog(log, severity="info", function="", subfunction="", appname="{app}"):
    \"\"\"Send one entry to LabLog; severity: debug, info, success, warning, error or critical.\"\"\"
    payload = {{
        "log": log,
        "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "severity": severity,
        "appname": appname,
        "function": function,
        "subfunction": subfunction,
    }}
    response = requests.post(LABLOG_URL, json=payload, timeout=5)
    response.raise_for_status()
    return response.json()["id"]


lablog("Backup completed in 42s", severity="success", function="run_backup", subfunction="verify_chunks")"""
    urllib_snippet = f"""import datetime
import json
import urllib.request

LABLOG_URL = "{url}"


def lablog(log, severity="info", function="", subfunction="", appname="{app}"):
    \"\"\"Send one entry to LabLog using only the standard library; severity as in the requests example.\"\"\"
    payload = {{
        "log": log,
        "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "severity": severity,
        "appname": appname,
        "function": function,
        "subfunction": subfunction,
    }}
    request = urllib.request.Request(
        LABLOG_URL,
        data=json.dumps(payload).encode(),
        headers={{"Content-Type": "application/json"}},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)["id"]


lablog("Backup completed in 42s", severity="success", function="run_backup", subfunction="verify_chunks")"""
    batch_url = f"{url.rstrip('/')}/batch/"
    marker = "/hooks/logs/"
    if marker in url:
        base, _, rest = url.partition(marker)
        hook_slug = rest.strip("/").split("/", 1)[0]
        base_url = base.rstrip("/")
    else:
        base_url, hook_slug = url.rstrip("/"), "your-slug"
    curl_batch = f"""curl -sS -X POST '{batch_url}' \\
  -H 'Content-Type: application/json' \\
  --data @- <<EOF
[{{"log": "Backup started", "severity": "info", "appname": "{app}", "function": "run_backup"}},
 {{"log": "Backup completed in 42s", "severity": "success", "appname": "{app}", "function": "run_backup", "subfunction": "verify_chunks"}}]
EOF"""
    python_batch = f"""import json
import urllib.request

BATCH_URL = "{batch_url}"

entries = [
    {{"log": "Backup started", "severity": "info", "appname": "{app}", "function": "run_backup"}},
    {{"log": "Backup completed in 42s", "severity": "success", "appname": "{app}", "function": "run_backup", "subfunction": "verify_chunks"}},
]
request = urllib.request.Request(
    BATCH_URL, data=json.dumps(entries).encode(), headers={{"Content-Type": "application/json"}}, method="POST"
)
with urllib.request.urlopen(request, timeout=5) as response:
    print(json.load(response))  # {{"accepted": 2, "rejected": [], "ids": [...]}}"""
    client_snippet = f"""from lablog_logger import LabLogger  # clients/lablog_logger.py, stdlib only

log = LabLogger("{base_url}", "{hook_slug}", appname="{app}")
log.info("Backup started", function="run_backup")
log.success("Backup completed in 42s", function="run_backup", subfunction="verify_chunks", key="backup:db")
log.flush()"""
    return [
        {"key": "curl", "label": "curl", "code": curl},
        {"key": "requests", "label": "Python · requests", "code": requests_snippet},
        {"key": "urllib", "label": "Python · urllib (stdlib)", "code": urllib_snippet},
        {"key": "curl-batch", "label": "curl · batch", "code": curl_batch},
        {"key": "python-batch", "label": "Python · batch", "code": python_batch},
        {"key": "client", "label": "Python · LabLogger", "code": client_snippet},
    ]
