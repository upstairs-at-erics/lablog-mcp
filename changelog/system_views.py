"""System → Status (open, read-only); System → Hosts, Guests, Services and API & MCP tokens (login required)."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from changelog.forms import GuestForm, HostForm, ServiceForm, TokenForm
from changelog.models import ApiToken, Guest, Host, Service
from changelog.services import logs, perf, system
from changelog.services.tokens import create_token, rotate_token
from changelog.views import restore_or_remember
SYSTEM_TABS = [
    ("platform", "Platform & Host", "bi-cpu"),
    ("database", "Database", "bi-database"),
    ("redis", "Redis", "bi-hdd-stack"),
    ("performance", "Performance", "bi-speedometer2"),
    ("api", "API & MCP", "bi-key"),
]
TAB_KEYS = [key for key, _label, _icon in SYSTEM_TABS]
REVEAL_SESSION_KEY = "lablog_new_token"
SELF_TEST_SESSION_KEY = "lablog_perf_self_test"
REDIS_SORT_KEY = "system:redis"
GUEST_SORTS = ("name", "vmid", "host", "used", "status")
GUEST_SORT_KEY = "system:guests"
HOST_SORTS = ("name", "address", "used", "status")
HOST_SORT_KEY = "system:hosts"
SERVICE_SORTS = ("name", "host", "used", "status")
SERVICE_SORT_KEY = "system:services"


def _valid_stream_sort(value):
    column = value[1:] if value.startswith("-") else value
    return value if column in system.STREAM_SORTS else ""


def _stream_sort_link(current, column):
    """(href, icon class). First click sorts ascending; the next click flips it. Stays on the Redis tab."""
    if current == column:
        return f"?tab=redis&sort=-{column}", "bi-caret-up-fill"
    if current == f"-{column}":
        return f"?tab=redis&sort={column}", "bi-caret-down-fill"
    return f"?tab=redis&sort={column}", "bi-arrow-down-up opacity-25"


def _valid_guest_sort(value):
    column = value[1:] if value.startswith("-") else value
    return value if column in GUEST_SORTS else ""


def _mdi_sort_link(current, column):
    """(href, material icon). First click sorts ascending; the next click flips it."""
    if current == column:
        return f"?sort=-{column}", "sort-ascending"
    if current == f"-{column}":
        return f"?sort={column}", "sort-descending"
    return f"?sort={column}", "sort"


def _sorted_guests(guests, sort):
    """Blank VM ids and missing default hosts stay at the bottom either way."""
    sort = _valid_guest_sort(sort)
    rows = list(guests)
    if not sort:
        return rows
    descending = sort.startswith("-")
    column = sort[1:] if descending else sort
    name = lambda guest: guest.name.casefold()  # noqa: E731
    if column == "name":
        rows.sort(key=name, reverse=descending)
        return rows
    if column == "vmid":
        known = [guest for guest in rows if guest.vmid]
        blank = [guest for guest in rows if not guest.vmid]
        known.sort(key=lambda guest: (guest.vmid.casefold(), name(guest)), reverse=descending)
        return known + blank
    if column == "host":
        known = [guest for guest in rows if guest.default_host_id]
        blank = [guest for guest in rows if not guest.default_host_id]
        known.sort(key=lambda guest: (guest.default_host.name.casefold(), name(guest)), reverse=descending)
        return known + blank
    if column == "used":
        rows.sort(key=lambda guest: (guest.usage_count, name(guest)), reverse=descending)
        return rows
    rows.sort(key=lambda guest: (0 if guest.is_active else 1, name(guest)), reverse=descending)
    return rows


def _endpoints(request):
    return {
        "api_base_url": request.build_absolute_uri("/api/v1/"),
        "mcp_url": request.build_absolute_uri("/mcp"),
    }


def system_status(request):
    raw_sort = request.GET.get("sort", "")
    if "sort" in request.GET and not _valid_stream_sort(raw_sort.strip()):
        saved = dict(request.session.get(f"lablog_filters:{REDIS_SORT_KEY}") or {})
        saved.pop("sort", None)
        if saved:
            request.session[f"lablog_filters:{REDIS_SORT_KEY}"] = saved
        else:
            request.session.pop(f"lablog_filters:{REDIS_SORT_KEY}", None)
        tab = request.GET.get("tab")
        return redirect(f"{request.path}?tab={tab}" if tab in TAB_KEYS else request.path)
    if restored := restore_or_remember(request, REDIS_SORT_KEY, ["sort"], passthrough=["tab"]):
        return restored
    active = request.GET.get("tab")
    if active not in TAB_KEYS:
        active = TAB_KEYS[0]
    remembered = (request.session.get(f"lablog_filters:{REDIS_SORT_KEY}") or {}).get("sort", "")
    stream_sort = _valid_stream_sort(request.GET.get("sort", remembered).strip())
    stream_sort_href, stream_sort_icon = {}, {}
    for column in system.STREAM_SORTS:
        stream_sort_href[column], stream_sort_icon[column] = _stream_sort_link(stream_sort, column)
    database = system.get_database()
    if database["ok"]:
        system.record_snapshot()
    snapshots = system.history()
    redis = system.redis_overview()
    if redis["ok"]:
        redis["rows"] = system.sort_stream_rows(redis["rows"], stream_sort)
        system.record_stream_snapshots(stats=redis["stats"])
    stream_snapshots = system.stream_history()
    try:
        performance, performance_error = perf.window_data(perf.DEFAULT_WINDOW), ""
    except logs.LogError as exc:
        performance, performance_error = None, str(exc)
    return render(
        request,
        "changelog/system_status.html",
        {
            "tabs": [{"key": k, "label": label, "icon": icon, "active": k == active} for k, label, icon in SYSTEM_TABS],
            "environment": system.get_environment(),
            "host": system.get_host(),
            "database": database,
            "snapshot_rows": system.snapshot_rows(database, snapshots),
            "size_history": system.size_history(snapshots),
            "snapshot_count": len(snapshots),
            "redis": redis,
            "stream_sort": stream_sort,
            "stream_sort_href": stream_sort_href,
            "stream_sort_icon": stream_sort_icon,
            "stream_growth": system.stream_growth(stream_snapshots),
            "performance": performance,
            "performance_error": performance_error,
            "perf_windows": perf.windows_config(),
            "perf_default_window": perf.DEFAULT_WINDOW,
            "perf_self_test": request.session.get(SELF_TEST_SESSION_KEY),
            "token_counts": {
                "total": ApiToken.objects.count(),
                "active": ApiToken.objects.filter(is_active=True).count(),
                "mcp": ApiToken.objects.filter(is_active=True, allow_mcp=True).count(),
            },
            **_endpoints(request),
        },
    )


@never_cache
def performance_json(request):
    """`?window=5m|1h|24h[&since=<bucket ms>]`: the Performance tab's live chart and stats."""
    window = request.GET.get("window", perf.DEFAULT_WINDOW)
    if window not in perf.WINDOWS:
        return JsonResponse({"ok": False, "error": f"`window` must be one of {', '.join(perf.WINDOWS)}."}, status=400)
    since = request.GET.get("since", "").strip()
    try:
        since_ms = int(since) if since else None
    except ValueError:
        return JsonResponse({"ok": False, "error": "`since` must be epoch milliseconds."}, status=400)
    try:
        return JsonResponse(perf.window_data(window, since_ms=since_ms))
    except logs.LogError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=503)


