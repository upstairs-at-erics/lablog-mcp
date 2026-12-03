"""
Web UI. Every read page is open (the app sits behind Tailscale); anything that changes data needs a login.
"""

from itertools import groupby
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, ProtectedError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from changelog.focus import get_focused_project
from changelog.services.live import live_stamp, parse_keys
from changelog.forms import BriefForm, CategoryForm, ChangeEntryForm, CompleteForm, NoteForm, ProjectForm
from changelog.models import Brief, Category, ChangeEntry, Guest, Host, Project, Service
from changelog.services import briefs as workflow
from changelog.services import dashboard as dash
from changelog.services.charts import bar_chart_svg, multi_line_svg
from changelog.services.lookups import parse_brief_ref, parse_change_ref
from changelog.services.filters import (
    BRIEF_SORTS,
    CHANGE_FILTER_KEYS,
    CHANGE_SORTS,
    DEFAULT_BRIEF_SORT,
    DEFAULT_CHANGE_SORT,
    filter_briefs,
    filter_changes,
    sort_choices,
)

CHANGES_PER_PAGE = 50
BRIEFS_PER_PAGE = 50
# The navbar Project Focus owns `project`, so it is neither a page filter nor remembered per page.
CHANGE_LIST_KEYS = [key for key in CHANGE_FILTER_KEYS if key != "project"] + ["sort"]
BRIEF_LIST_KEYS = ["status", "priority", "host", "guest", "service", "q", "sort"]


def _scoped_params(request, project):
    """The page's GET filters with `project` set from the focus; categories only apply within a project."""
    params = request.GET.copy()
    params.pop("project", None)
    if project:
        params["project"] = project.slug
    else:
        params.pop("category", None)
    return params


def filter_options(model, current=""):
    """Every name in a lookup table (retired ones too, for history) plus the current filter value."""
    names = list(model.objects.values_list("name", flat=True))
    current = (current or "").strip()
    if current and current.lower() not in {name.lower() for name in names}:
        names.append(current)
    return names


def restore_or_remember(request, name, keys, defaults=None):
    """
    Keeps a list page's filter/sort settings in the session. A bare visit restores the saved query (by
    redirect, so links and the address bar stay honest); `?reset` forgets it; any visit carrying one of
    `keys` (even blank) saves the ones that are neither blank nor their default. Returns a redirect or None.
    """
    defaults = defaults or {}
    session_key = f"lablog_filters:{name}"
    if "reset" in request.GET:
        request.session.pop(session_key, None)
        return redirect(request.path)
    if not request.GET:
        saved = {key: value for key, value in (request.session.get(session_key) or {}).items() if key in keys}
        if saved:
            return redirect(f"{request.path}?{urlencode(saved)}")
        return None
    if any(key in request.GET for key in keys):
        request.session[session_key] = {
            key: value for key in keys if (value := request.GET.get(key, "").strip()) and value != defaults.get(key)
        }
    return None


def _query_without(request, *keys):
    params = request.GET.copy()
    for key in keys:
        params.pop(key, None)
    return params.urlencode()


# -- changelog ------------------------------------------------------------------------


def live_stamp_view(request):
    """`/live/stamp/?keys=changes,briefs`: what the `{% live_marker %}` pages poll."""
    return JsonResponse({"stamp": live_stamp(parse_keys(request.GET.get("keys")))})


