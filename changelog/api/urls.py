from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("projects", views.ProjectViewSet, basename="project")
router.register("categories", views.CategoryViewSet, basename="category")
router.register("changes", views.ChangeEntryViewSet, basename="change")
router.register("briefs", views.BriefViewSet, basename="brief")
router.register("hosts", views.HostViewSet, basename="host")
router.register("guests", views.GuestViewSet, basename="guest")
router.register("services", views.ServiceViewSet, basename="service")

app_name = "api"

urlpatterns = [
    path("system/status/", views.system_status, name="system-status"),
    path("system/tables/", views.system_tables, name="system-tables"),
    path("", include(router.urls)),
]