@login_required
@require_POST
def performance_self_test(request):
    """Fire SELF_TEST_RUNS sequential posts at the hidden perf-check space through the running server."""
    try:
        result = perf.run_self_test(settings.LABLOG_SELFTEST_BASE_URL)
    except logs.LogError as exc:
        messages.error(request, f"Self-test could not start: {exc}")
    else:
        request.session[SELF_TEST_SESSION_KEY] = result
        if result["ok"] == result["runs"]:
            messages.success(request, f"Self-test: {result['ok']}/{result['runs']} posts accepted.")
        else:
            messages.warning(request, f"Self-test: only {result['ok']}/{result['runs']} posts accepted. {result['error']}".strip())
    return redirect(f"{reverse('system_status')}?tab=performance")


def system_tables(request):
    """Every SQLite table with its row count and size: the Database tab's Top Tables card, in full."""
    return render(request, "changelog/system_tables.html", {"table_sizes": system.table_sizes()})


def _reveal(request, token, raw, verb):
    """Hand the plaintext to the next page load only; it is never stored server-side beyond that."""
    request.session[REVEAL_SESSION_KEY] = {"id": token.pk, "name": token.name, "raw": raw, "verb": verb}


def _token_edit_form(token, data=None):
    initial = {"name": token.name, "can_read": token.can_read, "can_write": token.can_write, "allow_mcp": token.allow_mcp}
    return TokenForm(data, prefix=str(token.pk), initial=None if data else initial)


