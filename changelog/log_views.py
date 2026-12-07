"""
AppLogs: the live log viewer (open, like every read page), log space setup and System → Log Rotation
(login required), and the ingest webhook scripts post to (addressed by the space's slug, no auth header).
"""

import calendar
import json
import time
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from changelog.focus import get_focused_project
from changelog.forms import LogRetentionForm, LogSpaceForm
from changelog.models import LogRetentionSetting, LogSpace
from changelog.services import jsonutil, logs, perf
from changelog.services.ingest_cache import get_space
from changelog.views import restore_or_remember

LOG_FILTER_KEYS = ["severity", "span", "appname", "function", "subfunction", "q", "date_from", "date_to", "limit", "unresolved"]
SETUP_SORTS = ("name", "project", "entries", "status")
SETUP_FILTER_KEY = "logs:setup"
ROTATION_SORTS = ("space", "project", "entries", "oldest", "newest", "trimmed")
ROTATION_SORT_KEY = "logs:rotation"
LOG_LIMIT_CHOICES = [100, 200, 500, 1000]
LIVE_INTERVAL_MS = 2000
HIGHLIGHT_MAX_CHARS = 200
TRIM_RESULT_SESSION_KEY = "lablog_log_trim_result"


def _scoped_spaces(project):
    qs = LogSpace.objects.visible().select_related("project")
    return qs.filter(project=project) if project else qs


def _valid_setup_sort(value):
    column = value[1:] if value.startswith("-") else value
    return value if column in SETUP_SORTS else ""


def _sort_link(current, column):
    """(href, icon class) — first click sorts ascending, the next click flips it."""
    if current == column:
        return f"?sort=-{column}", "bi-caret-up-fill"
    if current == f"-{column}":
        return f"?sort={column}", "bi-caret-down-fill"
    return f"?sort={column}", "bi-arrow-down-up opacity-25"


def _valid_rotation_sort(value):
    column = value[1:] if value.startswith("-") else value
    return value if column in ROTATION_SORTS else ""


def _mdi_sort_link(current, column):
    """(href, material icon). First click sorts ascending; the next click flips it."""
    if current == column:
        return f"?sort=-{column}", "sort-ascending"
    if current == f"-{column}":
        return f"?sort={column}", "sort-descending"
    return f"?sort={column}", "sort"


def _sorted_rotation_rows(rows, sort):
    """Missing counts and dates stay at the bottom either way."""
    sort = _valid_rotation_sort(sort)
    if not sort:
        return rows
    descending = sort.startswith("-")
    column = sort[1:] if descending else sort
    name = lambda row: row["space"].name.casefold()  # noqa: E731
    if column == "space":
        return sorted(rows, key=name, reverse=descending)
    if column == "project":
        return sorted(rows, key=lambda row: (row["space"].project.name.casefold(), name(row)), reverse=descending)

    def known_first(getter):
        known = [row for row in rows if getter(row) is not None]
        blank = [row for row in rows if getter(row) is None]
        known.sort(key=lambda row: (getter(row), name(row)), reverse=descending)
        return known + blank

    if column == "entries":
        return known_first(lambda row: row.get("length"))
    if column == "trimmed":
        return known_first(lambda row: row.get("trimmed"))
    return known_first(lambda row: row.get(column))


def _ordered_spaces(items, sort):
    """Sort the setup rows. Unknown entry counts stay at the bottom either way."""
    sort = _valid_setup_sort(sort)
    if not sort:
        return items
    descending = sort.startswith("-")
    column = sort[1:] if descending else sort

    def key(item):
        space = item["space"]
        name = space.name.casefold()
        if column == "project":
            return (space.project.name.casefold(), name)
        if column == "status":
            return (0 if space.is_active else 1, name)
        return name

    if column == "entries":
        known = [item for item in items if item["count"] is not None]
        unknown = [item for item in items if item["count"] is None]
        known.sort(key=lambda item: (item["count"], item["space"].name.casefold()), reverse=descending)
        return known + unknown
    return sorted(items, key=key, reverse=descending)


def _lengths(spaces):
    """({slug: XLEN}, error message or "")."""
    try:
        return logs.stream_lengths(space.slug for space in spaces), ""
    except logs.LogError as exc:
        return {}, str(exc)


def ingest_url(request, space):
    return request.build_absolute_uri(reverse("log_ingest", args=[space.slug]))


# -- viewer ---------------------------------------------------------------------------


