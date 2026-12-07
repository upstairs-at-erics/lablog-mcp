from django.db.models import ProtectedError
from django.db.models.functions import Length
from django.http import Http404
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.response import Response

from changelog.models import Brief, Category, ChangeEntry, Guest, Host, LogSpace, Milestone, Project, Prompt, PromptVersion, Service
from changelog.prompt_views import _raw_response
from changelog.services import briefs as workflow
from changelog.services import logs
from changelog.services.filters import (
    filter_briefs,
    filter_changes,
    filter_guests,
    filter_hosts,
    filter_milestones,
    filter_prompts,
    filter_services,
)
from changelog.services.lookups import (
    LookupFailed,
    project_by_slug_or_ref,
    project_filter_q,
    resolve_brief,
    resolve_change,
    resolve_guest,
    resolve_host,
    resolve_log_space,
    resolve_milestone,
    resolve_prompt,
    resolve_prompt_version,
    resolve_service,
)
from changelog.services.prompt_diff import unified_diff
from changelog.services.prompts import PromptError, add_version, create_prompt, set_status, update_prompt, version_public
from changelog.services.secret_check import SecretDetected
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
    LogSpaceSerializer,
    MilestoneSerializer,
    NoteInputSerializer,
    ProjectSerializer,
    PromptSerializer,
    PromptStatusWriteSerializer,
    PromptVersionWriteSerializer,
    PromptWriteSerializer,
    ServiceSerializer,
)


class ProtectedDeleteMixin:
    """Deleting a row other rows still point at (PROTECT) is a 409, not a 500."""

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {"detail": "Still referenced by changes, briefs, milestones or log spaces; reassign or delete those first."},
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


class MilestoneViewSet(viewsets.ModelViewSet):
    """`/api/v1/milestones/<ref like M-12, or id>/`; list filters: `?project=`, `?q=`, `?from=`, `?to=`, `?limit=`."""

    serializer_class = MilestoneSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_milestones(self.request.query_params, Milestone.objects.all())

    def get_object(self):
        try:
            milestone = resolve_milestone(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, milestone)
        return milestone


LOG_READ_PARAMS = ("severity", "appname", "function", "subfunction", "q", "date_from", "date_to", "unresolved")


def _entry_counts(spaces):
    try:
        return logs.stream_lengths(space.slug for space in spaces)
    except logs.LogError:
        return {}


def _open_failures(spaces):
    try:
        return logs.open_failure_counts(space.slug for space in spaces)
    except logs.LogError:
        return {}


