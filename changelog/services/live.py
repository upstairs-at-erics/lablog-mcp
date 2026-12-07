"""
Live refresh: list pages and the dashboard poll a cheap stamp and re-fetch themselves when it moves, so
entries a bot adds over the API or MCP show up without a reload. `logs:<slug>` keys follow an AppLogs
Redis Stream instead of a table.
"""

import re

from django.db.models import Count, Max

from changelog.models import Brief, BriefNote, ChangeEntry, Milestone, Prompt, PromptVersion

SOURCES = {
    "changes": ((ChangeEntry, "updated_at"),),
    "briefs": ((Brief, "updated_at"), (BriefNote, "created_at"), (Prompt, "updated_at"), (PromptVersion, "created_at")),
    "milestones": ((Milestone, "updated_at"),),
    "prompts": ((Prompt, "updated_at"), (PromptVersion, "created_at")),
}
LOG_KEY_RE = re.compile(r"^logs:([-a-zA-Z0-9_]{1,80})$")


def _log_stamp(slug):
    from changelog.services.logs import LogError, stream_stamp

    try:
        return stream_stamp(slug)
    except LogError:
        return "unavailable"


def live_stamp(keys):
    """A string that changes whenever a row behind any of `keys` is added, edited or deleted."""
    parts = []
    for key in keys:
        if match := LOG_KEY_RE.match(key):
            parts.append(_log_stamp(match.group(1)))
            continue
        for model, field in SOURCES.get(key, ()):
            latest = model.objects.aggregate(n=Count("id"), at=Max(field))
            parts.append(f"{latest['n']}-{latest['at'].timestamp() if latest['at'] else 0}")
    return ".".join(parts)


def parse_keys(value):
    return [key for key in str(value or "").split(",") if key in SOURCES or LOG_KEY_RE.match(key)]