@never_cache
@login_required
def token_list(request):
    editing = None
    bound_edit = None
    open_edit = ""
    if request.method == "POST" and request.POST.get("edit_pk"):
        editing = get_object_or_404(ApiToken, pk=request.POST["edit_pk"])
        bound_edit = _token_edit_form(editing, request.POST)
        if bound_edit.is_valid():
            data = bound_edit.cleaned_data
            editing.name = data["name"]
            editing.can_read = data["can_read"]
            editing.can_write = data["can_write"]
            editing.allow_mcp = data["allow_mcp"]
            editing.save(update_fields=["name", "can_read", "can_write", "allow_mcp"])
            messages.success(request, f"Saved token {editing.name}.")
            return redirect("token_list")
        open_edit = str(editing.pk)
        form = TokenForm()
    else:
        form = TokenForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            token, raw = create_token(
                data["name"], can_read=data["can_read"], can_write=data["can_write"], allow_mcp=data["allow_mcp"]
            )
            _reveal(request, token, raw, "created")
            return redirect("token_list")
    tokens = list(ApiToken.objects.all())
    for token in tokens:
        token.edit_form = bound_edit if editing and token.pk == editing.pk else _token_edit_form(token)
    revealed = request.session.pop(REVEAL_SESSION_KEY, None)
    return render(
        request,
        "changelog/tokens.html",
        {
            "tokens": tokens,
            "form": form,
            "revealed": revealed,
            "open_modal": request.method == "POST" and not request.POST.get("edit_pk") and not form.is_valid(),
            "open_edit": open_edit,
            **_endpoints(request),
        },
    )


@login_required
@require_POST
def token_rotate(request, pk):
    token = get_object_or_404(ApiToken, pk=pk)
    raw = rotate_token(token)
    _reveal(request, token, raw, "rotated")
    return redirect("token_list")


@login_required
@require_POST
def token_toggle(request, pk):
    token = get_object_or_404(ApiToken, pk=pk)
    token.is_active = not token.is_active
    token.save(update_fields=["is_active"])
    messages.success(request, f"Token {token.name} {'enabled' if token.is_active else 'revoked'}.")
    return redirect("token_list")


@login_required
@require_POST
def token_delete(request, pk):
    token = get_object_or_404(ApiToken, pk=pk)
    token.delete()
    messages.success(request, f"Deleted token {token.name}.")
    return redirect("token_list")


def _sorted_hosts(hosts, sort):
    """Blank addresses stay at the bottom either way."""
    column = sort[1:] if sort.startswith("-") else sort
    if column not in HOST_SORTS:
        return list(hosts)
    descending = sort.startswith("-")
    rows = list(hosts)
    name = lambda host: host.name.casefold()  # noqa: E731
    if column == "name":
        rows.sort(key=name, reverse=descending)
        return rows
    if column == "address":
        known = [host for host in rows if host.address]
        blank = [host for host in rows if not host.address]
        known.sort(key=lambda host: (host.address.casefold(), name(host)), reverse=descending)
        return known + blank
    if column == "used":
        rows.sort(key=lambda host: (host.usage_count, name(host)), reverse=descending)
        return rows
    rows.sort(key=lambda host: (0 if host.is_active else 1, name(host)), reverse=descending)
    return rows


