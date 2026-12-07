"""
Brief workflow shared by the web UI, REST API and MCP tools: progress notes (optionally moving the
status, which is recorded on the note as `old → new`), and the one-step "done + note + change entry".
"""

from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from changelog.models import Brief, BriefNote, ChangeEntry
from changelog.namelists import names_input
from changelog.services.lookups import (
    LookupFailed,
    canonical_guest,
    canonical_host,
    canonical_service,
    resolve_category,
    resolve_project,
    resolve_prompt_version,
)

STATUS_KEYS = {key for key, _ in Brief.Status.choices}
PRIORITY_KEYS = {key for key, _ in Brief.Priority.choices}
CHANGE_TEXT_FIELDS = ("service", "source", "rollback_path")
NAME_LIST_FIELDS = {"host": canonical_host, "guest": canonical_guest}
# Everything create_change takes from loose input besides project/title/description/date/category.
CHANGE_INPUT_FIELDS = CHANGE_TEXT_FIELDS + ("host", "hosts", "guest", "guests")


class WorkflowError(ValueError):
    pass


def _check_status(status):
    if status not in STATUS_KEYS:
        raise WorkflowError(f"Unknown status '{status}'. Use one of: {', '.join(sorted(STATUS_KEYS))}.")


def _parse_entry_date(value):
    if not value:
        return timezone.localdate()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise WorkflowError(f"entry_date '{value}' is not a YYYY-MM-DD date.") from exc


def _apply_status(brief, status, rejection_reason):
    """Move `brief` to `status` in memory; returns the 'old → new' label, or '' when unchanged."""
    _check_status(status)
    if status == Brief.Status.REJECTED:
        reason = (rejection_reason or brief.rejection_reason or "").strip()
        if not reason:
            raise WorkflowError("A rejection_reason is required when rejecting a brief.")
        brief.rejection_reason = reason
    elif rejection_reason:
        brief.rejection_reason = rejection_reason.strip()
    if status == brief.status:
        return ""
    old = brief.status
    brief.status = status
    return f"{old} → {status}"


@transaction.atomic
def add_note(brief, body="", *, author="operator", status=None, rejection_reason=""):
    """Append a timestamped note; with `status`, also move the brief and record the change on the note."""
    body = (body or "").strip()
    status_change = ""
    if status:
        status_change = _apply_status(brief, status, rejection_reason)
        brief.save()
    if not body and not status_change:
        raise WorkflowError("A note needs a body or a status change.")
    if not body:
        body = f"Status changed to **{brief.get_status_display()}**."
    note = BriefNote.objects.create(brief=brief, body=body, author=author or "operator", status_change=status_change)
    if not status_change:
        Brief.objects.filter(pk=brief.pk).update(updated_at=timezone.now())
    return note


def apply_names(entry, data):
    """Set `entry.host` / `entry.guest` (canonical lists) from `data`'s single or list keys, where given."""
    changed = []
    for field, canonical in NAME_LIST_FIELDS.items():
        value = names_input(data, field)
        if value is not None:
            setattr(entry, field, canonical(value))
            changed.append(field)
    return changed


def create_change(*, project, title, description="", entry_date=None, category=None, brief=None, prompt_version=None, **extra):
    """
    A ChangeEntry from loose input: project/category by id, slug or name; brief by instance; hosts and
    guests as `host="pve1"` / `hosts=["pve1", "pve2"]` (each snapped to its lookup row's name).
    """
    try:
        project = resolve_project(project)
        category = resolve_category(category, project) if category not in (None, "") else None
    except LookupFailed as exc:
        raise WorkflowError(str(exc)) from exc
    if not (title or "").strip():
        raise WorkflowError("title is required.")
    fields = {key: (extra.get(key) or "").strip() for key in CHANGE_TEXT_FIELDS}
    fields["service"] = canonical_service(fields["service"])
    entry = ChangeEntry(
        project=project,
        category=category,
        brief=brief,
        entry_date=_parse_entry_date(entry_date),
        title=title.strip(),
        description=(description or "").strip(),
        **fields,
    )
    apply_names(entry, extra)
    if prompt_version not in (None, ""):
        try:
            entry.prompt_version = prompt_version if hasattr(prompt_version, "prompt_id") else resolve_prompt_version(prompt_version)
        except LookupFailed as exc:
            raise WorkflowError(str(exc)) from exc
    try:
        entry.save()
    except ValidationError as exc:
        messages = []
        for errs in getattr(exc, "message_dict", {}).values():
            messages.extend(errs if isinstance(errs, list) else [errs])
        raise WorkflowError(" ".join(messages) or str(exc)) from exc
    return entry


@transaction.atomic
def complete_brief(brief, *, note="", author="operator", log_change=True, change=None):
    """
    Mark `brief` done, append a completion note and (by default) a linked ChangeEntry, all or nothing.
    `change` may override title/description/category/entry_date/host(s)/guest(s)/service/source/rollback_path;
    the change otherwise carries every host and guest on the brief.
    Returns (brief, note, change_entry_or_None).
    """
    change = dict(change or {})
    status_change = _apply_status(brief, Brief.Status.DONE, "")
    brief.save()
    body = (note or "").strip() or "Marked done."
    note_obj = BriefNote.objects.create(brief=brief, body=body, author=author or "operator", status_change=status_change)
    entry = None
    if log_change:
        entry = create_change(
            project=change.get("project") or brief.project,
            title=change.get("title") or brief.title,
            description=change.get("description") or (note or "").strip() or brief.description,
            entry_date=change.get("entry_date"),
            category=change.get("category"),
            brief=brief,
            guest=names_input(change, "guest") or brief.guest,
            host=names_input(change, "host") or brief.host,
            service=change.get("service") or brief.service,
            source=change.get("source") or brief.source or author,
            rollback_path=change.get("rollback_path", ""),
        )
    return brief, note_obj, entry


def update_status(brief, status, *, note="", author="operator", rejection_reason="", log_change=False, change_category=None):
    """Move a brief to any status; `done` goes through complete_brief so a change can be logged with it."""
    _check_status(status)
    if status == Brief.Status.DONE:
        _brief, note_obj, entry = complete_brief(
            brief, note=note, author=author, log_change=log_change, change={"category": change_category}
        )
        return note_obj, entry
    return add_note(brief, note, author=author, status=status, rejection_reason=rejection_reason), None
