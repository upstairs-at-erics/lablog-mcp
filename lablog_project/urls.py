from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from changelog.focus import FocusPreservingLogoutView
from changelog.mcp import mcp_endpoint

urlpatterns = [
    path("admin/", admin.site.urls),
    path("login/", auth_views.LoginView.as_view(template_name="registration/login.html"), name="login"),
    path("logout/", FocusPreservingLogoutView.as_view(), name="logout"),
    path("api/v1/", include("changelog.api.urls")),
    path("mcp", mcp_endpoint, name="mcp"),
    path("mcp/", mcp_endpoint),
    path("", include("changelog.urls")),
]
