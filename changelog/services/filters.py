"""Shared filtering for the changelog and briefs: web pages, REST API and MCP tools all read the same params."""

from datetime import date

from django.db.models import Case, IntegerField, Q, Value, When

from changelog.models import Brief, ChangeEntry, Guest, Host, Service
from changelog.namelists import names_q
from changelog.services.lookups import (
    canonical_name,
    category_filter_q,
    parse_brief_ref,
    parse_change_ref,
    project_filter_q,
)

CHANGE_FILTER_KEYS = ["project", "category", "host", "guest", "service", "source", "q", "date_from", "date_to"]
BRIEF_FILTER_KEYS = ["project", "status", "priority", "host", "guest", "service", "q"]

CHANGE_SORTS = {
    "newest": ("Newest first", ("-entry_date", "-created_at", "-id")),
    "oldest": ("Oldest first", ("entry_date", "created_at", "id")),
}
DEFAULT_CHANGE_SORT = "newest"

PRIORITY_RANK = Case(
    *[When(priority=key, then=Value(rank)) for rank, (key, _label) in enumerate(Brief.Priority.choices)],
    default=Value(-1),
    output_field=IntegerField(),
)
BRIEF_SORTS = {
    "newest": ("Newest first", ("-created_at", "-id")),
    "oldest": ("Oldest first", ("created_at", "id")),
    "updated": ("Recently updated", ("-updated_at", "-id")),
    "priority": ("Priority", (PRIORITY_RANK.desc(), "-updated_at")),
    "title": ("Title A–Z", ("title", "id")),
}
DEFAULT_BRIEF_SORT = "newest"


def sort_choices(sorts):
    return [(key, label) for key, (label, _order) in sorts.items()]


def _get(params, key):
    value = params.get(key)
    if value is None:
        return ""
    return str(value).strip()


def _parse_bool(value):
    """True / False for the usual spellings (or a real bool); None when absent or unrecognised."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    return {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}.get(text)


def _filter_active(params, qs):
    active = _parse_bool(params.get("active"))
    return qs if active is None else qs.filter(is_active=active)


def filter_hosts(params, qs=None):
    qs = _filter_active(params, qs if qs is not None else Host.objects.all())
    if value := _get(params, "q"):
        qs = qs.filter(Q(name__icontains=value) | Q(address__icontains=value) | Q(description__icontains=value))
    return qs


def _default_host_q(value):
    q = Q(default_host__slug=value.lower()) | Q(default_host__name__iexact=value)
    if value.isdigit():
        q |= Q(default_host__pk=int(value))
    return q


def filter_services(params, qs=None):
    qs = _filter_active(params, qs if qs is not None else Service.objects.all()).select_related("default_host")
    if value := _get(params, "host"):
        qs = qs.filter(_default_host_q(value))
    if value := _get(params, "q"):
        qs = qs.filter(Q(name__icontains=value) | Q(description__icontains=value))
    return qs


def filter_guests(params, qs=None):
    qs = _filter_active(params, qs if qs is not None else Guest.objects.all()).select_related("default_host")
    if value := _get(params, "host"):
        qs = qs.filter(_default_host_q(value))
    if value := _get(params, "q"):
        qs = qs.filter(Q(name__icontains=value) | Q(vmid__icontains=value) | Q(description__icontains=value))
    return qs


def _filter_names(params, qs):
    """`?host=` / `?guest=`: entries whose list includes that exact name (a slug works too)."""
    for field, model in (("host", Host), ("guest", Guest)):
        if value := _get(params, field):
            qs = qs.filter(names_q(field, canonical_name(model, value)))
    return qs


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def filter_changes(params, qs=None):
    qs = qs if qs is not None else ChangeEntry.objects.all()
    qs = qs.select_related("project", "category", "brief")
    if value := _get(params, "project"):
        qs = qs.filter(project_filter_q(value))
    if value := _get(params, "category"):
        qs = qs.filter(category_filter_q(value))
    qs = _filter_names(params, qs)
    for field in ("service", "source"):
        if value := _get(params, field):
            qs = qs.filter(**{f"{field}__icontains": value})
    if value := _get(params, "q"):
        ref_pk = parse_change_ref(value)
        qs = qs.filter(
            (Q(pk=ref_pk) if ref_pk is not None else Q(pk__in=[]))
            | Q(title__icontains=value)
            | Q(description__icontains=value)
            | Q(host__icontains=value)
            | Q(guest__icontains=value)
            | Q(service__icontains=value)
            | Q(rollback_path__icontains=value)
        )
    if parsed := _parse_date(_get(params, "date_from")):
        qs = qs.filter(entry_date__gte=parsed)
    if parsed := _parse_date(_get(params, "date_to")):
        qs = qs.filter(entry_date__lte=parsed)
    if (sort := _get(params, "sort")) in CHANGE_SORTS:
        qs = qs.order_by(*CHANGE_SORTS[sort][1])
    return qs


def filter_briefs(params, qs=None, *, include_status=True):
    qs = qs if qs is not None else Brief.objects.all()
    qs = qs.select_related("project")
    if value := _get(params, "project"):
        qs = qs.filter(project_filter_q(value))
    if include_status and (value := _get(params, "status")):
        qs = qs.filter(status=value)
    if value := _get(params, "priority"):
        qs = qs.filter(priority=value)
    qs = _filter_names(params, qs)
    for field in ("service",):
        if value := _get(params, field):
            qs = qs.filter(**{f"{field}__icontains": value})
    if value := _get(params, "q"):
        ref_pk = parse_brief_ref(value)
        qs = qs.filter(
            (Q(pk=ref_pk) if ref_pk is not None else Q(pk__in=[]))
            | Q(title__icontains=value)
            | Q(description__icontains=value)
            | Q(rationale__icontains=value)
            | Q(rejection_reason__icontains=value)
            | Q(notes__body__icontains=value)
        ).distinct()
    if (sort := _get(params, "sort")) in BRIEF_SORTS:
        qs = qs.order_by(*BRIEF_SORTS[sort][1])
    return qs
