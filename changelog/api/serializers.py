from rest_framework import serializers

from changelog.defaults import default_author

from changelog.models import Brief, BriefNote, Category, ChangeEntry, Guest, Host, Project, Service
from changelog.namelists import join_names, names_input, split_names
from changelog.services import briefs as workflow
from changelog.services.lookups import (
    LookupFailed,
    canonical_service,
    resolve_brief,
    resolve_category,
    resolve_host,
    resolve_project,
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
    stored summary text (`"node-1, node-2"`), or the list when `as_list`.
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
        fields = ["id", "project", "project_name", "name", "slug", "color", "sort_order"]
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
    url = serializers.CharField(source="get_absolute_url", read_only=True)

    class Meta:
        model = ChangeEntry
        fields = [
            "id", "ref", "project", "project_name", "category", "category_name", "brief", "brief_ref", "entry_date", "title",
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
        return normalize_lookups(attrs)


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
    url = serializers.CharField(source="get_absolute_url", read_only=True)

    class Meta:
        model = Brief
        fields = [
            "id", "ref", "project", "project_name", "title", "slug", "status", "priority", "description",
            "rationale", "rejection_reason", "guest", "host", "guests", "hosts", "service", "source", "external_ref",
            "created_at", "updated_at", "completed_at", "note_count", "url",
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

    class Meta(BriefSerializer.Meta):
        fields = BriefSerializer.Meta.fields + ["notes", "changes"]

    def get_changes(self, obj):
        return [
            {"id": c.id, "ref": c.ref, "entry_date": c.entry_date, "title": c.title, "url": c.get_absolute_url()}
            for c in obj.changes.order_by("-entry_date", "-id")
        ]


class NoteInputSerializer(serializers.Serializer):
    body = serializers.CharField(required=False, allow_blank=True, default="")
    author = serializers.CharField(required=False, allow_blank=True, default=default_author, max_length=120)
    status = serializers.ChoiceField(choices=Brief.Status.choices, required=False, allow_blank=True)
    rejection_reason = serializers.CharField(required=False, allow_blank=True, default="")


class CompleteInputSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")
    author = serializers.CharField(required=False, allow_blank=True, default=default_author, max_length=120)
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
