"""
Live refresh: list pages and the dashboard poll a cheap stamp and re-fetch themselves when it moves, so
entries a bot adds over the API or MCP show up without a reload.
"""

from django.db.models import Count, Max

from changelog.models import Brief, BriefNote, ChangeEntry

SOURCES = {
    "changes": ((ChangeEntry, "updated_at"),),
    "briefs": ((Brief, "updated_at"), (BriefNote, "created_at")),
}


def live_stamp(keys):
    """A string that changes whenever a row behind any of `keys` is added, edited or deleted."""
    parts = []
    for key in keys:
        for model, field in SOURCES.get(key, ()):
            latest = model.objects.aggregate(n=Count("id"), at=Max(field))
            parts.append(f"{latest['n']}-{latest['at'].timestamp() if latest['at'] else 0}")
    return ".".join(parts)


def parse_keys(value):
    return [key for key in str(value or "").split(",") if key in SOURCES]
