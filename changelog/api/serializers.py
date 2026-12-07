from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from rest_framework import serializers

from changelog.models import (
    DEFAULT_LOG_APPNAME,
    LOG_SLUG_LENGTH,
    RESERVED_LOG_SLUGS,
    Brief,
    BriefNote,
    Category,
    ChangeEntry,
    Guest,
    Host,
    LogSpace,
    Milestone,
    Project,
    PromptVersion,
    Service,
    log_slug_validator,
)
from changelog.namelists import join_names, names_input, split_names
from changelog.services import briefs as workflow
from changelog.services.lookups import (
    LookupFailed,
    canonical_service,
    resolve_brief,
    resolve_category,
    resolve_host,
    resolve_project,
    resolve_prompt_version,
)


class LooseRef(serializers.Field):
    """Writes accept an ID, slug or name (resolved in the serializer's validate); reads give the slug."""

    def to_internal_value(self, data):
        if isinstance(data, (int, str)):
            return data
        raise serializers.ValidationError("Give an ID, slug or name.")

    def to_representation(self, value):
        return value.slug if value is not None else None


class ProjectRef(LooseRef):
    def to_internal_value(self, data):
        try:
            return resolve_project(super().to_internal_value(data))
        except LookupFailed as exc:
            raise serializers.ValidationError(str(exc)) from exc


