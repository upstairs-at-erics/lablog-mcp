"""
What the System page reports: environment, host and the SQLite database (as in grocery_project, trimmed
to SQLite only). Every probe is best-effort; a value that can't be read is None and shows as a dash.
"""

import json
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import django
from django.conf import settings
from django.db import DatabaseError, connection
from django.utils import timezone
from django.utils.html import format_html

from changelog.models import (
    ApiToken,
    Brief,
    BriefNote,
    Category,
    ChangeEntry,
    LogRetentionSetting,
    LogSpace,
    LogStreamSnapshot,
    Milestone,
    Project,
    Prompt,
    PromptVersion,
    SystemSnapshot,
)
from changelog.services import logs
from changelog.services.charts import series_style, time_series_multi_svg, time_series_svg

SUBPROCESS_TIMEOUT_SECONDS = 1
HISTORY_DAYS = 60
SNAPSHOT_RETENTION = timedelta(days=400)
TIGHT_SHARE = 0.15  # warn when less than this share of memory or disk is free


# -- environment ----------------------------------------------------------------------


def under_base(path):
    if not path:
        return ""
    text = os.path.abspath(str(path))
    rel = os.path.relpath(text, os.path.abspath(settings.BASE_DIR))
    if rel == ".":
        return "<BASE_DIR>"
    return text if rel.startswith("..") else f"<BASE_DIR>/{rel}"


def get_environment():
    return {
        "django_version": django.get_version(),
        "python_version": platform.python_version(),
        "base_dir": str(settings.BASE_DIR),
        "venv": under_base(sys.prefix),
        "debug": settings.DEBUG,
        "language": settings.LANGUAGE_CODE,
        "time_zone": settings.TIME_ZONE,
        "static_url": settings.STATIC_URL,
        "allowed_hosts": ", ".join(settings.ALLOWED_HOSTS),
        "dotenv": (Path(settings.BASE_DIR) / ".env").exists(),
    }


# -- host -----------------------------------------------------------------------------


def _read(path):
    try:
        return Path(path).read_text().strip().replace("\x00", "")
    except OSError:
        return None


