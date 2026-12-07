"""
Web UI. Every read page is open (the app sits behind Tailscale); anything that changes data needs a login.
"""

from collections import defaultdict
from datetime import timedelta
from itertools import groupby
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, ProtectedError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from changelog.focus import get_focused_project
from changelog.services.live import live_stamp, parse_keys
from changelog.forms import BriefForm, CategoryForm, ChangeEntryForm, CompleteForm, MilestoneForm, NoteForm, ProjectForm
from changelog.models import Brief, Category, ChangeEntry, Guest, Host, LogSpace, Milestone, Project, Service
from changelog.services import briefs as workflow
from changelog.services import dashboard as dash
from changelog.services import logs
from changelog.services.charts import _month_label, bar_chart_svg, multi_line_svg, stacked_area_svg
from changelog.services.lookups import LookupFailed, parse_brief_ref, parse_change_ref, parse_milestone_ref, resolve_prompt_version
from changelog.services.markdown_render import render_markdown
from changelog.services.filters import (
    BRIEF_SORTS,
    CHANGE_FILTER_KEYS,
    CHANGE_SORTS,
    DEFAULT_BRIEF_SORT,
    DEFAULT_CHANGE_SORT,
    MILESTONE_FILTER_KEYS,
    filter_briefs,
    filter_changes,
    filter_milestones,
    sort_choices,
)

CHANGES_PER_PAGE = 50
BRIEFS_PER_PAGE = 50
MILESTONES_PER_PAGE = 50
# The navbar Project Focus owns `project`, so it is neither a page filter nor remembered per page.
CHANGE_LIST_KEYS = [key for key in CHANGE_FILTER_KEYS if key != "project"] + ["sort"]
BRIEF_LIST_KEYS = ["status", "priority", "host", "guest", "service", "q", "sort"]
MILESTONE_LIST_KEYS = [key for key in MILESTONE_FILTER_KEYS if key != "project"]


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


def restore_or_remember(request, name, keys, defaults=None, passthrough=()):
    """
    Keeps a list page's filter/sort settings in the session. A bare visit restores the saved query (by
    redirect, so links and the address bar stay honest); `?reset` forgets it; any visit carrying one of
    `keys` (even blank) saves the ones that are neither blank nor their default. Returns a redirect or None.
    `passthrough` params (view-only state such as a highlight term) don't count as filters and ride along.
    """
    defaults = defaults or {}
    session_key = f"lablog_filters:{name}"
    carried = {key: request.GET[key] for key in passthrough if request.GET.get(key)}
    if "reset" in request.GET:
        request.session.pop(session_key, None)
        return redirect(f"{request.path}?{urlencode(carried)}" if carried else request.path)
    if not set(request.GET) - set(passthrough):
        saved = {key: value for key, value in (request.session.get(session_key) or {}).items() if key in keys}
        if saved:
            return redirect(f"{request.path}?{urlencode({**saved, **carried})}")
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


CHANGE_LAYOUTS = ("compact", "standard")
CHANGE_LAYOUT_KEY = "lablog_filters:changelog:layout"


def _remember_change_layout(request):
    """Compact is the default and is not written into the address. Standard is remembered and kept on the URL."""
    raw = request.GET.get("layout", "").strip()
    if "layout" in request.GET and raw not in CHANGE_LAYOUTS:
        request.session.pop(CHANGE_LAYOUT_KEY, None)
        params = request.GET.copy()
        params.pop("layout")
        return redirect(f"{request.path}?{params.urlencode()}" if params else request.path)
    if raw == "standard":
        request.session[CHANGE_LAYOUT_KEY] = "standard"
    elif raw == "compact":
        request.session.pop(CHANGE_LAYOUT_KEY, None)
    elif request.session.get(CHANGE_LAYOUT_KEY) == "standard":
        params = request.GET.copy()
        params["layout"] = "standard"
        return redirect(f"{request.path}?{params.urlencode()}")
    return None


