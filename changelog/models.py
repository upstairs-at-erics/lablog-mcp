import hashlib

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from changelog.defaults import default_author
from changelog.namelists import join_names, names_q, replace_name, split_names


def unique_slug(model, value, *, instance=None, max_length=200, **scope):
    """A slug of `value` not yet used by another `model` row (within `scope`), suffixed -2, -3…"""
    base = (slugify(value) or "item")[: max_length - 6]
    candidate, n = base, 2
    qs = model.objects.filter(**scope)
    if instance is not None and instance.pk:
        qs = qs.exclude(pk=instance.pk)
    while qs.filter(slug=candidate).exists():
        candidate = f"{base}-{n}"
        n += 1
    return candidate


hex_color = RegexValidator(r"^#[0-9a-fA-F]{6}$", "Use a hex colour like #3b82f6.")


class Project(models.Model):
    REF_PREFIX = "P-"

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default="#3b82f6", validators=[hex_color])
    sort_order = models.IntegerField(default=0)
    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(Project, self.name, instance=self, max_length=120)
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("project_changelog", args=[self.slug])

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `P-1` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""


class Category(models.Model):
    project = models.ForeignKey(Project, related_name="categories", on_delete=models.CASCADE)
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=120)
    color = models.CharField(max_length=7, default="#64748b", validators=[hex_color])
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ["project__sort_order", "sort_order", "name"]
        verbose_name_plural = "categories"
        constraints = [
            models.UniqueConstraint(fields=["project", "slug"], name="category_unique_project_slug"),
            models.UniqueConstraint(fields=["project", "name"], name="category_unique_project_name"),
        ]

    def __str__(self):
        return f"{self.project.name} / {self.name}"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(Category, self.name, instance=self, max_length=120, project=self.project)
        super().save(*args, **kwargs)


class NamedLookup(models.Model):
    """
    A lookup list (hosts, guests, services) offered on the change and brief forms. Entries store the value
    as text in `entry_field` (a name list when `multi`), so renaming a row rewrites that text and deleting
    one leaves history alone.
    """

    entry_field = None
    multi = False
    label = "item"

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        self.name = (self.name or "").strip()
        if "," in self.name:
            raise ValidationError({"name": "Names can't contain commas (they separate names in lists)."})
        clash = type(self).objects.filter(name__iexact=self.name).exclude(pk=self.pk)
        if self.name and clash.exists():
            raise ValidationError({"name": f"A {self.label} with that name already exists."})

    def save(self, *args, **kwargs):
        model = type(self)
        self.name = (self.name or "").strip()
        if not self.slug:
            self.slug = unique_slug(model, self.name, instance=self, max_length=120)
        previous = model.objects.filter(pk=self.pk).values_list("name", flat=True).first() if self.pk else None
        super().save(*args, **kwargs)
        if previous and previous != self.name:
            self._rename_on_entries(previous)

    def _entry_match(self, name):
        return names_q(self.entry_field, name) if self.multi else Q(**{f"{self.entry_field}__iexact": name})

    def _rename_on_entries(self, previous):
        field = self.entry_field
        for model in (ChangeEntry, Brief):
            rows = model.objects.filter(self._entry_match(previous))
            if not self.multi:
                rows.update(**{field: self.name})
                continue
            for pk, value in list(rows.values_list("pk", field)):
                model.objects.filter(pk=pk).update(**{field: replace_name(value, previous, self.name)})

    @property
    def usage_count(self):
        match = self._entry_match(self.name)
        return ChangeEntry.objects.filter(match).count() + Brief.objects.filter(match).count()