def _run(*command):
    try:
        return subprocess.run(
            command, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_SECONDS, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def duration_label(seconds):
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def percent(used, total):
    return min(100.0, round(100 * used / total, 1)) if total else 0.0


def size_label(n_bytes):
    if n_bytes is None:
        return None
    if n_bytes >= 1024**3:
        return f"{n_bytes / 1024**3:.1f} GB"
    if n_bytes >= 1024**2:
        return f"{n_bytes / 1024**2:.1f} MB"
    if n_bytes >= 1024:
        return f"{n_bytes / 1024:.0f} KB"
    return f"{n_bytes} B"


def _cpu():
    fields = {}
    for line in (_run("lscpu") or "").splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    name = " ".join(part for part in (fields.get("Vendor ID"), fields.get("Model name")) if part)
    if not name:
        for line in (_read("/proc/cpuinfo") or "").splitlines():
            if line.lower().startswith("model name"):
                name = line.split(":", 1)[1].strip()
                break
    max_khz = _read("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    speed = f" {int(max_khz) / 1_000_000:.1f} GHz" if max_khz and max_khz.isdigit() else ""
    return f"{name or platform.processor() or '?'} @ {os.cpu_count() or '?'}x{speed}"


def _os_name():
    try:
        return platform.freedesktop_os_release().get("PRETTY_NAME") or platform.system()
    except OSError:
        return platform.system()


def _address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("1.1.1.1", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def _tailscale():
    raw = _run("tailscale", "status", "--json")
    if not raw:
        return None
    try:
        me = json.loads(raw).get("Self") or {}
    except ValueError:
        return None
    ips = me.get("TailscaleIPs") or []
    ip = next((a for a in ips if "." in a), ips[0] if ips else None)
    name = (me.get("DNSName") or "").rstrip(".")
    return f"{ip} ({name})" if ip and name else ip


def _temperature():
    raw = _read("/sys/class/thermal/thermal_zone0/temp")
    return f"{int(raw) / 1000:.1f} °C" if raw and raw.lstrip("-").isdigit() else None


def _load():
    try:
        averages = os.getloadavg()
    except OSError:
        return None
    cpus = os.cpu_count() or 1
    return [
        {"label": label, "value": f"{value:.2f}", "pct": min(100, round(100 * value / cpus)), "tight": value > cpus}
        for label, value in zip(("1m", "5m", "15m"), averages)
    ]


def _memory():
    info = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        key, _, value = line.partition(":")
        if value.strip():
            info[key] = int(value.split()[0])
    total = info.get("MemTotal")
    if not total:
        return None
    available = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - available)
    mb = lambda kb: round(kb / 1024)  # noqa: E731
    return {
        "used": mb(used),
        "total": mb(total),
        "available": mb(available),
        "cache": mb(info.get("Cached", 0) + info.get("Buffers", 0)),
        "pct": percent(used, total),
        "tight": available < total * TIGHT_SHARE,
    }


def _disk(path, label):
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {
        "label": label,
        "used": size_label(usage.used),
        "total": size_label(usage.total),
        "free": size_label(usage.free),
        "pct": percent(usage.used, usage.total),
        "tight": usage.free < usage.total * TIGHT_SHARE,
    }


def _disks():
    return [disk for disk in (_disk("/", "Disk"),) if disk]


def _swap():
    """Swap from /proc/meminfo, in the same used / total (free) shape as a disk."""
    info = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        key, _, value = line.partition(":")
        if key in {"SwapTotal", "SwapFree"} and value.strip():
            info[key] = int(value.split()[0])
    total = info.get("SwapTotal")
    if total is None:
        return None
    free = info.get("SwapFree", 0)
    used = max(0, total - free)
    return {
        "used": size_label(used * 1024),
        "total": size_label(total * 1024),
        "free": size_label(free * 1024),
        "pct": percent(used, total),
        "tight": bool(total) and free < total * TIGHT_SHARE,
        "present": total > 0,
    }


def _uptime():
    raw = _read("/proc/uptime")
    return duration_label(float(raw.split()[0])) if raw else None


def get_host():
    uname = platform.uname()
    return {
        "node": uname.node,
        "model": _read("/proc/device-tree/model") or uname.machine,
        "machine": uname.machine,
        "cpu": _cpu(),
        "address": _address(),
        "tailscale": _tailscale(),
        "os": _os_name(),
        "kernel": uname.release,
        "temperature": _temperature(),
        "load": _load(),
        "memory": _memory(),
        "swap": _swap(),
        "disks": _disks(),
        "uptime": _uptime(),
    }


# -- database -------------------------------------------------------------------------


def db_path():
    return Path(settings.DATABASES["default"]["NAME"])


def db_size_bytes():
    """Main file plus WAL and shared-memory files, since WAL mode keeps recent writes outside the main file."""
    path = db_path()
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(f"{path}{suffix}")
        except OSError:
            pass
    return total


def row_counts():
    return {
        "projects": Project.objects.count(),
        "categories": Category.objects.count(),
        "changes": ChangeEntry.objects.count(),
        "briefs": Brief.objects.count(),
        "notes": BriefNote.objects.count(),
        "prompts": Prompt.objects.count(),
        "prompt_versions": PromptVersion.objects.count(),
        "milestones": Milestone.objects.count(),
        "tokens": ApiToken.objects.count(),
    }


TOP_TABLES = 8
# dbstat lists indexes separately; sqlite_master.tbl_name folds each index into its table.
DBSTAT_SQL = (
    "SELECT m.tbl_name, SUM(d.pgsize) FROM dbstat AS d JOIN sqlite_master AS m ON m.name = d.name "
    "GROUP BY m.tbl_name"
)


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _dbstat_sizes(cursor):
    """{table: bytes incl. its indexes} from SQLite's dbstat virtual table, or None when it isn't compiled in."""
    try:
        cursor.execute(DBSTAT_SQL)
    except DatabaseError:
        return None
    return {name: int(size or 0) for name, size in cursor.fetchall()}


def table_sizes():
    """
    Every table in the database, largest first: name, exact row count and, when dbstat is available,
    bytes on disk (table plus indexes) and share of the database file. Without dbstat, sizes are None
    and the list is ordered by row count.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        names = [row[0] for row in cursor.fetchall()]
        sizes = _dbstat_sizes(cursor)
        cursor.execute("PRAGMA page_count")
        page_count = cursor.fetchone()[0]
        cursor.execute("PRAGMA page_size")
        total = page_count * cursor.fetchone()[0]
        tables = []
        for name in names:
            cursor.execute(f"SELECT COUNT(*) FROM {_quote(name)}")
            size = sizes.get(name, 0) if sizes is not None else None
            tables.append({
                "name": name,
                "rows": cursor.fetchone()[0],
                "bytes": size,
                "size": size_label(size),
                "pct": percent(size, total) if size is not None else None,
            })
    tables.sort(key=lambda t: (t["bytes"] if sizes is not None else t["rows"], t["rows"]), reverse=True)
    return {"source": "dbstat" if sizes is not None else "row_count", "total_bytes": total, "tables": tables}


def get_database():
    info = {
        "ok": False,
        "engine": "SQLite",
        "path": str(db_path()),
        "path_label": under_base(db_path()),
        "sqlite_version": sqlite3.sqlite_version,
        "size_bytes": db_size_bytes(),
        "size": None,
        "journal_mode": None,
        "foreign_keys": None,
        "page_size": None,
        "page_count": None,
        "freelist": None,
        "integrity": None,
        "ping_ms": None,
        "error": None,
        "counts": {},
        "table_sizes": None,
        "top_tables": [],
    }
    info["size"] = size_label(info["size_bytes"])
    try:
        start = time.monotonic()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            info["ping_ms"] = round((time.monotonic() - start) * 1000, 1)
            for pragma in ("journal_mode", "foreign_keys", "page_size", "page_count", "freelist_count"):
                cursor.execute(f"PRAGMA {pragma}")
                row = cursor.fetchone()
                info["freelist" if pragma == "freelist_count" else pragma] = row[0] if row else None
            cursor.execute("PRAGMA quick_check")
            row = cursor.fetchone()
            info["integrity"] = row[0] if row else None
        info["counts"] = row_counts()
        info["table_sizes"] = table_sizes()
        info["top_tables"] = info["table_sizes"]["tables"][:TOP_TABLES]
        info["ok"] = True
    except Exception as exc:  # noqa: BLE001 - the page must render even if the DB is broken
        info["error"] = str(exc)
    info["wal"] = str(info["journal_mode"]).lower() == "wal"
    return info


# -- snapshots ------------------------------------------------------------------------


def record_snapshot(force=False):
    """
    At most one SystemSnapshot per clock hour (unless forced), pruning those older than
    SNAPSHOT_RETENTION. Returns the snapshot taken, or None when this hour already has one.
    """
    now = timezone.now()
    if not force and SystemSnapshot.objects.filter(recorded_at__gte=now.replace(minute=0, second=0, microsecond=0)).exists():
        return None
    SystemSnapshot.objects.filter(recorded_at__lt=now - SNAPSHOT_RETENTION).delete()
    return SystemSnapshot.objects.create(
        db_size_bytes=db_size_bytes(),
        change_count=ChangeEntry.objects.count(),
        brief_count=Brief.objects.count(),
        note_count=BriefNote.objects.count(),
    )


def history(days=HISTORY_DAYS):
    since = timezone.now() - timezone.timedelta(days=days)
    return list(SystemSnapshot.objects.filter(recorded_at__gte=since).order_by("recorded_at"))


def size_unit(n_bytes):
    """("MB", bytes per MB) once there's a megabyte to show, else ("KB", 1024)."""
    return ("MB", 1024**2) if n_bytes >= 1024**2 else ("KB", 1024)


def span_label(delta):
    """`5 hours` or `3 days`, rounded to the nearest hour or day."""
    hours = round(delta.total_seconds() / 3600)
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    days = round(hours / 24)
    return f"{days} days"


def size_history(snapshots):
    """The Database tab's size chart: SystemSnapshot.db_size_bytes over time, in KB or MB to suit."""
    points = [(s.recorded_at, s.db_size_bytes) for s in snapshots]
    sizes = [size for _moment, size in points]
    unit, scale = size_unit(max(sizes, default=0))
    chart = ""
    if len(points) > 1:
        chart = time_series_svg(
            [(moment, size / scale) for moment, size in points], unit=unit, label="Database size over time"
        )
    return {
        "chart": chart,
        "samples": len(points),
        "unit": unit,
        "latest": size_label(sizes[-1]) if sizes else None,
        "low": size_label(min(sizes)) if sizes else None,
        "high": size_label(max(sizes)) if sizes else None,
        "first": points[0][0] if points else None,
        "last": points[-1][0] if points else None,
        "span": span_label(points[-1][0] - points[0][0]) if points else "",
    }


# -- Redis (Logger streams) -----------------------------------------------------------


def _hour_start(moment):
    return moment.replace(minute=0, second=0, microsecond=0)


def memory_label(n_bytes):
    """`812.0 KB` / `3.4 MB` (the size charts' unit choice); None when unknown."""
    if n_bytes is None:
        return None
    unit, scale = size_unit(n_bytes)
    return f"{n_bytes / scale:.1f} {unit}"


def record_stream_snapshots(force=False, stats=None):
    """
    At most one LogStreamSnapshot per log space per clock hour (unless forced), pruning those older than
    SNAPSHOT_RETENTION. `stats` is a logs.stream_stats() result to reuse; without it Redis is read, and a
    Redis that is down or unset records nothing. Returns the snapshots taken.
    """
    now = timezone.now()
    if not force and LogStreamSnapshot.objects.filter(recorded_at__gte=_hour_start(now)).exists():
        return []
    spaces = list(LogSpace.objects.only("pk", "slug"))
    if stats is None:
        try:
            stats = logs.stream_stats(space.slug for space in spaces)
        except logs.LogError:
            return []
    LogStreamSnapshot.objects.filter(recorded_at__lt=now - SNAPSHOT_RETENTION).delete()
    return LogStreamSnapshot.objects.bulk_create([
        LogStreamSnapshot(log_space=space, entries=stats[space.slug]["entries"],
                          memory_bytes=stats[space.slug]["memory_bytes"] or 0)
        for space in spaces if space.slug in stats
    ])


def stream_history(days=HISTORY_DAYS):
    since = timezone.now() - timezone.timedelta(days=days)
    return list(LogStreamSnapshot.objects.filter(recorded_at__gte=since).select_related("log_space").order_by("recorded_at"))


def redis_overview():
    """
    The Redis tab's Log Streams card: every log space (inactive ones too) with its stream's length, memory
    and first/last entry times, plus totals. `ok` is False with `error` set when Redis is down or unset.
    """
    spaces = list(LogSpace.objects.select_related("project"))
    info = {
        "ok": False,
        "error": "",
        "url": logs.redis_url_label(),
        "retention": LogRetentionSetting.load(),
        "rows": [],
        "stats": {},
        "total_entries": 0,
        "total_memory": None,
    }
    try:
        info["stats"] = logs.stream_stats(space.slug for space in spaces)
    except logs.LogError as exc:
        info["error"] = str(exc)
        return info
    total_entries = total_memory = 0
    for index, space in enumerate(spaces):
        stat = info["stats"][space.slug]
        color, dashed = series_style(index)
        total_entries += stat["entries"]
        total_memory += stat["memory_bytes"] or 0
        info["rows"].append({
            "space": space, **stat, "memory": memory_label(stat["memory_bytes"]), "color": color, "dashed": dashed,
        })
    info.update(ok=True, total_entries=total_entries, total_memory=memory_label(total_memory))
    return info


STREAM_SORTS = ("stream", "project", "entries", "memory", "oldest", "newest")


def sort_stream_rows(rows, sort):
    """Order the Redis tab's stream rows. Blank memory and dates stay at the bottom either way."""
    text = (sort or "").strip()
    descending = text.startswith("-")
    column = text[1:] if descending else text
    if column not in STREAM_SORTS:
        return rows
    name = lambda row: row["space"].name.casefold()
    if column == "stream":
        return sorted(rows, key=name, reverse=descending)
    if column == "project":
        return sorted(rows, key=lambda row: (row["space"].project.name.casefold(), name(row)), reverse=descending)
    field = {"entries": "entries", "memory": "memory_bytes", "oldest": "oldest", "newest": "newest"}[column]
    known = [row for row in rows if row.get(field) is not None]
    unknown = [row for row in rows if row.get(field) is None]
    known.sort(key=lambda row: (row[field], name(row)), reverse=descending)
    return known + unknown


def stream_growth(snapshots):
    """The Redis tab's growth chart: each visible log space's stream memory over time, one shared KB/MB unit.

    Hidden spaces (the perf-check self-test) are left out, including from the scale, so that line cannot
    flatten the streams created in Logger.
    """
    snapshots = [snapshot for snapshot in snapshots if not snapshot.log_space.is_hidden]
    order = {pk: index for index, pk in enumerate(LogSpace.objects.values_list("pk", flat=True))}
    by_space = {}
    for snapshot in snapshots:
        by_space.setdefault(snapshot.log_space_id, (snapshot.log_space, []))[1].append(
            (snapshot.recorded_at, snapshot.memory_bytes)
        )
    unit, scale = size_unit(max((s.memory_bytes for s in snapshots), default=0))
    series = []
    for pk, (space, points) in sorted(by_space.items(), key=lambda item: order.get(item[0], len(order))):
        color, dashed = series_style(order.get(pk, 0))
        series.append({
            "label": space.name, "color": color, "dashed": dashed,
            "points": [(moment, size / scale) for moment, size in points],
        })
    hours = sorted({_hour_start(s.recorded_at) for s in snapshots})
    chart = ""
    if len(hours) > 1:
        chart = time_series_multi_svg(series, height=120, unit=unit, label="Log stream memory over time")
    return {
        "chart": chart,
        "samples": len(hours),
        "unit": unit,
        "streams": len(series),
        "span": span_label(snapshots[-1].recorded_at - snapshots[0].recorded_at) if snapshots else "",
    }


def _number(value):
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"


def sparkline_svg(values, width=96, height=22):
    """A tiny trend line; hovering shows the recent values (same drawing as grocery_project)."""
    points = [float(v) for v in values]
    if not points:
        return ""
    if len(points) == 1:
        points = points * 2
    low, high = min(points), max(points)
    span = (high - low) or 1
    step = width / (len(points) - 1)
    coords = " ".join(
        f"{i * step:.1f},{height - 2 - (v - low) / span * (height - 4):.1f}" for i, v in enumerate(points)
    )
    tip = " → ".join(_number(v) for v in points[-20:])
    return format_html(
        '<svg width="{}" height="{}" viewBox="0 0 {} {}" role="img" aria-label="{}"><title>{}</title>'
        '<polyline fill="none" stroke="currentColor" stroke-width="1.5" points="{}"/></svg>',
        width, height, width, height, tip, tip, coords,
    )


SNAPSHOT_ROWS = [
    # (label, key in row_counts(), SystemSnapshot field)
    ("Changes", "changes", "change_count"),
    ("Briefs", "briefs", "brief_count"),
    ("Notes", "notes", "note_count"),
]


def snapshot_rows(database, snapshots):
    rows = []
    for label, key, field in SNAPSHOT_ROWS:
        series = [getattr(s, field) for s in snapshots]
        current = database["counts"].get(key, 0)
        if not series or series[-1] != current:
            series.append(current)
        rows.append({"label": label, "count": current, "spark": sparkline_svg(series)})
    sizes = [s.db_size_bytes / 1024 for s in snapshots]
    if not sizes or sizes[-1] != database["size_bytes"] / 1024:
        sizes.append(database["size_bytes"] / 1024)
    rows.append({"label": "DB size (KB)", "count": database["size"], "spark": sparkline_svg(sizes)})
    return rows


def status_summary():
    """The JSON shape served by GET /api/v1/system/status/."""
    database = get_database()
    host = get_host()
    env = get_environment()
    return {
        "platform": {
            "django": env["django_version"],
            "python": env["python_version"],
            "debug": env["debug"],
            "time_zone": env["time_zone"],
        },
        "host": {
            "node": host["node"],
            "model": host["model"],
            "os": host["os"],
            "kernel": host["kernel"],
            "uptime": host["uptime"],
            "memory": host["memory"],
            "swap": host["swap"],
            "disks": host["disks"],
        },
        "database": {
            "ok": database["ok"],
            "engine": database["engine"],
            "path": database["path"],
            "sqlite_version": database["sqlite_version"],
            "size_bytes": database["size_bytes"],
            "journal_mode": database["journal_mode"],
            "wal": database["wal"],
            "integrity": database["integrity"],
            "counts": database["counts"],
            "tables": {
                "source": (database["table_sizes"] or {}).get("source"),
                "total_bytes": (database["table_sizes"] or {}).get("total_bytes"),
                "top": [_table_json(t) for t in database["top_tables"]],
            },
            "error": database["error"],
        },
    }


def _table_json(table):
    return {key: table[key] for key in ("name", "rows", "bytes", "pct")}


def table_summary():
    """The JSON shape served by GET /api/v1/system/tables/: every table, largest first."""
    sizes = table_sizes()
    return {**sizes, "tables": [_table_json(t) for t in sizes["tables"]]}