def changelog(request):
    if restored := _remember_change_layout(request):
        return restored
    if restored := restore_or_remember(request, "changelog", CHANGE_LIST_KEYS, {"sort": DEFAULT_CHANGE_SORT}, passthrough=["layout"]):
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
            "layout": "standard" if request.GET.get("layout") == "standard" else "compact",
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
    entry = get_object_or_404(
        ChangeEntry.objects.select_related("project", "category", "brief", "prompt_version__prompt__brief"), pk=pk
    )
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
    if raw := request.GET.get("prompt_version"):
        try:
            version = resolve_prompt_version(raw)
        except LookupFailed:
            version = None
        if version is not None:
            initial["prompt_version"] = version
            initial.setdefault("brief", version.prompt.brief)
            initial.setdefault("project", version.prompt.brief.project)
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


def _brief_prompts(brief):
    from changelog.prompt_views import prompts_for_brief

    return prompts_for_brief(brief)


@login_required
@require_POST
def markdown_preview(request):
    """Sanitised HTML for a markdown field, so the editor can preview as you type."""
    html = render_markdown(request.POST.get("text", ""))
    if not html:
        html = '<span class="text-body-secondary">Markdown preview</span>'
    return HttpResponse(html)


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
        autosave = request.headers.get("X-Autosave") == "1"
        previous_status = brief.status
        if request.method == "POST" and form.is_valid():
            # The bound form has already written the new status onto the instance. Put the old one
            # back so update_status records "old → new" the same way a note or an MCP status change does.
            recorded = True
            if form.cleaned_data["status"] != previous_status:
                brief.status = previous_status
                try:
                    workflow.update_status(
                        brief,
                        form.cleaned_data["status"],
                        author="operator",
                        rejection_reason=form.cleaned_data.get("rejection_reason", ""),
                    )
                except workflow.WorkflowError as exc:
                    recorded = False
                    if autosave:
                        return JsonResponse({"ok": False, "errors": {"status": [str(exc)]}}, status=400)
                    form.add_error("status", str(exc))
            if recorded:
                form.save()
                if autosave:
                    return JsonResponse({"ok": True})
                messages.success(request, "Brief saved.")
                return redirect(brief)
        if autosave and request.method == "POST":
            return JsonResponse(
                {"ok": False, "errors": {key: [str(item) for item in value] for key, value in form.errors.items()}},
                status=400,
            )
    return render(
        request,
        "changelog/brief_detail.html",
        {
            "brief": brief,
            "form": form,
            "notes": brief.notes.all(),
            "changes": brief.changes.select_related("project", "category"),
            "prompts": _brief_prompts(brief),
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


# -- milestones -----------------------------------------------------------------------


def milestone_list(request):
    if restored := restore_or_remember(request, "milestones", MILESTONE_LIST_KEYS):
        return restored
    project = get_focused_project(request)
    params = _scoped_params(request, project)
    page = Paginator(filter_milestones(params), MILESTONES_PER_PAGE).get_page(request.GET.get("page"))
    filters = {key: params.get(key, "") for key in MILESTONE_LIST_KEYS}
    return render(
        request,
        "changelog/milestone_list.html",
        {
            "project": project,
            "page": page,
            "total": page.paginator.count,
            "filters": filters,
            "filtered": any(filters.values()),
            "page_query": _query_without(request, "page"),
        },
    )


def milestone_detail(request, pk):
    """The milestone page: an editable form when logged in, read-only otherwise."""
    if login := _login_to_post(request):
        return login
    milestone = get_object_or_404(Milestone.objects.select_related("project"), pk=pk)
    form = None
    if request.user.is_authenticated:
        form = MilestoneForm(request.POST or None, instance=milestone)
        if request.method == "POST" and form.is_valid():
            saved = form.save()
            messages.success(request, "Milestone saved.")
            return redirect(saved)
    return render(request, "changelog/milestone_detail.html", {"milestone": milestone, "form": form})


def milestone_ref(request, ref):
    """`/milestones/M-12/` (the ref a bot quotes) redirects to the milestone."""
    pk = parse_milestone_ref(ref)
    if pk is None:
        raise Http404("No milestone with that ref.")
    return redirect(get_object_or_404(Milestone, pk=pk))


@login_required
def milestone_create(request):
    initial = {}
    if project := Project.objects.filter(slug=request.GET.get("project", "")).first() or get_focused_project(request):
        initial["project"] = project
    form = MilestoneForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, "Milestone saved.")
        return redirect(saved)
    return render(request, "changelog/milestone_form.html", {"form": form})


@login_required
def milestone_edit(request, pk):
    """Editing happens on the milestone page itself; `/edit/` links and form posts land there."""
    if request.method == "POST":
        return milestone_detail(request, pk)
    return redirect(get_object_or_404(Milestone, pk=pk))


@login_required
@require_POST
def milestone_delete(request, pk):
    milestone = get_object_or_404(Milestone, pk=pk)
    milestone.delete()
    messages.success(request, f"Deleted milestone “{milestone.title}”.")
    return redirect("milestone_list")


# -- dashboard ------------------------------------------------------------------------


DASH_TABS = ("briefs", "changes", "logs")
CHANGE_PERIOD_KEY = "lablog_filters:dashboard:changes"
CHANGE_PERIOD_CHART = {
    "day": ("Changes per day", "Day"),
    "week": ("Changes per week", "Week of"),
    "month": ("Changes per month", "Month of"),
}


def _remember_change_period(request):
    """Week is the default and stays off the address. Day and month are remembered and kept on the URL."""
    raw = request.GET.get("period", "").strip()
    if "period" in request.GET and raw not in dash.CHANGE_PERIODS:
        request.session.pop(CHANGE_PERIOD_KEY, None)
        params = request.GET.copy()
        params.pop("period")
        return redirect(f"{request.path}?{params.urlencode()}" if params else request.path)
    if raw in ("day", "month"):
        request.session[CHANGE_PERIOD_KEY] = raw
    elif raw == "week":
        request.session.pop(CHANGE_PERIOD_KEY, None)
    elif request.session.get(CHANGE_PERIOD_KEY) in ("day", "month"):
        params = request.GET.copy()
        params["period"] = request.session[CHANGE_PERIOD_KEY]
        return redirect(f"{request.path}?{params.urlencode()}")
    return None


def dashboard(request):
    if restored := _remember_change_period(request):
        return restored
    project = get_focused_project(request)
    briefs = Brief.objects.all()
    changes = ChangeEntry.objects.all()
    if project:
        briefs, changes = briefs.filter(project=project), changes.filter(project=project)
    briefs = list(briefs)
    log_spaces = LogSpace.objects.visible()
    if project:
        log_spaces = log_spaces.filter(project=project)
    timelines = dash.status_timelines(briefs)
    over_time = dash.status_over_time(timelines)
    period = request.GET.get("period") if request.GET.get("period") in dash.CHANGE_PERIODS else "week"
    metrics = dash.changelog_metrics(changes, period=period)
    tab = request.GET.get("tab", "")
    chart_label, chart_tip = CHANGE_PERIOD_CHART[period]
    return render(
        request,
        "changelog/dashboard.html",
        {
            "project": project,
            "dash_tab": tab if tab in DASH_TABS else "briefs",
            "briefs": dash.brief_summary(briefs),
            "funnel": dash.funnel(timelines),
            "over_time": over_time,
            "over_time_chart": multi_line_svg(
                over_time["dates"], [s for s in over_time["series"] if any(s["values"])], label="Briefs by status over time"
            ),
            "metrics": metrics,
            "change_period": period,
            "weekly_chart": bar_chart_svg(
                metrics["points"], label=chart_label, tip=chart_tip, tick=_month_label if period == "month" else None
            ),
            "log_stats": (log_stats := dash.log_summary(log_spaces)),
            "log_severity_chart": stacked_area_svg(log_stats["dates"], log_stats["chart_series"], label="Severity over time"),
        },
    )


# -- projects & categories ------------------------------------------------------------

# A project star is yellow while any of its log spaces received an entry inside this window.
LOG_STAR_ACTIVE = timedelta(hours=24)
PROJECT_FILTERS = ("logging", "changes", "briefs")
PROJECT_FILTER_KEY = "projects:cards"


def _project_log_stars(projects):
    """empty / stale / active for projects that have visible log spaces; "" otherwise."""
    spaces = list(LogSpace.objects.visible().filter(project__in=projects))
    by_project = defaultdict(list)
    for space in spaces:
        by_project[space.project_id].append(space)
    info = None
    try:
        info = logs.stream_info(space.slug for space in spaces)
    except logs.LogError:
        info = None
    now = timezone.now()
    stars = {}
    for project in projects:
        owned = by_project.get(project.pk)
        if not owned:
            stars[project.pk] = ("", "")
            continue
        if info is None:
            stars[project.pk] = ("stale", "Log streams could not be read")
            continue
        newest = None
        any_entries = False
        for space in owned:
            row = info.get(space.slug) or {}
            if row.get("length"):
                any_entries = True
            moment = row.get("newest")
            if moment and (newest is None or moment > newest):
                newest = moment
        if newest and now - newest <= LOG_STAR_ACTIVE:
            stars[project.pk] = ("active", "Actively logging — an entry arrived in the last 24 hours")
        elif any_entries:
            stars[project.pk] = ("stale", "Logs are not recent — nothing in the last 24 hours")
        else:
            stars[project.pk] = ("empty", "Log spaces have no entries")
    return stars


def _clean_project_filters(source):
    """Only 1 and 0 count. Anything else is dropped so a bad query cannot stick."""
    return {key: source[key] for key in PROJECT_FILTERS if source.get(key) in ("0", "1")}


def _project_matches(project, filters):
    if "logging" in filters and (project.log_star == "active") != (filters["logging"] == "1"):
        return False
    if "changes" in filters and (project.change_total > 0) != (filters["changes"] == "1"):
        return False
    if "briefs" in filters and (project.brief_total > 0) != (filters["briefs"] == "1"):
        return False
    return True


@login_required
def manage_projects(request):
    if request.method == "GET":
        present = [key for key in PROJECT_FILTERS if key in request.GET]
        valid = _clean_project_filters(request.GET)
        if present and len(valid) != len(present):
            return redirect(f"{request.path}?{urlencode(valid)}" if valid else request.path)
        if restored := restore_or_remember(request, PROJECT_FILTER_KEY, list(PROJECT_FILTERS)):
            return restored
    edit_slug = request.POST.get("edit_slug", "").strip() if request.method == "POST" else ""
    open_edit = ""
    bound_edit = None
    if edit_slug:
        editing = get_object_or_404(Project, slug=edit_slug)
        bound_edit = ProjectForm(request.POST, instance=editing, prefix=editing.slug)
        if bound_edit.is_valid():
            saved = bound_edit.save()
            messages.success(request, f"Saved project {saved.name}.")
            return redirect("manage_projects")
        open_edit = editing.slug
    projects = Project.objects.annotate(
        change_total=Count("changes", distinct=True), brief_total=Count("briefs", distinct=True)
    ).prefetch_related("categories")
    stars = _project_log_stars(projects)
    if request.method == "GET":
        filters = _clean_project_filters(request.GET)
    else:
        filters = _clean_project_filters(request.session.get(f"lablog_filters:{PROJECT_FILTER_KEY}") or {})
    shown = []
    for project in projects:
        project.log_star, project.log_star_title = stars[project.pk]
        if project.slug != open_edit and not _project_matches(project, filters):
            continue
        project.edit_form = bound_edit if project.slug == open_edit else ProjectForm(instance=project, prefix=project.slug)
        shown.append(project)
    return render(
        request,
        "changelog/manage_projects.html",
        {"projects": shown, "open_edit": open_edit, "filters": filters, "filters_active": bool(filters)},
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
        messages.error(request, f"{project.name} still has changes, briefs, milestones or log spaces. Archive it instead, or move them first.")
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
