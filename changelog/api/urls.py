from django.urls import include, path
from rest_framework.routers import DefaultRouter

from changelog import log_views

from . import views

router = DefaultRouter()
router.register("projects", views.ProjectViewSet, basename="project")
router.register("categories", views.CategoryViewSet, basename="category")
router.register("changes", views.ChangeEntryViewSet, basename="change")
router.register("briefs", views.BriefViewSet, basename="brief")
router.register("prompts", views.PromptViewSet, basename="prompt")
router.register("milestones", views.MilestoneViewSet, basename="milestone")
router.register("log-spaces", views.LogSpaceViewSet, basename="log-space")
router.register("hosts", views.HostViewSet, basename="host")
router.register("guests", views.GuestViewSet, basename="guest")
router.register("services", views.ServiceViewSet, basename="service")

app_name = "api"

urlpatterns = [
    # Plain Django view (not DRF) so scripts can post without an API token: the slug is the only key.
    path("logs/<slug:slug>/ingest/", log_views.log_ingest, name="log-ingest"),
    path("system/status/", views.system_status, name="system-status"),
    path("system/tables/", views.system_tables, name="system-tables"),
    path("", include(router.urls)),
]