@login_required
def host_list(request):
    if request.method == "GET":
        raw_sort = request.GET.get("sort", "")
        if "sort" in request.GET and not (raw_sort.strip()[1:] if raw_sort.strip().startswith("-") else raw_sort.strip()) in HOST_SORTS:
            request.session.pop(f"lablog_filters:{HOST_SORT_KEY}", None)
            return redirect("host_list")
        if restored := restore_or_remember(request, HOST_SORT_KEY, ["sort"]):
            return restored
    form = HostForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        host = form.save()
        messages.success(request, f"Added host {host.name}.")
        return redirect("host_list")
    remembered = (request.session.get(f"lablog_filters:{HOST_SORT_KEY}") or {}).get("sort", "")
    sort = request.GET.get("sort") or remembered
    sort = sort.strip()
    column = sort[1:] if sort.startswith("-") else sort
    if column not in HOST_SORTS:
        sort = ""
    hosts = _sorted_hosts(Host.objects.all(), sort)
    sort_href, sort_icon = {}, {}
    for column in HOST_SORTS:
        sort_href[column], sort_icon[column] = _mdi_sort_link(sort, column)
    return render(
        request,
        "changelog/hosts.html",
        {"hosts": hosts, "form": form, "open_modal": request.method == "POST" and not form.is_valid(), "sort": sort, "sort_href": sort_href, "sort_icon": sort_icon},
    )


@login_required
def host_edit(request, pk):
    host = get_object_or_404(Host, pk=pk)
    form = HostForm(request.POST or None, instance=host)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Saved host {host.name}.")
        return redirect("host_list")
    return render(request, "changelog/host_form.html", {"host": host, "form": form})


@login_required
@require_POST
def host_delete(request, pk):
    host = get_object_or_404(Host, pk=pk)
    host.delete()
    messages.success(request, f"Deleted host {host.name}. Existing changes and briefs keep the name as text.")
    return redirect("host_list")


def _sorted_services(services, sort):
    """Services with no default host stay at the bottom either way."""
    column = sort[1:] if sort.startswith("-") else sort
    if column not in SERVICE_SORTS:
        return list(services)
    descending = sort.startswith("-")
    rows = list(services)
    name = lambda service: service.name.casefold()  # noqa: E731
    if column == "name":
        rows.sort(key=name, reverse=descending)
        return rows
    if column == "host":
        known = [service for service in rows if service.default_host_id]
        blank = [service for service in rows if not service.default_host_id]
        known.sort(key=lambda service: (service.default_host.name.casefold(), name(service)), reverse=descending)
        return known + blank
    if column == "used":
        rows.sort(key=lambda service: (service.usage_count, name(service)), reverse=descending)
        return rows
    rows.sort(key=lambda service: (0 if service.is_active else 1, name(service)), reverse=descending)
    return rows


@login_required
def service_list(request):
    if request.method == "GET":
        raw_sort = request.GET.get("sort", "")
        column = raw_sort.strip()[1:] if raw_sort.strip().startswith("-") else raw_sort.strip()
        if "sort" in request.GET and column not in SERVICE_SORTS:
            request.session.pop(f"lablog_filters:{SERVICE_SORT_KEY}", None)
            return redirect("service_list")
        if restored := restore_or_remember(request, SERVICE_SORT_KEY, ["sort"]):
            return restored
    form = ServiceForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        service = form.save()
        messages.success(request, f"Added service {service.name}.")
        return redirect("service_list")
    remembered = (request.session.get(f"lablog_filters:{SERVICE_SORT_KEY}") or {}).get("sort", "")
    sort = (request.GET.get("sort") or remembered).strip()
    column = sort[1:] if sort.startswith("-") else sort
    if column not in SERVICE_SORTS:
        sort = ""
    services = _sorted_services(Service.objects.select_related("default_host"), sort)
    sort_href, sort_icon = {}, {}
    for column in SERVICE_SORTS:
        sort_href[column], sort_icon[column] = _mdi_sort_link(sort, column)
    return render(
        request,
        "changelog/services.html",
        {
            "services": services,
            "form": form,
            "open_modal": request.method == "POST" and not form.is_valid(),
            "sort": sort,
            "sort_href": sort_href,
            "sort_icon": sort_icon,
        },
    )