def changelog(request):
    if restored := restore_or_remember(request, "changelog", CHANGE_LIST_KEYS, {"sort": DEFAULT_CHANGE_SORT}):
        return restored
    project = get_focused_project(request)
    params = _scoped_params(request, project)
    qs = filter_changes(params)
    page = Paginator(qs, CHANGES_PER_PAGE).get_page(request.GET.get("page"))
    groups = [(day, list(entries)) for day, entries in groupby(page.object_list, key=lambda e: e.entry_date)]
    categories = project.categories.all() if project else Category.objects.none()
    filters = {key: params.get(key, "") for key in CHANGE_LIST_KEYS if key != "sort"}
    sort = request.GET.get("sort") if request.GET.get("sort") in CHANGE_SORTS else DEFAULT_CHANGE_SORT
    return render(
        request,
        "changelog/changelog.html",
        {
            "project": project,
            "categories": categories,
            "groups": groups,
            "page": page,
            "total": page.paginator.count,
            "filters": filters,
            "filtered": any(filters.values()),
            "sort": sort,
            "sort_choices": sort_choices(CHANGE_SORTS),
            "host_options": filter_options(Host, filters["host"]),
            "guest_options": filter_options(Guest, filters["guest"]),
            "service_options": filter_options(Service, filters["service"]),
            "customised": any(filters.values()) or sort != DEFAULT_CHANGE_SORT,
            "page_query": _query_without(request, "page"),
        },
    )


def _login_to_post(request):
    """Signed-out visitors can read detail pages; saving one sends them to log in first."""
    if request.method == "POST" and not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    return None


def _save_change(request, form):
    """Save a bound, valid ChangeEntryForm; None (with the error on the form) if the model rejects it."""
    try:
        saved = form.save()
    except ValidationError as exc:
        form.add_error(None, exc)
        return None
    messages.success(request, "Change saved.")
    return saved


def change_detail(request, pk):
    """The change page: an editable form when logged in, read-only otherwise."""
    if login := _login_to_post(request):
        return login
    entry = get_object_or_404(ChangeEntry.objects.select_related("project", "category", "brief"), pk=pk)
    form = None
    if request.user.is_authenticated:
        form = ChangeEntryForm(request.POST or None, instance=entry)
        if request.method == "POST" and form.is_valid() and (saved := _save_change(request, form)):
            return redirect(saved)
    return render(request, "changelog/change_detail.html", {"entry": entry, "form": form})


def _change_form(request):
    initial = {}
    if project := Project.objects.filter(slug=request.GET.get("project", "")).first() or get_focused_project(request):
        initial["project"] = project
    if brief := Brief.objects.filter(slug=request.GET.get("brief", "")).first():
        initial.update(brief=brief, project=brief.project, host=brief.host, guest=brief.guest, service=brief.service)
    form = ChangeEntryForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid() and (saved := _save_change(request, form)):
        return redirect(saved)
    return render(request, "changelog/change_form.html", {"form": form})


def change_ref(request, ref):
    """`/changes/C-145/` (the ref a bot quotes) redirects to the change."""
    pk = parse_change_ref(ref)
    if pk is None:
        raise Http404("No change with that ref.")
    return redirect(get_object_or_404(ChangeEntry, pk=pk))


@login_required
def change_create(request):
    return _change_form(request)


@login_required
def change_edit(request, pk):
    """Editing happens on the change page itself; old `/edit/` links and form posts land there."""
    if request.method == "POST":
        return change_detail(request, pk)
    return redirect(get_object_or_404(ChangeEntry, pk=pk))


@login_required
@require_POST
def change_delete(request, pk):
    entry = get_object_or_404(ChangeEntry, pk=pk)
    entry.delete()
    messages.success(request, f"Deleted change “{entry.title}”.")
    return redirect("changelog")


# -- briefs ---------------------------------------------------------------------------


