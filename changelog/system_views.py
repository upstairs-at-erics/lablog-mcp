"""System → Status (open, read-only); System → Hosts, Guests, Services and API & MCP tokens (login required)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from changelog.forms import GuestForm, HostForm, ServiceForm, TokenForm
from changelog.models import ApiToken, Guest, Host, Service
from changelog.services import system
from changelog.services.tokens import create_token, rotate_token
SYSTEM_TABS = [
    ("platform", "Platform & Host", "bi-cpu"),
    ("database", "Database", "bi-database"),
    ("api", "API & MCP", "bi-key"),
]
TAB_KEYS = [key for key, _label, _icon in SYSTEM_TABS]
REVEAL_SESSION_KEY = "lablog_new_token"


def _endpoints(request):
    return {
        "api_base_url": request.build_absolute_uri("/api/v1/"),
        "mcp_url": request.build_absolute_uri("/mcp"),
    }


def system_status(request):
    active = request.GET.get("tab")
    if active not in TAB_KEYS:
        active = TAB_KEYS[0]
    database = system.get_database()
    if database["ok"]:
        system.record_snapshot()
    snapshots = system.history()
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
            "token_counts": {
                "total": ApiToken.objects.count(),
                "active": ApiToken.objects.filter(is_active=True).count(),
                "mcp": ApiToken.objects.filter(is_active=True, allow_mcp=True).count(),
            },
            **_endpoints(request),
        },
    )


def system_tables(request):
    """Every SQLite table with its row count and size: the Database tab's Top Tables card, in full."""
    return render(request, "changelog/system_tables.html", {"table_sizes": system.table_sizes()})


def _reveal(request, token, raw, verb):
    """Hand the plaintext to the next page load only; it is never stored server-side beyond that."""
    request.session[REVEAL_SESSION_KEY] = {"id": token.pk, "name": token.name, "raw": raw, "verb": verb}


@never_cache
@login_required
def token_list(request):
    form = TokenForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            data = form.cleaned_data
            token, raw = create_token(
                data["name"], can_read=data["can_read"], can_write=data["can_write"], allow_mcp=data["allow_mcp"]
            )
            _reveal(request, token, raw, "created")
            return redirect("token_list")
        messages.error(request, "Could not create that token.")
    revealed = request.session.pop(REVEAL_SESSION_KEY, None)
    return render(
        request,
        "changelog/tokens.html",
        {"tokens": ApiToken.objects.all(), "form": form, "revealed": revealed, **_endpoints(request)},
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


@login_required
def host_list(request):
    form = HostForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            host = form.save()
            messages.success(request, f"Added host {host.name}.")
            return redirect("host_list")
        messages.error(request, "Could not add that host.")
    return render(request, "changelog/hosts.html", {"hosts": Host.objects.all(), "form": form})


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


@login_required
def service_list(request):
    form = ServiceForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            service = form.save()
            messages.success(request, f"Added service {service.name}.")
            return redirect("service_list")
        messages.error(request, "Could not add that service.")
    services = Service.objects.select_related("default_host")
    return render(request, "changelog/services.html", {"services": services, "form": form})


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
    form = GuestForm(request.POST or None)
    if request.method == "POST":
        if form.is_valid():
            guest = form.save()
            messages.success(request, f"Added guest {guest.name}.")
            return redirect("guest_list")
        messages.error(request, "Could not add that guest.")
    guests = Guest.objects.select_related("default_host")
    return render(request, "changelog/guests.html", {"guests": guests, "form": form})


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