class LogSpaceViewSet(viewsets.ModelViewSet):
    """
    `/api/v1/log-spaces/<slug, ref like L-3, or id>/`; list filters: `?project=`, `?active=true|false`.
    Scripts post to its `ingest_url` with no auth header (`POST /hooks/logs/<slug>/` and
    `POST /api/v1/logs/<slug>/ingest/`, 201 `{"id","slug","severity","date"}`).
    `POST /hooks/logs/<slug>/batch/` takes a JSON array of up to 500 entries (2 MB) and returns 201
    `{"accepted","rejected","ids"}`, or 400 when every entry is invalid. `GET …/entries/` reads the stream.
    """

    serializer_class = LogSpaceSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_field = "slug"
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        qs = LogSpace.objects.visible().select_related("project")
        if project := self.request.query_params.get("project"):
            qs = qs.filter(project_filter_q(project))
        active = self.request.query_params.get("active", "").strip().lower()
        if active in ("true", "1", "yes", "false", "0", "no"):
            qs = qs.filter(is_active=active in ("true", "1", "yes"))
        return qs

    def get_object(self):
        try:
            space = resolve_log_space(self.kwargs["slug"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, space)
        return space

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        rows = list(page if page is not None else queryset)
        context = {**self.get_serializer_context(), "entry_counts": _entry_counts(rows), "open_failures": _open_failures(rows)}
        data = LogSpaceSerializer(rows, many=True, context=context).data
        return self.get_paginated_response(data) if page is not None else Response(data)

    def perform_destroy(self, instance):
        slug = instance.slug
        instance.delete()
        logs.delete_stream(slug)

    @action(detail=True, methods=["get"])
    def entries(self, request, slug=None):
        """Newest first; filters `?severity=` (debug, info, success, warning, error, critical; one or
        comma-separated), `?appname=`, `?function=`,
        `?subfunction=`, `?q=`, `?date_from=` / `?from=`, `?date_to=` / `?to=`, `?unresolved=1`,
        `?limit=` (default 200, max 1000)."""
        space = self.get_object()
        params = request.query_params
        filters = {key: params.get(key) for key in LOG_READ_PARAMS if params.get(key)}
        filters.setdefault("date_from", params.get("from"))
        filters.setdefault("date_to", params.get("to"))
        try:
            result = logs.read_logs(space.slug, limit=params.get("limit"), **filters)
        except logs.LogValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except logs.LogError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(
            {
                "log_space": space.slug,
                "count": result["total"],
                "returned": len(result["entries"]),
                "complete": result["complete"],
                "entries": result["entries"],
            }
        )

    def _resolve(self, entry_id, *, resolve):
        space = self.get_object()
        try:
            entry = logs.resolve_entry(space.slug, entry_id) if resolve else logs.unresolve_entry(space.slug, entry_id)
        except logs.LogValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except logs.LogError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        if entry is None:
            return Response({"detail": "No log entry with that id."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"log_space": space.slug, "entry": entry})

    @action(detail=True, methods=["post"], url_path=r"entries/(?P<entry_id>[0-9]+-[0-9]+)/resolve")
    def resolve_entry(self, request, slug=None, entry_id=None):
        """Mark one entry resolved. Write scope. Already resolved is 200 and unchanged."""
        return self._resolve(entry_id, resolve=True)

    @action(detail=True, methods=["post"], url_path=r"entries/(?P<entry_id>[0-9]+-[0-9]+)/unresolve")
    def unresolve_entry(self, request, slug=None, entry_id=None):
        """Clear a resolution. Write scope. Already unresolved is 200 and unchanged."""
        return self._resolve(entry_id, resolve=False)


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
                author=values.get("author") or "operator",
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
        author = values.pop("author", "") or "operator"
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


def _secret_response(exc):
    findings = getattr(exc, "findings", [])
    field = findings[0]["field"] if findings else "detail"
    return Response(
        {field: [str(exc)], "secret_findings": [{"line": item["line"], "kind": item["kind"]} for item in findings]},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _prompt_call(exc):
    if isinstance(exc, SecretDetected):
        return _secret_response(exc)
    return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class PromptViewSet(viewsets.ModelViewSet):
    """`/api/v1/prompts/<ref like I-1>/`. List rows have no version text."""

    serializer_class = PromptSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    lookup_value_regex = "[^/]+"

    def get_queryset(self):
        return filter_prompts(self.request.query_params)

    def get_object(self):
        try:
            prompt = resolve_prompt(self.kwargs["pk"])
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        self.check_object_permissions(self.request, prompt)
        return filter_prompts({}, Prompt.objects.filter(pk=prompt.pk)).get()

    def create(self, request, *args, **kwargs):
        form = PromptWriteSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        try:
            brief = resolve_brief(data["brief"])
        except LookupFailed as exc:
            return Response({"brief": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            prompt = create_prompt(
                brief, title=data["title"], text=data["text"], target=data["target"], target_path=data["target_path"],
                change_summary=data["change_summary"], author=data["author"], source=data["source"], status=data["status"],
            )
        except (PromptError, SecretDetected) as exc:
            return _prompt_call(exc)
        version = prompt.versions.get()
        body = PromptSerializer(self.get_queryset().get(pk=prompt.pk)).data
        body["version"] = version_public(version)
        body["raw_url"] = version_public(version)["raw_url"]
        return Response(body, status=status.HTTP_201_CREATED)

    def retrieve(self, request, *args, **kwargs):
        prompt = self.get_object()
        include = request.query_params.get("include_text", "true").lower() not in ("0", "false", "no")
        try:
            version = resolve_prompt_version(prompt.ref, request.query_params.get("version") or "latest")
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        body = PromptSerializer(prompt).data
        body["version"] = version_public(version, include_text=include)
        return Response(body)

    def partial_update(self, request, *args, **kwargs):
        extra = set(request.data) - {"title", "target", "target_path"}
        if extra:
            return Response({"detail": "Only title, target and target_path can be changed."}, status=status.HTTP_400_BAD_REQUEST)
        prompt = self.get_object()
        try:
            update_prompt(
                prompt,
                title=request.data.get("title", prompt.title),
                target=request.data.get("target", prompt.target),
                target_path=request.data.get("target_path", prompt.target_path),
            )
        except (PromptError, SecretDetected) as exc:
            return _prompt_call(exc)
        return Response(PromptSerializer(self.get_object()).data)

    @action(detail=True, methods=["get", "post"], url_path="versions")
    def versions(self, request, pk=None):
        prompt = self.get_object()
        if request.method == "POST":
            form = PromptVersionWriteSerializer(data=request.data)
            form.is_valid(raise_exception=True)
            data = form.validated_data
            try:
                version = add_version(
                    prompt, text=data["text"], change_summary=data["change_summary"], author=data["author"], status=data["status"]
                )
            except (PromptError, SecretDetected) as exc:
                return _prompt_call(exc)
            return Response(version_public(version), status=status.HTTP_201_CREATED)
        rows = prompt.versions.defer("text").annotate(text_chars=Length("text"))
        return Response([version_public(version) for version in rows])

    @action(detail=True, methods=["get"], url_path=r"versions/(?P<number>[0-9]+)/raw")
    def version_raw(self, request, pk=None, number=None):
        prompt = self.get_object()
        version = prompt.versions.filter(number=number).first()
        if version is None:
            raise Http404(f"{prompt.ref} has no version {number}.")
        return _raw_response(version, request)

    @action(detail=True, methods=["get", "patch"], url_path=r"versions/(?P<number>[0-9]+)")
    def version_detail(self, request, pk=None, number=None):
        prompt = self.get_object()
        version = prompt.versions.filter(number=number).select_related("prompt").first()
        if version is None:
            raise Http404(f"{prompt.ref} has no version {number}.")
        if request.method == "GET":
            return Response(version_public(version, include_text=True))
        allowed = {"status", "result_summary", "applied_by", "applied_at", "changes"}
        if set(request.data) - allowed:
            return Response({"detail": "versions are immutable"}, status=status.HTTP_400_BAD_REQUEST)
        form = PromptStatusWriteSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        try:
            version = set_status(
                version,
                data.get("status"),
                result_summary=data["result_summary"] if "result_summary" in request.data else None,
                applied_by=data.get("applied_by") or "",
                applied_at=data.get("applied_at") or None,
                changes=data.get("changes") or (),
                author=data.get("applied_by") or "operator",
            )
        except (PromptError, SecretDetected) as exc:
            return _prompt_call(exc)
        return Response(version_public(version))

    @action(detail=True, methods=["get"], url_path="diff")
    def diff(self, request, pk=None):
        prompt = self.get_object()
        try:
            left = resolve_prompt_version(prompt.ref, request.query_params.get("from"))
            right = resolve_prompt_version(prompt.ref, request.query_params.get("to"))
        except LookupFailed as exc:
            raise Http404(str(exc)) from exc
        rows, stats = unified_diff(left.text, right.text, f"{prompt.ref} v{left.number}", f"{prompt.ref} v{right.number}")
        return Response({
            "from": left.number,
            "to": right.number,
            "added": stats["added"],
            "removed": stats["removed"],
            "diff": "\n".join(row["text"] for row in rows),
        })


@api_view(["GET"])
def system_status(request):
    return Response(status_summary())


@api_view(["GET"])
def system_tables(request):
    return Response(table_summary())
