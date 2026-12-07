"""
Resolve the loose references API clients and bots send: a project by ref (`P-1`), ID, slug or name, a
category by ID, slug or name, a brief by ref (`B-12`), ID or slug, a change by ref (`C-145`) or ID, a
milestone by ref (`M-12`) or ID. Each raises LookupFailed with a message fit to show the caller.
"""

import re

from django.db.models import Q

from changelog.models import (
    Brief, Category, ChangeEntry, Guest, Host, LogSpace, Milestone, Project, Prompt, PromptVersion, Service,
)
from changelog.namelists import join_names, split_names


class LookupFailed(ValueError):
    pass


def _by_id_slug_or_name(qs, value, label):
    if value is None or value == "":
        raise LookupFailed(f"{label} is required.")
    if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
        match = qs.filter(pk=int(value)).first()
        if match:
            return match
    text = str(value).strip()
    match = qs.filter(slug=text).first() or qs.filter(slug=text.lower()).first() or qs.filter(name__iexact=text).first()
    if match is None:
        raise LookupFailed(f"Unknown {label.lower()} '{value}'.")
    return match


PROJECT_REF_RE = re.compile(r"^p-?\s*(\d+)$", re.IGNORECASE)


def parse_project_ref(value):
    """The primary key in a project ref like `P-1` or `p1`; None if `value` isn't one."""
    match = PROJECT_REF_RE.match(str(value or "").strip())
    return int(match.group(1)) if match else None


def project_by_slug_or_ref(value):
    """The project whose slug is `value`, else whose ref it is (for URLs like `/focus/P-1/`); None if neither."""
    text = str(value or "").strip()
    project = Project.objects.filter(slug=text).first()
    if project is None and (pk := parse_project_ref(text)) is not None:
        project = Project.objects.filter(pk=pk).first()
    return project


def resolve_project(value):
    if isinstance(value, Project):
        return value
    try:
        return _by_id_slug_or_name(Project.objects.all(), value, "Project")
    except LookupFailed:
        if (pk := parse_project_ref(value)) is not None and (project := Project.objects.filter(pk=pk).first()):
            return project
        raise


def resolve_host(value):
    if isinstance(value, Host):
        return value
    return _by_id_slug_or_name(Host.objects.all(), value, "Host")


def resolve_service(value):
    if isinstance(value, Service):
        return value
    return _by_id_slug_or_name(Service.objects.select_related("default_host"), value, "Service")


def canonical_name(model, value):
    """`value` as the matching row's canonical name (by name, case-insensitive, or slug); else unchanged."""
    text = (value or "").strip()
    if not text:
        return text
    match = model.objects.filter(Q(name__iexact=text) | Q(slug=text.lower())).values_list("name", flat=True).first()
    return match or text


def resolve_guest(value):
    if isinstance(value, Guest):
        return value
    return _by_id_slug_or_name(Guest.objects.select_related("default_host"), value, "Guest")


def canonical_names(model, value):
    """A name list (comma-separated string or list) with each name snapped to its lookup row, as stored text."""
    return join_names(canonical_name(model, name) for name in split_names(value))


def canonical_host(value):
    return canonical_names(Host, value)


def canonical_guest(value):
    return canonical_names(Guest, value)


def canonical_service(value):
    return canonical_name(Service, value)


def resolve_category(value, project=None):
    """A category by ID/slug/name; scoped to `project` when given (slug/name are only unique per project)."""
    if isinstance(value, Category):
        category = value
    else:
        qs = Category.objects.select_related("project")
        if project is not None:
            qs = qs.filter(project=project)
        category = _by_id_slug_or_name(qs, value, "Category")
    if project is not None and category.project_id != project.pk:
        raise LookupFailed(f"Category '{category.name}' belongs to {category.project.name}, not {project.name}.")
    return category


BRIEF_REF_RE = re.compile(r"^(?:b-?|#)\s*(\d+)$", re.IGNORECASE)


def parse_brief_ref(value):
    """The primary key in a brief ref like `B-12`, `b12` or `#12`; None if `value` isn't one."""
    match = BRIEF_REF_RE.match(str(value or "").strip())
    return int(match.group(1)) if match else None


CHANGE_REF_RE = re.compile(r"^c-?\s*(\d+)$", re.IGNORECASE)


def parse_change_ref(value):
    """The primary key in a change ref like `C-145` or `c145`; None if `value` isn't one."""
    match = CHANGE_REF_RE.match(str(value or "").strip())
    return int(match.group(1)) if match else None


def resolve_change(value):
    """A change entry by ref (`C-145`) or ID. Changes have no slug column, so any other string is unknown."""
    if isinstance(value, ChangeEntry):
        return value
    if value is None or value == "":
        raise LookupFailed("Change ref (e.g. C-145) or id is required.")
    text = str(value).strip()
    pk = int(text) if text.isdigit() else parse_change_ref(text)
    match = ChangeEntry.objects.select_related("project", "category", "brief").filter(pk=pk).first() if pk else None
    if match is None:
        raise LookupFailed(f"Unknown change '{value}'.")
    return match


def resolve_brief(value):
    """A brief by ref (`B-12`), ID or slug."""
    if isinstance(value, Brief):
        return value
    if value is None or value == "":
        raise LookupFailed("Brief ref (e.g. B-12), id or slug is required.")
    text = str(value).strip()
    qs = Brief.objects.select_related("project")
    match = qs.filter(pk=int(text)).first() if text.isdigit() else None
    match = match or qs.filter(slug=text).first()
    if match is None and (pk := parse_brief_ref(text)) is not None:
        match = qs.filter(pk=pk).first()
    if match is None:
        raise LookupFailed(f"Unknown brief '{value}'.")
    return match


