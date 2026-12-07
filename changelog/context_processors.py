from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.db.models.functions import Lower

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
    "milestone_list": "milestones",
    "milestone_detail": "milestones",
    "milestone_create": "milestones",
    "milestone_edit": "milestones",
    "milestone_ref": "milestones",
    "prompt_list": "prompts",
    "prompt_detail": "prompts",
    "prompt_create": "prompts",
    "prompt_edit": "prompts",
    "prompt_delete": "prompts",
    "prompt_version_detail": "prompts",
    "prompt_version_add": "prompts",
    "prompt_version_raw": "prompts",
    "prompt_version_rendered": "prompts",
    "prompt_version_status": "prompts",
    "prompt_raw": "prompts",
    "prompt_diff": "prompts",
    "log_list": "logs",
    "log_view": "logs",
    "log_setup": "logs",
    "log_space_edit": "logs",
    "log_rotation": "system",
    "dashboard": "dashboard",
    "manage_projects": "system",
    "project_create": "system",
    "project_edit": "system",
    "category_create": "system",
    "category_edit": "system",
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
        "nav_projects": Project.objects.filter(is_archived=False).annotate(
            log_space_count=Count("log_spaces", filter=Q(log_spaces__is_hidden=False)),
        ).order_by(
            Case(
                When(log_space_count__gt=0, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            Lower("name"),
        ),
        "focused_project": get_focused_project(request),
        "nav_section": SECTIONS.get(url_name, ""),
        "nav_url_name": url_name,
    }
