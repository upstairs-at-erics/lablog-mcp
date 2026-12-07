import re
from urllib.parse import urlencode

from django import template
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe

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


@register.filter
def hr_ago(value):
    """Whole hours since `value`, or minutes when it is under an hour."""
    if not value:
        return ""
    seconds = max(0, (timezone.now() - value).total_seconds())
    hours = int(seconds // 3600)
    if hours < 1:
        return f"{int(seconds // 60)} min ago"
    return f"{hours} hr ago"


@register.filter
def first_line(text):
    """First non-empty line, with a leading Markdown heading mark removed."""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        heading = re.match(r"^#{1,6}\s+(.*)$", stripped)
        if heading:
            stripped = heading.group(1).strip()
        return stripped[:160]
    return ""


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
    "M-": "border-primary-subtle text-primary-emphasis",
    "L-": "border-secondary text-body-secondary",
    "P-": "border-warning-subtle text-warning",
    "I-": "border-danger-subtle text-danger",
}


@register.simple_tag
def ref_badge(obj):
    """A brief's (`B-12`), change's (`C-145`), milestone's (`M-12`) or project's (`P-1`) short ref as a click-to-copy badge, for quoting to a bot."""
    return format_html(
        '<button type="button" class="badge text-bg-dark border {} font-monospace filter-link ref-badge" '
        'data-copy-text="{}" title="Copy ref to use with a bot">{}</button>',
        REF_BADGE_COLORS.get(obj.REF_PREFIX, ""), obj.ref, obj.ref,
    )


PROMPT_STATUS_BADGES = {
    "draft": "text-bg-secondary",
    "sent": "text-bg-info",
    "applied": "text-bg-success",
    "superseded": "text-bg-dark border",
}


@register.simple_tag
def prompt_status_choices():
    from changelog.models import PromptVersion

    return PromptVersion.Status.choices


@register.simple_tag
def prompt_status_badge(status):
    from changelog.models import PromptVersion

    label = dict(PromptVersion.Status.choices).get(status, status or "—")
    return format_html('<span class="badge {}">{}</span>', PROMPT_STATUS_BADGES.get(status, "text-bg-secondary"), label)


@register.simple_tag
def status_key_badge(key, label):
    return format_html('<span class="badge {}">{}</span>', STATUS_BADGES.get(key, "text-bg-secondary"), label)


@register.simple_tag
def live_marker(keys, interval=15000):
    """
    Hidden marker that turns on live refresh (base.html) for this page, watching `keys` like "changes,briefs"
    and polling every `interval` milliseconds.
    """
    return format_html(
        '<span id="live-marker" hidden data-keys="{}" data-stamp="{}" data-url="{}" data-live-interval="{}"></span>',
        keys, live_stamp(parse_keys(keys)), reverse("live_stamp"), int(interval),
    )


SEVERITY_BADGES = {
    "debug": "text-bg-secondary",
    "info": "text-bg-primary",
    "success": "text-bg-success",
    "warning": "text-bg-warning",
    "error": "text-bg-danger",
    "critical": "sev-critical",
}


@register.simple_tag
def severity_badge(severity):
    return format_html(
        '<span class="badge font-monospace text-uppercase sev-badge sev-{} {}">{}</span>',
        severity, SEVERITY_BADGES.get(severity, "text-bg-secondary"), severity,
    )


@register.simple_tag
def severity_metric(severity, count):
    """A colour-coded count pill for one severity on the log-space list."""
    return format_html(
        '<span class="badge rounded-pill sev-count sev-count-{} me-1" title="{}">{}</span>',
        severity, severity, count,
    )


# An obvious URL: scheme plus the run of non-space characters that follows. Trailing punctuation
# stays outside the link, and a preview cut off with … is left as text.
_LOG_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_URL_TRAIL = ".,;:!?)]}"


def _linkify_parts(text):
    """Escape `text`, wrapping each http(s) URL in a new-tab link. Nothing else becomes HTML."""
    parts, pos = [], 0
    for match in _LOG_URL.finditer(text or ""):
        parts.append(escape(text[pos:match.start()]))
        raw = match.group()
        trail = ""
        while raw and raw[-1] in _URL_TRAIL:
            trail = raw[-1] + trail
            raw = raw[:-1]
        cut_off = match.end() < len(text) and text[match.end()] == "…"
        if raw.lower() in {"http://", "https://"} or cut_off:
            parts.append(escape(match.group()))
        else:
            parts.append(format_html(
                '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>{}',
                raw, raw, trail,
            ))
        pos = match.end()
    parts.append(escape(text[pos:]))
    return "".join(str(part) for part in parts)


def _without_blank_lines(text):
    """Drop lines that are empty or only whitespace. Content lines keep their own spacing."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line for line in text.split("\n") if line.strip())


@register.filter
def linkify_log(text):
    """Plain log text → escaped HTML with blank lines removed and obvious URLs as links."""
    return mark_safe(_linkify_parts(_without_blank_lines(text)))


JSON_TOKEN = re.compile(
    r'(?P<key>"(?:\\.|[^"\\])*"(?=\s*:))|(?P<str>"(?:\\.|[^"\\])*")|(?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)'
    r"|(?P<lit>\btrue\b|\bfalse\b|\bnull\b)"
)


@register.filter
def json_highlight(text):
    """Pretty JSON text → HTML with each token escaped and wrapped in a `json-*` span (nothing is trusted)."""
    parts, pos = [], 0
    for match in JSON_TOKEN.finditer(text or ""):
        parts.append(escape(text[pos:match.start()]))
        token = _linkify_parts(match.group()) if match.lastgroup == "str" else escape(match.group())
        parts.append(format_html('<span class="json-{}">{}</span>', match.lastgroup, mark_safe(token)))
        pos = match.end()
    parts.append(escape(text[pos:]))
    return mark_safe("".join(str(part) for part in parts))
