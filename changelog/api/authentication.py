from rest_framework import authentication, exceptions

from changelog.services.tokens import authenticate_request, bearer_from_header


class TokenUser:
    """Stands in for request.user when a call is authenticated by an ApiToken rather than a login."""

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False
    pk = None
    id = None

    def __init__(self, token):
        self.token = token
        self.username = f"token:{token.name}"

    def __str__(self):
        return self.username

    def get_username(self):
        return self.username


class BearerTokenAuthentication(authentication.BaseAuthentication):
    """`Authorization: Bearer llg_…` against active ApiToken rows. A present but bad token is a 401."""

    keyword = "Bearer"

    def authenticate(self, request):
        if bearer_from_header(request.META.get("HTTP_AUTHORIZATION")) is None:
            return None
        token = authenticate_request(request)
        if token is None:
            raise exceptions.AuthenticationFailed("Invalid or revoked API token.")
        return TokenUser(token), token

    def authenticate_header(self, request):
        return self.keyword


class CsrfSessionAuthentication(authentication.SessionAuthentication):
    """A logged-in browser session (CSRF enforced on writes)."""