@login_required
def service_edit(request, pk):
    service = get_object_or_404(Service, pk=pk)
    form = ServiceForm(request.POST or None, instance=service)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Saved service {service.name}.")
        return redirect("service_list")
    return render(request, "changelog/service_form.html", {"service": service, "form": form})


@login_required
@require_POST
def service_delete(request, pk):
    service = get_object_or_404(Service, pk=pk)
    service.delete()
    messages.success(request, f"Deleted service {service.name}. Existing changes and briefs keep the name as text.")
    return redirect("service_list")


@login_required
def guest_list(request):
    if request.method == "GET":
        raw_sort = request.GET.get("sort", "")
        if "sort" in request.GET and not _valid_guest_sort(raw_sort.strip()):
            request.session.pop(f"lablog_filters:{GUEST_SORT_KEY}", None)
            return redirect("guest_list")
        if restored := restore_or_remember(request, GUEST_SORT_KEY, ["sort"]):
            return restored
    form = GuestForm()
    open_modal = False
    open_edit = ""
    bound_edit = None
    if request.method == "POST" and request.POST.get("edit_slug", "").strip():
        editing = get_object_or_404(Guest, slug=request.POST.get("edit_slug").strip())
        bound_edit = GuestForm(request.POST, instance=editing, prefix=editing.slug)
        if bound_edit.is_valid():
            saved = bound_edit.save()
            messages.success(request, f"Saved guest {saved.name}.")
            return redirect("guest_list")
        open_edit = editing.slug
    elif request.method == "POST":
        form = GuestForm(request.POST)
        if form.is_valid():
            guest = form.save()
            messages.success(request, f"Added guest {guest.name}.")
            return redirect("guest_list")
        open_modal = True
    remembered = (request.session.get(f"lablog_filters:{GUEST_SORT_KEY}") or {}).get("sort", "")
    sort = _valid_guest_sort((request.GET.get("sort") or remembered).strip())
    guests = _sorted_guests(Guest.objects.select_related("default_host"), sort)
    for guest in guests:
        guest.edit_form = bound_edit if guest.slug == open_edit else GuestForm(instance=guest, prefix=guest.slug)
    sort_href, sort_icon = {}, {}
    for column in GUEST_SORTS:
        sort_href[column], sort_icon[column] = _mdi_sort_link(sort, column)
    return render(
        request,
        "changelog/guests.html",
        {
            "guests": guests,
            "form": form,
            "open_modal": open_modal,
            "open_edit": open_edit,
            "sort": sort,
            "sort_href": sort_href,
            "sort_icon": sort_icon,
        },
    )


@login_required
def guest_edit(request, pk):
    guest = get_object_or_404(Guest, pk=pk)
    form = GuestForm(request.POST or None, instance=guest)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Saved guest {guest.name}.")
        return redirect("guest_list")
    return render(request, "changelog/guest_form.html", {"guest": guest, "form": form})


@login_required
@require_POST
def guest_delete(request, pk):
    guest = get_object_or_404(Guest, pk=pk)
    guest.delete()
    messages.success(request, f"Deleted guest {guest.name}. Existing changes and briefs keep the name as text.")
    return redirect("guest_list")


@login_required
def quickstart(request):
    return render(request, "changelog/quickstart.html", {
        "api_base_url": request.build_absolute_uri("/api/v1/"),
        "mcp_url": request.build_absolute_uri("/mcp"),
    })
