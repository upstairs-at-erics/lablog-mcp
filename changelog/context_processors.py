from changelog.focus import get_focused_project
from changelog.models import Project

SECTIONS = {
    "changelog": "changelog",
    "change_detail": "changelog",
    "change_create": "changelog",
    "change_edit": "changelog",
    "change_ref": "changelog",
    "brief_list": "briefs",
    "brief_detail": "briefs",
    "brief_create": "briefs",
    "brief_edit": "briefs",
    "dashboard": "dashboard",
    "manage_projects": "projects",
    "project_create": "projects",
    "project_edit": "projects",
    "category_create": "projects",
    "category_edit": "projects",
    "system_status": "system",
    "system_tables": "system",
    "token_list": "system",
    "host_list": "system",
    "host_edit": "system",
    "guest_list": "system",
    "guest_edit": "system",
    "service_list": "system",
    "service_edit": "system",
}


def navigation(request):
    match = getattr(request, "resolver_match", None)
    url_name = match.url_name if match else None
    return {
        "nav_projects": Project.objects.filter(is_archived=False).only("name", "slug", "color"),
        "focused_project": get_focused_project(request),
        "nav_section": SECTIONS.get(url_name, ""),
        "nav_url_name": url_name,
    }