class ProjectSerializer(serializers.ModelSerializer):
    ref = serializers.CharField(read_only=True)
    slug = serializers.SlugField(required=False, max_length=120)
    category_count = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = ["id", "ref", "name", "slug", "description", "color", "sort_order", "is_archived", "created_at", "category_count"]
        read_only_fields = ["id", "created_at"]

    def get_category_count(self, obj):
        return obj.categories.count()

    def validate_slug(self, value):
        qs = Project.objects.filter(slug=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A project with that slug already exists.")
        return value


class NamedLookupSerializer(serializers.ModelSerializer):
    """Shared by hosts and services: names unique ignoring case, slug optional (generated from the name)."""

    name = serializers.CharField(max_length=120)
    slug = serializers.SlugField(required=False, max_length=120)
    usage_count = serializers.IntegerField(read_only=True)

    def _others(self):
        model = self.Meta.model
        return model.objects.exclude(pk=self.instance.pk) if self.instance else model.objects.all()

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Name is required.")
        if "," in value:
            raise serializers.ValidationError("Names can't contain commas (they separate names in lists).")
        if self._others().filter(name__iexact=value).exists():
            raise serializers.ValidationError(f"A {self.Meta.model.label} with that name already exists.")
        return value

    def validate_slug(self, value):
        if self._others().filter(slug=value).exists():
            raise serializers.ValidationError(f"A {self.Meta.model.label} with that slug already exists.")
        return value


class HostSerializer(NamedLookupSerializer):
    class Meta:
        model = Host
        fields = ["id", "name", "slug", "address", "description", "is_active", "sort_order", "usage_count", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]


class HostRef(LooseRef):
    def to_internal_value(self, data):
        if data in (None, ""):
            return None
        try:
            return resolve_host(super().to_internal_value(data))
        except LookupFailed as exc:
            raise serializers.ValidationError(str(exc)) from exc


class ServiceSerializer(NamedLookupSerializer):
    default_host = HostRef(required=False, allow_null=True)
    default_host_name = serializers.CharField(source="default_host.name", read_only=True, default=None)

    class Meta:
        model = Service
        fields = [
            "id", "name", "slug", "default_host", "default_host_name", "description", "is_active", "sort_order",
            "usage_count", "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class GuestSerializer(NamedLookupSerializer):
    default_host = HostRef(required=False, allow_null=True)
    default_host_name = serializers.CharField(source="default_host.name", read_only=True, default=None)

    class Meta:
        model = Guest
        fields = [
            "id", "name", "slug", "vmid", "default_host", "default_host_name", "description", "is_active", "sort_order",
            "usage_count", "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class NameListField(serializers.Field):
    """
    Hosts / guests. Writes take one name, a comma-separated string or a list of names; reads give the
    stored summary text (`"pve1, pve2"`), or the list when `as_list`.
    """

    def __init__(self, *, as_list=False, **kwargs):
        self.as_list = as_list
        kwargs.setdefault("required", False)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if data is None:
            return []
        if isinstance(data, str) or (isinstance(data, (list, tuple)) and all(isinstance(item, str) for item in data)):
            return data
        raise serializers.ValidationError("Give a name, a comma-separated string or a list of names.")

    def to_representation(self, value):
        return split_names(value) if self.as_list else join_names(value)


class TaggedEntryFields(serializers.Serializer):
    host = NameListField()
    guest = NameListField()
    hosts = NameListField(as_list=True)
    guests = NameListField(as_list=True)


NAME_LIST_LIMIT = ChangeEntry._meta.get_field("host").max_length


def normalize_lookups(attrs):
    """
    Snap hosts, guests and the service to their lookup rows' canonical names (so `SeaweedFS` ≠ a new
    `seaweedfs`). `hosts` / `guests` lists win over the single `host` / `guest` strings.
    """
    for field, canonical in workflow.NAME_LIST_FIELDS.items():
        value = names_input(attrs, field)
        attrs.pop(f"{field}s", None)
        if value is None:
            continue
        attrs[field] = canonical(value)
        if len(attrs[field]) > NAME_LIST_LIMIT:
            raise serializers.ValidationError({field: f"Too many names ({NAME_LIST_LIMIT} characters at most)."})
    if "service" in attrs:
        attrs["service"] = canonical_service(attrs["service"])
    return attrs


class CategorySerializer(serializers.ModelSerializer):
    project = ProjectRef()
    project_name = serializers.CharField(source="project.name", read_only=True)
    slug = serializers.SlugField(required=False, max_length=120)

    class Meta:
        model = Category
        fields = ["id", "project", "project_name", "name", "slug", "description", "color", "sort_order"]
        read_only_fields = ["id"]
        validators = []

    def validate(self, attrs):
        project = attrs.get("project") or (self.instance.project if self.instance else None)
        others = Category.objects.filter(project=project)
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if "name" in attrs and others.filter(name=attrs["name"]).exists():
            raise serializers.ValidationError({"name": f"{project.name} already has a category with that name."})
        if attrs.get("slug") and others.filter(slug=attrs["slug"]).exists():
            raise serializers.ValidationError({"slug": f"{project.name} already has a category with that slug."})
        return attrs


class ChangeEntrySerializer(TaggedEntryFields, serializers.ModelSerializer):
    ref = serializers.CharField(read_only=True)
    project = ProjectRef()
    project_name = serializers.CharField(source="project.name", read_only=True)
    category = LooseRef(required=False, allow_null=True)
    category_name = serializers.CharField(source="category.name", read_only=True, default=None)
    brief = LooseRef(required=False, allow_null=True)
    brief_ref = serializers.CharField(source="brief.ref", read_only=True, default=None)
    prompt_version = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    prompt_ref = serializers.SerializerMethodField()
    url = serializers.CharField(source="get_absolute_url", read_only=True)

    class Meta:
        model = ChangeEntry
        fields = [
            "id", "ref", "project", "project_name", "category", "category_name", "brief", "brief_ref",
            "prompt_version", "prompt_ref", "entry_date", "title",
            "description", "guest", "host", "guests", "hosts", "service", "source", "rollback_path", "external_ref",
            "created_at", "updated_at", "url",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        project = attrs.get("project") or (self.instance.project if self.instance else None)
        if "category" in attrs:
            raw = attrs["category"]
            try:
                attrs["category"] = resolve_category(raw, project) if raw not in (None, "") else None
            except LookupFailed as exc:
                raise serializers.ValidationError({"category": str(exc)}) from exc
        elif self.instance and self.instance.category and self.instance.category.project_id != project.pk:
            attrs["category"] = None
        if "brief" in attrs:
            raw = attrs["brief"]
            try:
                attrs["brief"] = resolve_brief(raw) if raw not in (None, "") else None
            except LookupFailed as exc:
                raise serializers.ValidationError({"brief": str(exc)}) from exc
        if "prompt_version" in attrs:
            raw = attrs["prompt_version"]
            try:
                attrs["prompt_version"] = resolve_prompt_version(raw) if raw not in (None, "") else None
            except LookupFailed as exc:
                raise serializers.ValidationError({"prompt_version": str(exc)}) from exc
        version = attrs["prompt_version"] if "prompt_version" in attrs else getattr(self.instance, "prompt_version", None)
        brief = attrs["brief"] if "brief" in attrs else getattr(self.instance, "brief", None)
        project = attrs.get("project") or (self.instance.project if self.instance else None)
        if version is not None:
            prompt_brief = version.prompt.brief
            if brief is not None and brief.pk != prompt_brief.pk:
                raise serializers.ValidationError({"prompt_version": "that prompt belongs to a different brief"})
            if project is not None and prompt_brief.project_id != project.pk:
                raise serializers.ValidationError({
                    "prompt_version": (
                        f"Brief '{prompt_brief.ref}' belongs to {prompt_brief.project.name}, not {project.name}. "
                        "Clear the prompt version or link a prompt on a brief in the new project."
                    ),
                })
            if brief is None:
                attrs["brief"] = prompt_brief
        return normalize_lookups(attrs)

    def get_prompt_ref(self, obj):
        version = obj.prompt_version
        return version.prompt.ref if version is not None else None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        version = instance.prompt_version
        data["prompt_version"] = version.ref if version is not None else None
        return data


class MilestoneSerializer(serializers.ModelSerializer):
    ref = serializers.CharField(read_only=True)
    project = ProjectRef()
    project_name = serializers.CharField(source="project.name", read_only=True)
    url = serializers.CharField(source="get_absolute_url", read_only=True)

    class Meta:
        model = Milestone
        fields = [
            "id", "ref", "project", "project_name", "milestone_date", "title", "notes", "source",
            "created_at", "updated_at", "url",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_title(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Title is required.")
        return value


class LogSpaceSerializer(serializers.ModelSerializer):
    """`entry_count` comes from Redis: pass `entry_counts` ({slug: n}) in the context, else it is looked up (None if Redis is down)."""

    ref = serializers.CharField(read_only=True)
    project = ProjectRef()
    project_name = serializers.CharField(source="project.name", read_only=True)
    slug = serializers.CharField(required=False, allow_blank=True, max_length=LOG_SLUG_LENGTH)
    stream_key = serializers.CharField(read_only=True)
    ingest_url = serializers.SerializerMethodField()
    entry_count = serializers.SerializerMethodField()
    open_failure_count = serializers.SerializerMethodField()
    url = serializers.CharField(source="get_absolute_url", read_only=True)

    class Meta:
        model = LogSpace
        fields = [
            "id", "ref", "project", "project_name", "name", "slug", "description", "default_appname", "is_active",
            "stream_key", "ingest_url", "entry_count", "open_failure_count", "created_at", "updated_at", "url",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_slug(self, value):
        if self.instance is not None:
            if value != self.instance.slug:
                raise serializers.ValidationError("The slug is fixed once created (scripts' webhook URLs use it).")
            return value
        value = value.strip().lower()
        if not value:
            return ""
        if value in RESERVED_LOG_SLUGS:
            raise serializers.ValidationError(f"'{value}' is reserved; pick another slug.")
        try:
            log_slug_validator(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        if LogSpace.objects.filter(slug=value).exists():
            raise serializers.ValidationError("A log space with that slug already exists.")
        return value

    def create(self, validated_data):
        validated_data["default_appname"] = (validated_data.get("default_appname") or "").strip() or DEFAULT_LOG_APPNAME
        return super().create(validated_data)

    def get_ingest_url(self, obj):
        path = reverse("log_ingest", args=[obj.slug])
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path

    def get_entry_count(self, obj):
        if "entry_counts" in self.context:
            return self.context["entry_counts"].get(obj.slug)
        from changelog.services.logs import LogError, stream_lengths

        try:
            return stream_lengths([obj.slug]).get(obj.slug)
        except LogError:
            return None

    def get_open_failure_count(self, obj):
        if "open_failures" in self.context:
            return self.context["open_failures"].get(obj.slug)
        from changelog.services.logs import LogError, open_failure_counts

        try:
            return open_failure_counts([obj.slug]).get(obj.slug, 0)
        except LogError:
            return None


class BriefNoteSerializer(serializers.ModelSerializer):
    class Meta:
        model = BriefNote
        fields = ["id", "body", "author", "status_change", "created_at"]


class BriefSerializer(TaggedEntryFields, serializers.ModelSerializer):
    project = ProjectRef()
    project_name = serializers.CharField(source="project.name", read_only=True)
    slug = serializers.SlugField(required=False, max_length=200)
    ref = serializers.CharField(read_only=True)
    note_count = serializers.IntegerField(source="notes.count", read_only=True)
    prompt_count = serializers.IntegerField(source="prompts.count", read_only=True)
    url = serializers.CharField(source="get_absolute_url", read_only=True)

    class Meta:
        model = Brief
        fields = [
            "id", "ref", "project", "project_name", "title", "slug", "status", "priority", "description",
            "rationale", "rejection_reason", "guest", "host", "guests", "hosts", "service", "source", "external_ref",
            "created_at", "updated_at", "completed_at", "note_count", "prompt_count", "url",
        ]
        read_only_fields = ["id", "created_at", "updated_at", "completed_at"]

    def validate_slug(self, value):
        qs = Brief.objects.filter(slug=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A brief with that slug already exists.")
        return value

    def validate(self, attrs):
        status = attrs.get("status", self.instance.status if self.instance else Brief.Status.IDEA)
        reason = attrs.get("rejection_reason", self.instance.rejection_reason if self.instance else "")
        if status == Brief.Status.REJECTED and not (reason or "").strip():
            raise serializers.ValidationError({"rejection_reason": "Give a reason when rejecting a brief."})
        return normalize_lookups(attrs)


class BriefDetailSerializer(BriefSerializer):
    notes = BriefNoteSerializer(many=True, read_only=True)
    changes = serializers.SerializerMethodField()
    prompts = serializers.SerializerMethodField()

    class Meta(BriefSerializer.Meta):
        fields = BriefSerializer.Meta.fields + ["notes", "changes", "prompts"]

    def get_prompts(self, obj):
        from django.urls import reverse

        rows = []
        for prompt in obj.prompts.select_related("brief__project").with_version_state():
            applied_at = prompt.applied_at
            rows.append({
                "ref": prompt.ref,
                "title": prompt.title,
                "target": prompt.target,
                "target_path": prompt.target_path,
                "latest_version": prompt.latest_version,
                "status": prompt.status,
                "applied_version": prompt.applied_version,
                "applied_at": applied_at.isoformat() if applied_at else None,
                "version_count": prompt.version_count,
                "url": reverse("prompt_detail", args=[prompt.ref]),
                "raw_url": reverse("prompt_raw", args=[prompt.ref]),
            })
        return rows

    def get_changes(self, obj):
        return [
            {"id": c.id, "ref": c.ref, "entry_date": c.entry_date, "title": c.title, "url": c.get_absolute_url()}
            for c in obj.changes.order_by("-entry_date", "-id")
        ]


class NoteInputSerializer(serializers.Serializer):
    body = serializers.CharField(required=False, allow_blank=True, default="")
    author = serializers.CharField(required=False, allow_blank=True, default="operator", max_length=120)
    status = serializers.ChoiceField(choices=Brief.Status.choices, required=False, allow_blank=True)
    rejection_reason = serializers.CharField(required=False, allow_blank=True, default="")


class CompleteInputSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")
    author = serializers.CharField(required=False, allow_blank=True, default="operator", max_length=120)
    log_change = serializers.BooleanField(required=False, default=True)
    title = serializers.CharField(required=False, allow_blank=True, max_length=200)
    description = serializers.CharField(required=False, allow_blank=True)
    category = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    entry_date = serializers.DateField(required=False, allow_null=True)
    guest = NameListField()
    host = NameListField()
    guests = NameListField()
    hosts = NameListField()
    service = serializers.CharField(required=False, allow_blank=True)
    source = serializers.CharField(required=False, allow_blank=True)
    rollback_path = serializers.CharField(required=False, allow_blank=True)


def _prompt_text():
    return serializers.CharField(max_length=settings.LABLOG_PROMPT_MAX_CHARS, trim_whitespace=False)


class PromptWriteSerializer(serializers.Serializer):
    brief = serializers.CharField()
    title = serializers.CharField(max_length=200)
    text = _prompt_text()
    target = serializers.CharField(required=False, allow_blank=True, default="", max_length=200)
    target_path = serializers.CharField(required=False, allow_blank=True, default="", max_length=300)
    change_summary = serializers.CharField(required=False, allow_blank=True, default="", max_length=500)
    author = serializers.CharField(required=False, allow_blank=True, default="operator", max_length=120)
    source = serializers.CharField(required=False, allow_blank=True, default="", max_length=120)
    status = serializers.ChoiceField(choices=PromptVersion.Status.choices, required=False, default=PromptVersion.Status.DRAFT)


class PromptVersionWriteSerializer(serializers.Serializer):
    text = _prompt_text()
    change_summary = serializers.CharField(required=False, allow_blank=True, default="", max_length=500)
    author = serializers.CharField(required=False, allow_blank=True, default="operator", max_length=120)
    status = serializers.ChoiceField(choices=PromptVersion.Status.choices, required=False, default=PromptVersion.Status.DRAFT)


class PromptStatusWriteSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=PromptVersion.Status.choices, required=False)
    result_summary = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)
    applied_by = serializers.CharField(required=False, allow_blank=True, default="", max_length=120)
    applied_at = serializers.CharField(required=False, allow_blank=True)
    changes = serializers.ListField(child=serializers.CharField(), required=False)


class PromptSerializer(serializers.Serializer):
    """List and detail metadata. Never includes version text."""

    def to_representation(self, prompt):
        applied_at = getattr(prompt, "applied_at", None)
        return {
            "ref": prompt.ref,
            "title": prompt.title,
            "brief_ref": prompt.brief.ref,
            "project": prompt.brief.project.ref,
            "target": prompt.target,
            "target_path": prompt.target_path,
            "source": prompt.source,
            "latest_version": prompt.latest_version,
            "status": prompt.status,
            "applied_version": prompt.applied_version,
            "applied_at": applied_at.isoformat() if applied_at else None,
            "version_count": prompt.version_count,
            "url": reverse("prompt_detail", args=[prompt.ref]),
            "raw_url": reverse("prompt_raw", args=[prompt.ref]),
        }
