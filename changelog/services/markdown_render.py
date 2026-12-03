"""Markdown to sanitised HTML for descriptions and notes."""

import bleach
import markdown
from django.utils.safestring import mark_safe

ALLOWED_TAGS = sorted(
    set(bleach.sanitizer.ALLOWED_TAGS)
    | {
        "p", "pre", "code", "hr", "br", "h1", "h2", "h3", "h4", "h5", "h6",
        "table", "thead", "tbody", "tr", "th", "td", "img", "del", "span", "div",
    }
)
ALLOWED_ATTRIBUTES = {
    "a": ["href", "title", "rel", "target"],
    "img": ["src", "alt", "title"],
    "code": ["class"],
    "span": ["class"],
    "div": ["class"],
    "th": ["align"],
    "td": ["align"],
}


def render_markdown(text):
    if not text:
        return ""
    html = markdown.markdown(text, extensions=["fenced_code", "tables", "sane_lists", "nl2br"])
    clean = bleach.clean(html, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRIBUTES, protocols=["http", "https", "mailto"])
    clean = bleach.linkify(clean, callbacks=[bleach.callbacks.nofollow, bleach.callbacks.target_blank], skip_tags=["pre", "code"])
    return mark_safe(clean)