def brief_list(request):
    if restored := restore_or_remember(request, "briefs", BRIEF_LIST_KEYS, {"sort": DEFAULT_BRIEF_SORT}):
        return restored
    project = get_focused_project(request)
    params = _scoped_params(request, project)
    if params.get("sort") not in BRIEF_SORTS:
        params["sort"] = DEFAULT_BRIEF_SORT
    base = filter_briefs(params, include_status=False)
    counts = dict(base.order_by().values_list("status").annotate(n=Count("id", distinct=True)))
    status = request.GET.get("status", "")
    qs = base.filter(status=status) if status else base
    page = Paginator(qs, BRIEFS_PER_PAGE).get_page(request.GET.get("page"))
    pills = [{"key": "", "label": "All", "count": sum(counts.values()), "active": not status}] + [
        {"key": key, "label": label, "count": counts.get(key, 0), "active": status == key}
        for key, label in Brief.Status.choices
    ]
    filters = {key: request.GET.get(key, "") for key in BRIEF_LIST_KEYS}
    filters["sort"] = filters["sort"] if filters["sort"] in BRIEF_SORTS else DEFAULT_BRIEF_SORT
    return render(
        request,
        "changelog/brief_list.html",
        {
            "project": project,
            "page": page,
            "pills": pills,
            "priorities": Brief.Priority.choices,
            "filters": filters,
            "sort_choices": sort_choices(BRIEF_SORTS),
            "host_options": filter_options(Host, filters["host"]),
            "guest_options": filter_options(Guest, filters["guest"]),
            "service_options": filter_options(Service, filters["service"]),
            "customised": any(filters[key] for key in BRIEF_LIST_KEYS if key not in ("status", "sort"))
            or filters["sort"] != DEFAULT_BRIEF_SORT,
            "status_query": _query_without(request, "status", "page"),
            "page_query": _query_without(request, "page"),
        },
    )


def brief_detail(request, slug):
    """The brief page: an editable form (plus notes and linked changes) when logged in, read-only otherwise."""
    if login := _login_to_post(request):
        return login
    brief = Brief.objects.select_related("project").filter(slug=slug).first()
    if brief is None:
        pk = parse_brief_ref(slug)
        target = get_object_or_404(Brief, pk=pk) if pk is not None else None
        if target is None:
            raise Http404("No brief with that slug or ref.")
        return redirect(target)
    form = None
    if request.user.is_authenticated:
        form = BriefForm(request.POST or None, instance=brief)
        if request.method == "POST" and form.is_valid():
            saved = form.save()
            messages.success(request, "Brief saved.")
            return redirect(saved)
    return render(
        request,
        "changelog/brief_detail.html",
        {
            "brief": brief,
            "form": form,
            "notes": brief.notes.all(),
            "changes": brief.changes.select_related("project", "category"),
            # Distinct ids so they don't clash with the edit form's fields on the same page.
            "note_form": NoteForm(auto_id="note_%s"),
            "complete_form": CompleteForm(brief=brief, auto_id="complete_%s"),
        },
    )


def _brief_form(request):
    initial = {}
    if project := Project.objects.filter(slug=request.GET.get("project", "")).first() or get_focused_project(request):
        initial["project"] = project
    form = BriefForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, "Brief saved.")
        return redirect(saved)
    return render(request, "changelog/brief_form.html", {"form": form})


@login_required
def brief_create(request):
    return _brief_form(request)


@login_required
def brief_edit(request, slug):
    """Editing happens on the brief page itself; old `/edit/` links and form posts land there."""
    if request.method == "POST":
        return brief_detail(request, slug)
    return redirect(get_object_or_404(Brief, slug=slug))


@login_required
@require_POST
def brief_delete(request, slug):
    brief = get_object_or_404(Brief, slug=slug)
    brief.delete()
    messages.success(request, f"Deleted brief “{brief.title}”.")
    return redirect("brief_list")


@login_required
@require_POST
def brief_add_note(request, slug):
    brief = get_object_or_404(Brief, slug=slug)
    form = NoteForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            workflow.add_note(
                brief,
                data["body"],
                author=data["author"],
                status=data["status"] or None,
                rejection_reason=data["rejection_reason"],
            )
        except workflow.WorkflowError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Note added.")
    else:
        messages.error(request, "Could not add that note.")
    return redirect(brief)


@login_required
@require_POST
def brief_complete(request, slug):
    brief = get_object_or_404(Brief.objects.select_related("project"), slug=slug)
    form = CompleteForm(request.POST, brief=brief)
    if not form.is_valid():
        messages.error(request, "Could not complete that brief.")
        return redirect(brief)
    data = form.cleaned_data
    try:
        _brief, _note, entry = workflow.complete_brief(
            brief,
            note=data["note"],
            author=data["author"],
            log_change=data["log_change"],
            change={
                "title": data["title"],
                "category": data["category"],
                "entry_date": data["entry_date"],
                "rollback_path": data["rollback_path"],
            },
        )
    except workflow.WorkflowError as exc:
        messages.error(request, str(exc))
        return redirect(brief)
    messages.success(request, "Brief marked done" + (" and change logged." if entry else "."))
    return redirect(brief)


