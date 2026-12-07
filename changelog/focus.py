"""
Global Project Focus: the navbar switcher scopes the Changelog, Briefs, Milestones and Logger pages to one project (or All
Projects). The choice lives in the session, so it lasts as long as the 30-day cookie and survives login and
logout. The REST API and MCP never read it; they stay stateless with explicit `project` filters.
"""

from urllib.parse import urlsplit

from django.contrib.auth.views import LogoutView
from django.http import Http404, QueryDict
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from changelog.models import Brief, ChangeEntry, LogSpace, Milestone, Project
from changelog.services.lookups import project_by_slug_or_ref

FOCUS_SESSION_KEY = "focused_project"
FILTERS_SESSION_PREFIX = "lablog_filters:"
ALL = "all"


def get_focused_project(request):
    """The focused Project, or None for All Projects (also when the saved slug no longer exists)."""
    if not hasattr(request, "session"):
        return None
    if not hasattr(request, "_focused_project"):
        slug = request.session.get(FOCUS_SESSION_KEY)
        project = Project.objects.filter(slug=slug).first() if slug else None
        if slug and project is None:
            request.session.pop(FOCUS_SESSION_KEY, None)
        request._focused_project = project
    return request._focused_project


def _category_fits(project, slug):
    return bool(project and slug and project.categories.filter(slug=slug).exists())


def set_focus(request, project):
    """Focus `project` (None = All Projects) and drop remembered category filters it doesn't own."""
    if project is None:
        request.session.pop(FOCUS_SESSION_KEY, None)
    else:
        request.session[FOCUS_SESSION_KEY] = project.slug
    request._focused_project = project
    for key in [k for k in request.session.keys() if k.startswith(FILTERS_SESSION_PREFIX)]:
        saved = request.session[key]
        if not isinstance(saved, dict) or "category" not in saved or _category_fits(project, saved["category"]):
            continue
        saved = dict(saved)
        del saved["category"]
        request.session[key] = saved


def _next_url(request, project):
    """Where to land after switching: the same page, unless it belongs to another project."""
    target = request.POST.get("next") or request.GET.get("next") or request.META.get("HTTP_REFERER") or "/"
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return "/"
    parts = urlsplit(target)
    path = parts.path or "/"
    try:
        match = resolve(path)
    except Resolver404:
        return "/"
    name, kwargs = match.url_name, match.kwargs
    if name in ("change_detail", "change_edit"):
        entry = ChangeEntry.objects.filter(pk=kwargs.get("pk")).first()
        if project and entry and entry.project_id != project.pk:
            return "/"
    elif name in ("brief_detail", "brief_edit"):
        brief = Brief.objects.filter(slug=kwargs.get("slug")).first()
        if project and brief and brief.project_id != project.pk:
            return "/briefs/"
    elif name in ("milestone_detail", "milestone_edit"):
        milestone = Milestone.objects.filter(pk=kwargs.get("pk")).first()
        if project and milestone and milestone.project_id != project.pk:
            return "/milestones/"
    elif name in ("log_view", "log_space_edit"):
        space = LogSpace.objects.filter(slug=kwargs.get("slug")).first()
        if project and space and space.project_id != project.pk:
            return reverse("log_setup")
    elif name in ("project_changelog", "focus"):
        return "/"
    query = QueryDict(parts.query, mutable=True)
    query.pop("page", None)
    query.pop("project", None)
    if "category" in query and not _category_fits(project, query.get("category")):
        query.pop("category")
    return f"{path}?{query.urlencode()}" if query else path


def _project_or_404(slug):
    project = project_by_slug_or_ref(slug)
    if project is None:
        raise Http404("No project with that slug or ref.")
    return project


@require_http_methods(["GET", "POST"])
def focus(request, slug):
    """`/focus/<slug>/` or `/focus/all/`: switch the global project focus, then go back."""
    project = None if slug == ALL else _project_or_404(slug)
    set_focus(request, project)
    return redirect(_next_url(request, project))


def project_focus(request, slug):
    """`/projects/<slug>/` (old bookmarks and links): focus that project and open the changelog."""
    set_focus(request, _project_or_404(slug))
    return redirect("changelog")


class FocusPreservingLogoutView(LogoutView):
    """Logout flushes the session; carry the project focus and remembered filters across."""

    def post(self, request, *args, **kwargs):
        kept = {
            key: value
            for key, value in request.session.items()
            if key == FOCUS_SESSION_KEY or key.startswith(FILTERS_SESSION_PREFIX)
        }
        response = super().post(request, *args, **kwargs)
        for key, value in kept.items():
            request.session[key] = value
        return response
