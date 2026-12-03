from rest_framework import permissions

from changelog.models import ApiToken


class TokenScopePermission(permissions.BasePermission):
    """
    Everything needs authentication. Tokens need `can_read` for safe methods and `can_write` for the rest;
    a logged-in session may do both.
    """

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        token = request.auth if isinstance(request.auth, ApiToken) else None
        if token is None:
            return True
        if request.method in permissions.SAFE_METHODS:
            self.message = "This token does not have the read scope."
            return token.can_read
        self.message = "This token does not have the write scope."
        return token.can_write
