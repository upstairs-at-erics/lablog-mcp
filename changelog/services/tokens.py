"""API & MCP bearer tokens: only the SHA-256 of a token is stored; the plaintext is shown once."""

import hmac
import secrets

from django.utils import timezone

from changelog.models import ApiToken, hash_token

TOKEN_PREFIX = "llg_"


def generate_raw_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def create_token(name, *, can_read=True, can_write=True, allow_mcp=True):
    """Returns (ApiToken, raw_token). The raw token is not recoverable afterwards."""
    raw = generate_raw_token()
    token = ApiToken.objects.create(
        name=name,
        prefix=raw[:8],
        token_hash=hash_token(raw),
        can_read=can_read,
        can_write=can_write,
        allow_mcp=allow_mcp,
    )
    return token, raw


def rotate_token(token):
    """Replace the secret (old one stops working immediately); returns the new raw token."""
    raw = generate_raw_token()
    token.prefix = raw[:8]
    token.token_hash = hash_token(raw)
    token.save(update_fields=["prefix", "token_hash"])
    return raw


def bearer_from_header(header):
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    ip = forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")
    return ip or None


def authenticate_raw(raw, ip=None):
    """The active ApiToken matching `raw`, with its last-used stamp updated; None if no match."""
    if not raw:
        return None
    digest = hash_token(raw)
    token = ApiToken.objects.filter(token_hash=digest, is_active=True).first()
    if token is None or not hmac.compare_digest(token.token_hash, digest):
        return None
    token.last_used_at = timezone.now()
    token.last_used_ip = ip
    ApiToken.objects.filter(pk=token.pk).update(last_used_at=token.last_used_at, last_used_ip=ip)
    return token


def authenticate_request(request):
    return authenticate_raw(bearer_from_header(request.META.get("HTTP_AUTHORIZATION")), client_ip(request))
