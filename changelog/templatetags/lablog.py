from urllib.parse import urlencode

from django import template
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from changelog.namelists import split_names
from changelog.services.live import live_stamp, parse_keys
from changelog.services.markdown_render import render_markdown

register = template.Library()

STATUS_BADGES = {
    "idea": "text-bg-secondary",
    "queued": "text-bg-info",
    "in_progress": "text-bg-primary",
    "blocked": "text-bg-warning",
    "done": "text-bg-success",
    "rejected": "text-bg-danger",
}
PRIORITY_BADGES = {
    "low": "border border-secondary-subtle text-body-secondary",
    "medium": "border border-info-subtle text-info",
    "high": "border border-warning-subtle text-warning",
    "urgent": "text-bg-danger",
}


@register.filter
def markdown(text):
    return render_markdown(text)


@register.simple_tag
def status_badge(brief):
    return format_html('<span class="badge {}">{}</span>', STATUS_BADGES.get(brief.status, "text-bg-secondary"), brief.get_status_display())


@register.simple_tag
def priority_badge(brief):
    return format_html('<span class="badge {}">{}</span>', PRIORITY_BADGES.get(brief.priority, ""), brief.get_priority_display())


@register.simple_tag
def color_badge(obj, icon="", href=""):
    """A pill in the row's own colour (project or category); a filter link when `href` is given."""
    if obj is None:
        return ""
    icon_html = format_html('<i class="bi {} me-1"></i>', icon) if icon else ""
    style = format_html("background-color: {}22; color: {}; border: 1px solid {}66;", obj.color, obj.color, obj.color)
    if href:
        return format_html(
            '<a class="badge rounded-pill filter-link" style="{}" href="{}" title="Filter by {}">{}{}</a>',
            style, href, obj.name, icon_html, obj.name,
        )
    return format_html('<span class="badge rounded-pill" style="{}">{}{}</span>', style, icon_html, obj.name)


@register.simple_tag
def filter_url(base, **params):
    """`base` (a URL name or a path) with `params` as its query string, skipping blanks."""
    path = base if base.startswith("/") else reverse(base)
    query = urlencode({key: value for key, value in params.items() if value not in (None, "")})
    return f"{path}?{query}" if query else path


@register.simple_tag
def filter_url_for(base, key, value):
    """`filter_url` with the parameter name in a variable, e.g. a list partial shared by host / guest / source."""
    return filter_url(base, **{key: value})


@register.simple_tag
def focus_url(project, next_page="/", **params):
    """Switch the navbar Project Focus to `project`, then open `next_page` (a URL name or path) with `params`."""
    target = filter_url(next_page, **params)
    return f"{reverse('focus', args=[project.slug])}?{urlencode({'next': target})}"


@register.simple_tag
def filter_chip(href, value, icon, label="", css=""):
    """A host / guest / service value that links to the list filtered by it."""
    if not value:
        return ""
    prefix = format_html("{}: ", label) if label else ""
    return format_html(
        '<a class="filter-link {}" href="{}" title="Filter by {}"><i class="bi {} me-1"></i>{}{}</a>',
        css, href, value, icon, prefix, value,
    )


@register.simple_tag
def name_chips(base, field, value, icon, label="", css=""):
    """One filter chip per name in a host / guest list, each linking to `base` filtered by `field=<name>`."""
    return format_html_join(
        " ", "{}", ((filter_chip(filter_url(base, **{field: name}), name, icon, label, css),) for name in split_names(value))
    )


REF_BADGE_COLORS = {
    "B-": "border-info-subtle text-info",
    "C-": "border-success-subtle text-success",
    "P-": "border-warning-subtle text-warning",
}


@register.simple_tag
def ref_badge(obj):
    """A brief's (`B-12`), change's (`C-145`) or project's (`P-1`) short ref as a click-to-copy badge, for quoting to a bot."""
    return format_html(
        '<button type="button" class="badge text-bg-dark border {} font-monospace filter-link ref-badge" '
        'data-copy-text="{}" title="Copy ref to use with a bot">{}</button>',
        REF_BADGE_COLORS.get(obj.REF_PREFIX, ""), obj.ref, obj.ref,
    )


@register.simple_tag
def status_key_badge(key, label):
    return format_html('<span class="badge {}">{}</span>', STATUS_BADGES.get(key, "text-bg-secondary"), label)


@register.simple_tag
def live_marker(keys):
    """Hidden marker that turns on live refresh (base.html) for this page, watching `keys` like "changes,briefs"."""
    return format_html(
        '<span id="live-marker" hidden data-keys="{}" data-stamp="{}" data-url="{}"></span>',
        keys, live_stamp(parse_keys(keys)), reverse("live_stamp"),
    )
