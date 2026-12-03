from django.db.models import ProtectedError
from django.http import Http404
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.response import Response

from changelog.defaults import default_author
from changelog.models import Brief, Category, ChangeEntry, Guest, Host, Project, Service
from changelog.services import briefs as workflow
from changelog.services.filters import filter_briefs, filter_changes, filter_guests, filter_hosts, filter_services
from changelog.services.lookups import (
    LookupFailed,
    project_by_slug_or_ref,
    project_filter_q,
    resolve_brief,
    resolve_change,
    resolve_guest,
    resolve_host,
    resolve_service,
)
from changelog.services.system import status_summary, table_summary

from .serializers import (
    BriefDetailSerializer,
    BriefNoteSerializer,
    BriefSerializer,
    CategorySerializer,
    ChangeEntrySerializer,
    CompleteInputSerializer,
    GuestSerializer,
    HostSerializer,
    NoteInputSerializer,
    ProjectSerializer,
    ServiceSerializer,
)


class ProtectedDeleteMixin:
    """Deleting a row other rows still point at (PROTECT) is a 409, not a 500."""

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {"detail": "Still referenced by changes or briefs; reassign or delete those first."},
                status=status.HTTP_409_CONFLICT,
            )


class ProjectViewSet(ProtectedDeleteMixin, viewsets.ModelViewSet):
    queryset = Project.objects.all()
    serializer_class = ProjectSerializer
    lookup_field = "slug"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_object(self):
        """`/api/v1/projects/<slug or ref like P-1>/`."""
        project = project_by_slug_or_ref(self.kwargs["slug"])
        if project is None:
            raise Http404("No project with that slug or ref.")
        self.check_object_permissions(self.request, project)
        return project


class HostViewSet(viewsets.ModelViewSet):
    """`/api/v1/hosts/<id, slug or name>/`; list filters: `?active=true|false`, `?q=`."""

    serializer_class = HostSerializer
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_hosts(self.request.query_params, Host.objects.all())

    def get_object(self):
        try:
            host = resolve_host(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, host)
        return host


class GuestViewSet(viewsets.ModelViewSet):
    """`/api/v1/guests/<id, slug or name>/`; list filters: `?active=true|false`, `?host=`, `?q=`."""

    serializer_class = GuestSerializer
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_guests(self.request.query_params, Guest.objects.all())

    def get_object(self):
        try:
            guest = resolve_guest(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, guest)
        return guest


class ServiceViewSet(viewsets.ModelViewSet):
    """`/api/v1/services/<id, slug or name>/`; list filters: `?active=true|false`, `?host=`, `?q=`."""

    serializer_class = ServiceSerializer
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_services(self.request.query_params, Service.objects.all())

    def get_object(self):
        try:
            service = resolve_service(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, service)
        return service


class CategoryViewSet(viewsets.ModelViewSet):
    serializer_class = CategorySerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        qs = Category.objects.select_related("project")
        if project := self.request.query_params.get("project"):
            qs = qs.filter(project_filter_q(project))
        return qs


class ChangeEntryViewSet(viewsets.ModelViewSet):
    """`/api/v1/changes/<ref like C-145, or id>/`."""

    serializer_class = ChangeEntrySerializer
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_changes(self.request.query_params, ChangeEntry.objects.all())

    def get_object(self):
        try:
            entry = resolve_change(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, entry)
        return entry


class BriefViewSet(viewsets.ModelViewSet):
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_briefs(self.request.query_params, Brief.objects.all())

    def get_serializer_class(self):
        return BriefDetailSerializer if self.action == "retrieve" else BriefSerializer

    def get_object(self):
        try:
            brief = resolve_brief(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, brief)
        return brief

    def destroy(self, request, *args, **kwargs):
        brief = self.get_object()
        brief.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def notes(self, request, pk=None):
        brief = self.get_object()
        data = NoteInputSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        try:
            note = workflow.add_note(
                brief,
                values.get("body", ""),
                author=values.get("author") or default_author(),
                status=values.get("status") or None,
                rejection_reason=values.get("rejection_reason", ""),
            )
        except workflow.WorkflowError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        brief.refresh_from_db()
        return Response(
            {"note": BriefNoteSerializer(note).data, "brief": BriefSerializer(brief).data},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        brief = self.get_object()
        data = CompleteInputSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        note = values.pop("note", "")
        author = values.pop("author", "") or default_author()
        log_change = values.pop("log_change", True)
        try:
            brief, note_obj, entry = workflow.complete_brief(
                brief, note=note, author=author, log_change=log_change, change=values
            )
        except workflow.WorkflowError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        brief.refresh_from_db()
        return Response(
            {
                "brief": BriefDetailSerializer(brief).data,
                "note": BriefNoteSerializer(note_obj).data,
                "change": ChangeEntrySerializer(entry).data if entry else None,
            },
            status=status.HTTP_200_OK,
        )


@api_view(["GET"])
def system_status(request):
    return Response(status_summary())


@api_view(["GET"])
def system_tables(request):
    return Response(table_summary())