def log_list(request):
    """`/logs/`: old Logger landing URL; the Log Spaces list is where each live log is opened from."""
    return redirect("log_setup")


JSON_PREVIEW_CHARS = 160


def _json_view(text):
    """{"preview", "pretty"} when a message is a JSON object or array, else None."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(value, (dict, list)):
        return None
    compact = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(compact) > JSON_PREVIEW_CHARS:
        compact = compact[:JSON_PREVIEW_CHARS - 1] + "…"
    return {"preview": compact, "pretty": json.dumps(value, ensure_ascii=False, indent=2)}


def log_view(request, slug):
    space = get_object_or_404(LogSpace.objects.select_related("project"), slug=slug)
    if restored := restore_or_remember(request, f"logs:{space.slug}", LOG_FILTER_KEYS, passthrough=["hl"]):
        return restored
    highlight = request.GET.get("hl", "")[:HIGHLIGHT_MAX_CHARS]
    project = get_focused_project(request)
    spaces = list(_scoped_spaces(project))
    if space not in spaces:
        spaces.insert(0, space)
    counts, redis_error = _lengths(spaces)
    filters = {key: request.GET.get(key, "").strip() for key in LOG_FILTER_KEYS}
    result, filter_error = {"entries": [], "total": counts.get(space.slug, 0), "complete": True}, ""
    filters["severity"] = filters["severity"].lower()
    if filters["severity"] not in ("", *logs.SEVERITIES):
        filter_error = f"`severity` must be one of {', '.join(logs.SEVERITIES)} (got '{filters['severity']}')."
        filters["severity"] = ""
    if filters["span"] not in ("", "today"):
        filters["span"] = ""
    # "Today" is remembered as the word, then resolved on each visit, so it still means the current day tomorrow.
    # A from/to range typed below the pills is the more specific choice and wins.
    read_filters = {key: value for key, value in filters.items() if key not in ("limit", "span")}
    day = "today" if filters["span"] == "today" and not filters["date_from"] and not filters["date_to"] else ""
    if day == "today":
        read_filters["date_from"] = read_filters["date_to"] = timezone.localdate().isoformat()
    if not redis_error and not filter_error:
        try:
            result = logs.read_logs(space.slug, **read_filters, limit=filters["limit"] or logs.DEFAULT_READ_LIMIT)
        except logs.LogValidationError as exc:
            filter_error = str(exc)
        except logs.LogError as exc:
            redis_error = str(exc)
    for entry in result["entries"]:
        entry["when"] = logs.entry_datetime(entry)
        entry["json"] = _json_view(entry["log"])
        entry["resolved_when"] = None
        if entry.get("resolved_at"):
            try:
                entry["resolved_when"] = logs.parse_timestamp(entry["resolved_at"])
            except logs.LogValidationError:
                entry["resolved_when"] = None
    return render(
        request,
        "changelog/log_view.html",
        {
            "project": project,
            "space": space,
            "spaces": [{"space": s, "count": counts.get(s.slug)} for s in spaces],
            "entries": result["entries"],
            "total": result["total"],
            "complete": result["complete"],
            "filters": filters,
            "day": day,
            "filtered": any(value for key, value in filters.items() if key not in ("limit", "span")) or day == "today",
            "severity_choices": ["", *logs.SEVERITIES],
            "highlight": highlight,
            "highlight_query": f"?{urlencode({'hl': highlight})}" if highlight else "",
            "limit_choices": LOG_LIMIT_CHOICES,
            "redis_error": redis_error,
            "filter_error": filter_error,
            "live_key": f"logs:{space.slug}",
            "live_interval": LIVE_INTERVAL_MS,
        },
    )


# -- setup ----------------------------------------------------------------------------


@never_cache
@login_required
def log_setup(request):
    if request.method == "GET":
        raw_sort = request.GET.get("sort", "")
        if "sort" in request.GET and not _valid_setup_sort(raw_sort.strip()):
            saved = dict(request.session.get(f"lablog_filters:{SETUP_FILTER_KEY}") or {})
            saved.pop("sort", None)
            if saved:
                request.session[f"lablog_filters:{SETUP_FILTER_KEY}"] = saved
            else:
                request.session.pop(f"lablog_filters:{SETUP_FILTER_KEY}", None)
            return redirect("log_setup")
        if restored := restore_or_remember(request, SETUP_FILTER_KEY, ["sort"]):
            return restored
    project = get_focused_project(request)
    edit_slug = request.POST.get("edit_slug", "").strip() if request.method == "POST" else ""
    describe_slug = request.POST.get("describe_slug", "").strip() if request.method == "POST" else ""
    open_edit = ""
    bound_edit = None
    if describe_slug:
        space = get_object_or_404(LogSpace, slug=describe_slug)
        space.description = request.POST.get("description", "")
        space.save(update_fields=["description", "updated_at"])
        messages.success(request, f"Saved the description for {space.name}.")
        return redirect("log_setup")
    if edit_slug:
        space = get_object_or_404(LogSpace, slug=edit_slug)
        bound_edit = LogSpaceForm(request.POST, instance=space, auto_id=f"edit_{space.slug}_%s")
        if bound_edit.is_valid():
            bound_edit.save()
            messages.success(request, f"Saved log space {space.name}.")
            return redirect("log_setup")
        open_edit = space.slug
        form = LogSpaceForm(initial={"project": project} if project else None)
        open_modal = False
    else:
        form = LogSpaceForm(request.POST or None, initial={"project": project} if project else None)
        open_modal = request.method == "POST"
        if request.method == "POST" and form.is_valid():
            space = form.save()
            messages.success(request, f"Created log space {space.name} (slug {space.slug}).")
            return redirect("log_setup")
    spaces = list(_scoped_spaces(project))
    counts, redis_error = _lengths(spaces)
    try:
        severities = logs.stream_severity_counts(space.slug for space in spaces)
    except logs.LogError:
        severities = {}
    try:
        open_failures = logs.open_failure_counts(space.slug for space in spaces) if not redis_error else {}
    except logs.LogError:
        open_failures = {}
    rows = []
    for s in spaces:
        edit_form = bound_edit if s.slug == open_edit else LogSpaceForm(instance=s, auto_id=f"edit_{s.slug}_%s")
        rows.append({
            "space": s,
            "count": counts.get(s.slug),
            "open_failures": None if redis_error else open_failures.get(s.slug, 0),
            "severities": severities.get(s.slug, []),
            "form": edit_form,
        })
    remembered = (request.session.get(f"lablog_filters:{SETUP_FILTER_KEY}") or {}).get("sort", "")
    sort = _valid_setup_sort(request.GET.get("sort", remembered).strip())
    sort_href, sort_icon = {}, {}
    for column in SETUP_SORTS:
        sort_href[column], sort_icon[column] = _sort_link(sort, column)
    return render(
        request,
        "changelog/log_setup.html",
        {
            "project": project,
            "form": form,
            "open_modal": open_modal,
            "open_edit": open_edit,
            "spaces": _ordered_spaces(rows, sort),
            "sort": sort,
            "sort_href": sort_href,
            "sort_icon": sort_icon,
            "redis_error": redis_error,
        },
    )


@never_cache
@login_required
def log_space_edit(request, slug):
    space = get_object_or_404(LogSpace.objects.select_related("project"), slug=slug)
    form = LogSpaceForm(request.POST or None, instance=space)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Saved log space {space.name}.")
        return redirect("log_space_edit", slug=space.slug)
    counts, redis_error = _lengths([space])
    url = ingest_url(request, space)
    return render(
        request,
        "changelog/log_space_form.html",
        {
            "space": space,
            "form": form,
            "count": counts.get(space.slug),
            "redis_error": redis_error,
            "ingest_url": url,
            "batch_url": f"{url}batch/",
            "api_ingest_url": request.build_absolute_uri(reverse("api:log-ingest", args=[space.slug])),
            "examples": logs.examples(url, appname=space.default_appname),
        },
    )


@login_required
@require_POST
def log_space_toggle(request, slug):
    space = get_object_or_404(LogSpace, slug=slug)
    space.is_active = not space.is_active
    space.save(update_fields=["is_active", "updated_at"])
    messages.success(request, f"Log space {space.name} {'enabled' if space.is_active else 'disabled'}.")
    return redirect(_safe_next(request, reverse("log_setup")))


def _safe_next(request, default):
    target = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return target
    return default


def _resolution_redirect(request, slug, entry_id, *, resolve):
    space = get_object_or_404(LogSpace, slug=slug)
    try:
        found = logs.resolve_entry(space.slug, entry_id) if resolve else logs.unresolve_entry(space.slug, entry_id)
    except logs.LogValidationError as exc:
        messages.error(request, str(exc))
    except logs.LogError as exc:
        messages.error(request, str(exc))
    else:
        if found is None:
            messages.error(request, "That log entry is no longer in the stream.")
    return redirect(_safe_next(request, reverse("log_view", args=[space.slug])))


@login_required
@require_POST
def log_entry_resolve(request, slug):
    return _resolution_redirect(request, slug, request.POST.get("entry", ""), resolve=True)


@login_required
@require_POST
def log_entry_unresolve(request, slug):
    return _resolution_redirect(request, slug, request.POST.get("entry", ""), resolve=False)


@login_required
@require_POST
def log_entry_drop(request, slug):
    """Remove one line from a log. The viewer stays on the same filters."""
    space = get_object_or_404(LogSpace, slug=slug)
    try:
        logs.delete_entry(space.slug, request.POST.get("entry", ""))
    except logs.LogValidationError as exc:
        messages.error(request, str(exc))
    except logs.LogError as exc:
        messages.error(request, str(exc))
    return redirect(_safe_next(request, reverse("log_view", args=[space.slug])))


@login_required
@require_POST
def log_space_clear(request, slug):
    space = get_object_or_404(LogSpace, slug=slug)
    try:
        removed = logs.clear_log_space(space.slug)
    except logs.LogError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Cleared {space.name}: removed {removed} entr{'y' if removed == 1 else 'ies'}.")
    return redirect(_safe_next(request, reverse("log_space_edit", args=[space.slug])))


@login_required
@require_POST
def log_space_trim(request, slug):
    space = get_object_or_404(LogSpace, slug=slug)
    try:
        removed = logs.trim_log_space(space.slug)
    except logs.LogError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Trimmed {space.name}: removed {removed} expired entr{'y' if removed == 1 else 'ies'}.")
    return redirect("log_space_edit", slug=space.slug)


@login_required
@require_POST
def log_space_delete(request, slug):
    space = get_object_or_404(LogSpace, slug=slug)
    if request.POST.get("empty_only"):
        try:
            length = logs.stream_lengths([space.slug]).get(space.slug, 0)
        except logs.LogError as exc:
            messages.error(request, str(exc))
            return redirect("log_setup")
        if length:
            messages.error(request, f"{space.name} still has entries, so it was not deleted.")
            return redirect("log_setup")
    space.delete()
    stream_note = "" if logs.delete_stream(space.slug) else " Redis was unavailable, so its stream was left in place."
    messages.success(request, f"Deleted log space {space.name}.{stream_note}")
    return redirect("log_setup")


# -- System → Log Rotation ------------------------------------------------------------


@never_cache
@login_required
def log_rotation(request):
    if request.method == "GET":
        raw_sort = request.GET.get("sort", "")
        if "sort" in request.GET and not _valid_rotation_sort(raw_sort.strip()):
            request.session.pop(f"lablog_filters:{ROTATION_SORT_KEY}", None)
            return redirect("log_rotation")
        if restored := restore_or_remember(request, ROTATION_SORT_KEY, ["sort"]):
            return restored
    setting = LogRetentionSetting.load()
    form = LogRetentionForm(request.POST or None, instance=setting)
    if request.method == "POST":
        if form.is_valid():
            form.save()
            messages.success(request, f"Saved: {setting}{'' if setting.auto_trim_enabled else ' (automatic trimming off)'}.")
            return redirect("log_rotation")
        messages.error(request, "Could not save those settings.")
    spaces = list(LogSpace.objects.select_related("project"))
    redis_error, info = "", {}
    try:
        info = logs.stream_info(space.slug for space in spaces)
    except logs.LogError as exc:
        redis_error = str(exc)
    trimmed = request.session.pop(TRIM_RESULT_SESSION_KEY, None) or {}
    rows = [{"space": s, **info.get(s.slug, {}), "trimmed": trimmed.get(s.slug)} for s in spaces]
    remembered = (request.session.get(f"lablog_filters:{ROTATION_SORT_KEY}") or {}).get("sort", "")
    sort = _valid_rotation_sort((request.GET.get("sort") or remembered).strip())
    local_cutoff = timezone.localtime(setting.cutoff())
    rows = _sorted_rotation_rows(rows, sort)
    sort_href, sort_icon = {}, {}
    for column in ROTATION_SORTS:
        sort_href[column], sort_icon[column] = _mdi_sort_link(sort, column)
    return render(
        request,
        "changelog/log_rotation.html",
        {
            "form": form,
            "setting": setting,
            "cutoff": local_cutoff,
            "cutoff_weeks": calendar.Calendar(firstweekday=0).monthdayscalendar(local_cutoff.year, local_cutoff.month),
            "cutoff_day": local_cutoff.day,
            "rows": rows,
            "total_entries": sum(row.get("length") or 0 for row in rows),
            "trimmed_total": sum(trimmed.values()) if trimmed else None,
            "redis_error": redis_error,
            "sort": sort,
            "sort_href": sort_href,
            "sort_icon": sort_icon,
        },
    )


@login_required
@require_POST
def log_rotation_trim(request):
    try:
        removed = logs.trim_all_log_spaces()
    except logs.LogError as exc:
        messages.error(request, str(exc))
    else:
        request.session[TRIM_RESULT_SESSION_KEY] = removed
        total = sum(removed.values())
        messages.success(request, f"Trimmed all logs: removed {total} expired entr{'y' if total == 1 else 'ies'}.")
    return redirect("log_rotation")


# -- ingest webhook -------------------------------------------------------------------


BATCH_MAX_BYTES = 2 * 1024 * 1024


def _json_response(payload, status):
    response = HttpResponse(jsonutil.dumps(payload), status=status, content_type="application/json")
    return response


def _json_error(detail, status):
    return _json_response({"detail": detail}, status)


@csrf_exempt
def log_ingest(request, slug):
    """`POST /hooks/logs/<slug>/` (also `/api/v1/logs/<slug>/ingest/`). See `handle_ingest`."""
    return handle_ingest(request, slug, batch=False)


@csrf_exempt
def log_ingest_batch(request, slug):
    """`POST /hooks/logs/<slug>/batch/`. See `handle_ingest`."""
    return handle_ingest(request, slug, batch=True)


def handle_ingest(request, slug, *, batch=False):
    """
    Append one JSON object, or a batch (a JSON array, max 500 entries and 2 MB).

    No auth header: knowing the slug of an active space is enough. The fast-path middleware calls this
    directly, and so do the URLconf views, so both paths share the validation, status codes and body.
    201 keeps `{"id","slug","severity","date"}` for a single entry. A batch returns
    `{"accepted","rejected","ids"}` (400 when every entry is invalid). Every response carries
    Server-Timing and is sampled for System → Status → Performance.
    """
    started, ts_ms, timings = time.perf_counter(), time.time() * 1000, {}
    response = _ingest(request, slug, timings, batch=batch, started=started, ts_ms=ts_ms)
    if timings.get("sampled"):
        return perf.stamp_ingest(response, started, timings)
    return perf.finish_ingest(response, started, ts_ms, timings, slug)


def _ingest(request, slug, timings, *, batch, started, ts_ms):
    if request.method != "POST":
        response = _json_error("Use POST with a JSON body.", 405)
        response["Allow"] = "POST"
        return response
    space = get_space(slug)
    if space is None:
        return _json_error(f"No log space '{slug}'.", 404)
    if not space.is_active:
        return _json_error(f"Log space '{slug}' is disabled.", 403)
    if batch:
        try:
            declared = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            declared = 0
        if declared > BATCH_MAX_BYTES:
            return _json_error("Body must be 2 MB at most.", 400)
    body = request.body or b""
    if batch and len(body) > BATCH_MAX_BYTES:
        return _json_error("Body must be 2 MB at most.", 400)
    try:
        payload = jsonutil.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _json_error("Body must be JSON.", 400)
    perf_timing = (started, ts_ms, 201)
    if batch:
        return _ingest_batch(space, payload, timings, perf_timing)
    try:
        entry = logs.append_log(space, payload, timings, perf_timing)
    except logs.LogValidationError as exc:
        return _json_error(str(exc), 400)
    except logs.LogError as exc:
        return _json_error(str(exc), 503)
    return _json_response(
        {"id": entry["id"], "slug": space.slug, "severity": entry["severity"], "date": entry["date"]}, 201
    )


def _ingest_batch(space, payload, timings, perf_timing):
    try:
        result = logs.accept_entries(space, payload, timings, perf_timing if isinstance(payload, list) else None)
    except logs.LogValidationError as exc:
        return _json_error(str(exc), 400)
    except logs.LogError as exc:
        return _json_error(str(exc), 503)
    return _json_response(result, 201 if result["accepted"] else 400)
