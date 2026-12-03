"""Runtime defaults that come from the environment (see `LABLOG_DEFAULT_AUTHOR`)."""

from django.conf import settings


def default_author():
    """The author stored on a brief note when the caller doesn't supply one."""
    return (getattr(settings, "DEFAULT_AUTHOR", None) or "operator").strip() or "operator"