class Host(NamedLookup):
    entry_field = "host"
    multi = True
    label = "host"

    address = models.CharField(max_length=200, blank=True, help_text="IP, Tailscale address or FQDN.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(NamedLookup.Meta):
        pass


class Service(NamedLookup):
    entry_field = "service"
    label = "service"

    default_host = models.ForeignKey(
        Host, related_name="services", null=True, blank=True, on_delete=models.SET_NULL,
        help_text="Where it usually runs; a hint for forms and bots.",
    )

    class Meta(NamedLookup.Meta):
        pass


class Guest(NamedLookup):
    entry_field = "guest"
    multi = True
    label = "guest"

    default_host = models.ForeignKey(
        Host, related_name="guests", null=True, blank=True, on_delete=models.SET_NULL,
        help_text="The host it usually runs on.",
    )
    vmid = models.CharField("VM / CT id", max_length=40, blank=True, help_text="e.g. VM 108, CT 800.")

    class Meta(NamedLookup.Meta):
        pass


class TaggedEntry(models.Model):
    """Brief and ChangeEntry: `host` / `guest` hold canonical name lists (see changelog.namelists)."""

    guest = models.CharField(max_length=500, blank=True)
    host = models.CharField(max_length=500, blank=True)

    class Meta:
        abstract = True

    @property
    def hosts(self):
        return split_names(self.host)

    @property
    def guests(self):
        return split_names(self.guest)

    def normalize_names(self):
        self.host = join_names(self.host)
        self.guest = join_names(self.guest)


class Brief(TaggedEntry):
    class Status(models.TextChoices):
        IDEA = "idea", "Idea"
        QUEUED = "queued", "Queued"
        IN_PROGRESS = "in_progress", "In Progress"
        BLOCKED = "blocked", "Blocked"
        DONE = "done", "Done"
        REJECTED = "rejected", "Rejected"

    class Priority(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        URGENT = "urgent", "Urgent"

    REF_PREFIX = "B-"

    project = models.ForeignKey(Project, related_name="briefs", on_delete=models.PROTECT)
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=200, unique=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IDEA, db_index=True)
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.MEDIUM)
    description = models.TextField(blank=True)
    rationale = models.TextField(blank=True, default="")
    rejection_reason = models.TextField(blank=True)
    service = models.CharField(max_length=120, blank=True)
    source = models.CharField(max_length=120, blank=True)
    external_ref = models.CharField(max_length=200, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return self.title

    def clean(self):
        if self.status == self.Status.REJECTED and not self.rejection_reason.strip():
            raise ValidationError({"rejection_reason": "Give a reason when rejecting a brief."})

    def save(self, *args, **kwargs):
        self.normalize_names()
        if not self.slug:
            self.slug = unique_slug(Brief, self.title, instance=self)
        if self.status == self.Status.DONE and not self.completed_at:
            self.completed_at = timezone.now()
        elif self.status != self.Status.DONE:
            self.completed_at = None
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("brief_detail", args=[self.slug])

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `B-12` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""


class BriefNote(models.Model):
    brief = models.ForeignKey(Brief, related_name="notes", on_delete=models.CASCADE)
    body = models.TextField()
    author = models.CharField(max_length=120, default=default_author)
    status_change = models.CharField(max_length=60, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"Note on {self.brief} at {self.created_at:%Y-%m-%d %H:%M}"


class ChangeEntry(TaggedEntry):
    REF_PREFIX = "C-"

    project = models.ForeignKey(Project, related_name="changes", on_delete=models.PROTECT)
    category = models.ForeignKey(
        Category, related_name="changes", null=True, blank=True, on_delete=models.SET_NULL
    )
    brief = models.ForeignKey(Brief, related_name="changes", null=True, blank=True, on_delete=models.SET_NULL)
    entry_date = models.DateField(default=timezone.localdate, db_index=True)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    service = models.CharField(max_length=120, blank=True)
    source = models.CharField(max_length=120, blank=True)
    rollback_path = models.CharField(max_length=500, blank=True)
    external_ref = models.CharField(max_length=200, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-entry_date", "-created_at", "-id"]
        verbose_name_plural = "change entries"

    def __str__(self):
        return f"{self.entry_date} {self.title}"

    def clean(self):
        if self.category_id and self.project_id and self.category.project_id != self.project_id:
            raise ValidationError({"category": "That category belongs to a different project."})

    def save(self, *args, **kwargs):
        if self.category_id and self.project_id and self.category.project_id != self.project_id:
            raise ValidationError({"category": "That category belongs to a different project."})
        self.normalize_names()
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("change_detail", args=[self.pk])

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `C-145` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""


def hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ApiToken(models.Model):
    name = models.CharField(max_length=120)
    prefix = models.CharField(max_length=8)
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    can_read = models.BooleanField(default=True)
    can_write = models.BooleanField(default=True)
    allow_mcp = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @property
    def scopes(self):
        return [label for flag, label in ((self.can_read, "Read"), (self.can_write, "Write"), (self.allow_mcp, "MCP")) if flag]


class SystemSnapshot(models.Model):
    """One sample of database size and row counts, for the System page sparklines (at most one per hour)."""

    recorded_at = models.DateTimeField(auto_now_add=True)
    db_size_bytes = models.BigIntegerField(default=0)
    change_count = models.IntegerField(default=0)
    brief_count = models.IntegerField(default=0)
    note_count = models.IntegerField(default=0)

    class Meta:
        ordering = ["recorded_at"]

    def __str__(self):
        return f"System snapshot {self.recorded_at:%Y-%m-%d}"
