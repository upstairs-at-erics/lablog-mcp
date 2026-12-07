"""
First middleware in the stack. A Logger webhook never needs sessions, CSRF, auth, messages or URL
resolution, and running that stack is most of the time before Redis sees the entry. Matching posts are
answered here; everything else is passed on untouched.

CanonicalHostMiddleware then sends browser page loads onto one host so the 30-day session cookie,
which browsers will not share between an IP and a hostname, stays with the host you actually use.
"""

import re

from django.conf import settings
from django.http import HttpResponseRedirect

from changelog.log_views import handle_ingest

_SLUG = r"[-a-zA-Z0-9_]+"
_PATHS = (
    (re.compile(rf"^/hooks/logs/(?P<slug>{_SLUG})/batch/$"), True),
    (re.compile(rf"^/hooks/logs/(?P<slug>{_SLUG})/$"), False),
    (re.compile(rf"^/api/v1/logs/(?P<slug>{_SLUG})/ingest/$"), False),
)


def match_ingest(path):
    """(slug, is_batch) when `path` is a webhook URL, else None."""
    for pattern, batch in _PATHS:
        matched = pattern.match(path)
        if matched:
            return matched.group("slug"), batch
    return None


class LogIngestFastPathMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        matched = match_ingest(request.path_info)
        if matched is None:
            return self.get_response(request)
        slug, batch = matched
        return handle_ingest(request, slug, batch=batch)


class CanonicalHostMiddleware:
    """Redirect browser page loads to CANONICAL_HOST. Webhooks, the API, and loopback stay put."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        canonical = getattr(settings, "CANONICAL_HOST", "")
        if not canonical or request.method not in {"GET", "HEAD"}:
            return self.get_response(request)
        if request.path_info.startswith(("/hooks/", "/api/", "/mcp")):
            return self.get_response(request)
        raw = request.get_host()
        host, sep, port = raw.rpartition(":")
        if not sep or not port.isdigit():
            host, port = raw, ""
        if host == canonical or host in {"localhost", "127.0.0.1"}:
            return self.get_response(request)
        target = f"{request.scheme}://{canonical}"
        if port and port not in {"80", "443"}:
            target += f":{port}"
        return HttpResponseRedirect(target + request.get_full_path())