MILESTONE_REF_RE = re.compile(r"^m-?\s*(\d+)$", re.IGNORECASE)


def parse_milestone_ref(value):
    """The primary key in a milestone ref like `M-12` or `m12`; None if `value` isn't one."""
    match = MILESTONE_REF_RE.match(str(value or "").strip())
    return int(match.group(1)) if match else None


def resolve_milestone(value):
    """A milestone by ref (`M-12`) or ID."""
    if isinstance(value, Milestone):
        return value
    if value is None or value == "":
        raise LookupFailed("Milestone ref (e.g. M-12) or id is required.")
    text = str(value).strip()
    pk = int(text) if text.isdigit() else parse_milestone_ref(text)
    match = Milestone.objects.select_related("project").filter(pk=pk).first() if pk else None
    if match is None:
        raise LookupFailed(f"Unknown milestone '{value}'.")
    return match


PROMPT_REF_RE = re.compile(r"^i-?\s*(\d+)(?:\s*(?:v|\.|@|/)\s*(\d+))?$", re.IGNORECASE)


def parse_prompt_ref(value):
    """`(prompt pk, version number or None)` from `I-1`, `i1`, `I-1 v3`, `I-1v3`, `I-1.3`, `I-1@3` or `I-1/3`."""
    match = PROMPT_REF_RE.match(str(value or "").strip())
    if not match:
        return None
    version = int(match.group(2)) if match.group(2) else None
    return int(match.group(1)), version


def resolve_prompt(value):
    """A prompt by ref (`I-1`) or ID. A bare integer is the prompt id, never a version."""
    if isinstance(value, Prompt):
        return value
    if value is None or value == "":
        raise LookupFailed("Prompt ref (e.g. I-1) or id is required.")
    text = str(value).strip()
    parsed = parse_prompt_ref(text)
    pk = int(text) if text.isdigit() else (parsed[0] if parsed else None)
    match = Prompt.objects.select_related("brief__project").filter(pk=pk).first() if pk else None
    if match is None:
        raise LookupFailed(f"Unknown prompt '{value}'.")
    return match


def resolve_prompt_version(value, version=None):
    """
    A version from `I-1 v3` (or `.` `@` `/`), a prompt ref plus a version number or `"latest"`, or a prompt
    ref alone (the latest version).
    """
    if isinstance(value, PromptVersion):
        return value
    if value is None or value == "":
        raise LookupFailed("Prompt ref (e.g. I-1 v3) or id is required.")
    text = str(value).strip()
    parsed = parse_prompt_ref(text)
    if text.isdigit():
        prompt = resolve_prompt(text)
        number = version
    elif parsed:
        prompt = resolve_prompt(parsed[0])
        number = parsed[1] if parsed[1] is not None else version
    else:
        raise LookupFailed(f"Unknown prompt '{value}'.")
    if number in (None, "", "latest"):
        match = prompt.versions.order_by("-number").first()
        if match is None:
            raise LookupFailed(f"Prompt {prompt.ref} has no versions.")
        return match
    try:
        number = int(number)
    except (TypeError, ValueError) as exc:
        raise LookupFailed(f"Prompt {prompt.ref} has no version {version}.") from exc
    match = prompt.versions.filter(number=number).first()
    if match is None:
        latest = prompt.versions.order_by("-number").values_list("number", flat=True).first()
        latest_label = latest if latest is not None else "none"
        raise LookupFailed(f"Prompt {prompt.ref} has no version {number} (latest is {latest_label}).")
    return match


LOG_SPACE_REF_RE = re.compile(r"^l-?\s*(\d+)$", re.IGNORECASE)


def resolve_log_space(value):
    """A log space by slug, ref (`L-3`) or ID."""
    if isinstance(value, LogSpace):
        return value
    if value is None or value == "":
        raise LookupFailed("Log space slug, ref (e.g. L-3) or id is required.")
    text = str(value).strip()
    qs = LogSpace.objects.select_related("project")
    match = qs.filter(slug=text).first() or qs.filter(slug=text.lower()).first()
    if match is None and text.isdigit():
        match = qs.filter(pk=int(text)).first()
    if match is None and (ref := LOG_SPACE_REF_RE.match(text)):
        match = qs.filter(pk=int(ref.group(1))).first()
    if match is None:
        raise LookupFailed(f"Unknown log space '{value}'.")
    return match


def project_filter_q(value, field="project"):
    """A Q matching rows whose project is `value` given by ref (`P-1`), ID, slug or name."""
    text = str(value).strip()
    q = Q(**{f"{field}__slug": text}) | Q(**{f"{field}__name__iexact": text})
    if text.isdigit():
        q |= Q(**{f"{field}__pk": int(text)})
    if (pk := parse_project_ref(text)) is not None:
        q |= Q(**{f"{field}__pk": pk})
    return q


def category_filter_q(value, field="category"):
    text = str(value).strip()
    q = Q(**{f"{field}__slug": text}) | Q(**{f"{field}__name__iexact": text})
    if text.isdigit():
        q |= Q(**{f"{field}__pk": int(text)})
    return q