# -- dashboard ------------------------------------------------------------------------


def dashboard(request):
    project = get_focused_project(request)
    briefs = Brief.objects.all()
    changes = ChangeEntry.objects.all()
    if project:
        briefs, changes = briefs.filter(project=project), changes.filter(project=project)
    briefs = list(briefs)
    timelines = dash.status_timelines(briefs)
    over_time = dash.status_over_time(timelines)
    metrics = dash.changelog_metrics(changes)
    return render(
        request,
        "changelog/dashboard.html",
        {
            "project": project,
            "briefs": dash.brief_summary(briefs),
            "funnel": dash.funnel(timelines),
            "over_time": over_time,
            "over_time_chart": multi_line_svg(
                over_time["dates"], [s for s in over_time["series"] if any(s["values"])], label="Briefs by status over time"
            ),
            "metrics": metrics,
            "weekly_chart": bar_chart_svg(metrics["weeks"], label="Changes per week"),
        },
    )


# -- projects & categories ------------------------------------------------------------


@login_required
def manage_projects(request):
    projects = Project.objects.annotate(
        change_total=Count("changes", distinct=True), brief_total=Count("briefs", distinct=True)
    ).prefetch_related("categories")
    return render(
        request,
        "changelog/manage_projects.html",
        {"projects": projects, "project_form": ProjectForm(), "category_form": CategoryForm()},
    )


@login_required
def project_edit(request, slug=None):
    project = get_object_or_404(Project, slug=slug) if slug else None
    form = ProjectForm(request.POST or None, instance=project)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Saved project {saved.name}.")
        return redirect("manage_projects")
    return render(request, "changelog/project_form.html", {"form": form, "project": project})


@login_required
@require_POST
def project_delete(request, slug):
    project = get_object_or_404(Project, slug=slug)
    try:
        project.delete()
    except ProtectedError:
        messages.error(request, f"{project.name} still has changes or briefs. Archive it instead, or move them first.")
    else:
        messages.success(request, f"Deleted project {project.name}.")
    return redirect("manage_projects")


@login_required
def category_edit(request, slug, pk=None):
    project = get_object_or_404(Project, slug=slug)
    category = get_object_or_404(Category, pk=pk, project=project) if pk else None
    form = CategoryForm(request.POST or None, instance=category, project=project)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Saved category {saved.name} in {project.name}.")
        return redirect(reverse("manage_projects") + f"#project-{project.slug}")
    return render(request, "changelog/category_form.html", {"form": form, "project": project, "category": category})


@login_required
@require_POST
def category_delete(request, slug, pk):
    category = get_object_or_404(Category, pk=pk, project__slug=slug)
    category.delete()
    messages.success(request, f"Deleted category {category.name}; its changes are now uncategorised.")
    return redirect(reverse("manage_projects") + f"#project-{slug}")


@login_required
@require_POST
def category_move(request, slug, pk, direction):
    """Swap a category with its neighbour; renumbers the project's categories 10, 20, 30…"""
    project = get_object_or_404(Project, slug=slug)
    ordered = list(project.categories.order_by("sort_order", "name"))
    index = next((i for i, c in enumerate(ordered) if c.pk == pk), None)
    if index is None:
        return redirect("manage_projects")
    target = index - 1 if direction == "up" else index + 1
    if 0 <= target < len(ordered):
        ordered[index], ordered[target] = ordered[target], ordered[index]
    for position, category in enumerate(ordered, start=1):
        if category.sort_order != position * 10:
            category.sort_order = position * 10
            category.save(update_fields=["sort_order"])
    return redirect(reverse("manage_projects") + f"#project-{slug}")
