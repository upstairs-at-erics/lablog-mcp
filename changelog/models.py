import calendar
import hashlib
import secrets
import string
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models import Count, Max, OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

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
    description = models.TextField(blank=True)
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
    author = models.CharField(max_length=120, default="operator")
    status_change = models.CharField(max_length=60, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"Note on {self.brief} at {self.created_at:%Y-%m-%d %H:%M}"


class PromptQuerySet(models.QuerySet):
    def with_version_state(self):
        """Latest and applied version facts, without loading version text."""
        latest = PromptVersion.objects.filter(prompt=OuterRef("pk")).order_by("-number")
        applied = PromptVersion.objects.filter(
            prompt=OuterRef("pk"), status=PromptVersion.Status.APPLIED
        ).order_by("-number")
        return self.annotate(
            latest_version=Subquery(latest.values("number")[:1]),
            status=Subquery(latest.values("status")[:1]),
            applied_version=Subquery(applied.values("number")[:1]),
            applied_at=Subquery(applied.values("applied_at")[:1]),
            version_count=Count("versions"),
        )


class Prompt(models.Model):
    """Instructions attached to a brief. The permanent ref is `I-<pk>` ("instruction")."""

    REF_PREFIX = "I-"

    brief = models.ForeignKey(Brief, related_name="prompts", on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    target = models.CharField(max_length=200, blank=True)
    target_path = models.CharField(max_length=300, blank=True)
    source = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = PromptQuerySet.as_manager()

    class Meta:
        ordering = ["-updated_at", "-id"]

    def __str__(self):
        return self.title

    def clean(self):
        from changelog.services.secret_check import SecretDetected, ensure_clean

        try:
            ensure_clean(title=self.title, target=self.target, target_path=self.target_path)
        except SecretDetected as exc:
            raise ValidationError(str(exc)) from exc

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `I-1` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""


class PromptVersion(models.Model):
    """One immutable body of a prompt. Shown as `I-1 v3`. Status lives here, not on the prompt."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENT = "sent", "Sent to Cursor"
        APPLIED = "applied", "Applied"
        SUPERSEDED = "superseded", "Superseded"

    IMMUTABLE = ("prompt_id", "number", "text", "text_sha256", "author", "created_at", "change_summary")
    REF_PREFIX = "I-"

    prompt = models.ForeignKey(Prompt, related_name="versions", on_delete=models.CASCADE)
    number = models.PositiveIntegerField(blank=True)
    text = models.TextField()
    text_sha256 = models.CharField(max_length=64, blank=True)
    change_summary = models.CharField(max_length=500, blank=True)
    author = models.CharField(max_length=120, default="operator")
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    status_updated_at = models.DateTimeField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    applied_by = models.CharField(max_length=120, blank=True)
    result_summary = models.TextField(blank=True)

    class Meta:
        ordering = ["prompt_id", "number"]
        constraints = [
            models.UniqueConstraint(fields=["prompt", "number"], name="uniq_prompt_version_number"),
        ]

    def __str__(self):
        return self.ref or f"version {self.number or ''}"

    def clean(self):
        from changelog.services.secret_check import SecretDetected, ensure_clean

        try:
            ensure_clean(text=self.text, change_summary=self.change_summary, result_summary=self.result_summary)
        except SecretDetected as exc:
            raise ValidationError(str(exc)) from exc

    def save(self, *args, **kwargs):
        if self.pk:
            stored = PromptVersion.objects.get(pk=self.pk)
            changed = [field for field in self.IMMUTABLE if getattr(self, field) != getattr(stored, field)]
            if changed:
                raise ValidationError({field: "This field is fixed once the version is saved." for field in changed})
        else:
            if not self.number:
                with transaction.atomic():
                    Prompt.objects.select_for_update().get(pk=self.prompt_id)
                    current = PromptVersion.objects.filter(prompt_id=self.prompt_id).aggregate(Max("number"))["number__max"] or 0
                    self.number = current + 1
            if self.text and not self.text_sha256:
                self.text_sha256 = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
            if not self.status_updated_at:
                self.status_updated_at = timezone.now()
        super().save(*args, **kwargs)

    @property
    def ref(self):
        """`I-1 v3`: the prompt's permanent ref plus this version's number."""
        if not self.pk or not self.prompt_id or not self.number:
            return ""
        return f"{self.prompt.ref} v{self.number}"


class ChangeEntry(TaggedEntry):
    REF_PREFIX = "C-"

    project = models.ForeignKey(Project, related_name="changes", on_delete=models.PROTECT)
    category = models.ForeignKey(
        Category, related_name="changes", null=True, blank=True, on_delete=models.SET_NULL
    )
    brief = models.ForeignKey(Brief, related_name="changes", null=True, blank=True, on_delete=models.SET_NULL)
    prompt_version = models.ForeignKey(
        "PromptVersion", related_name="changes", null=True, blank=True, on_delete=models.SET_NULL
    )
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
        self._check_relations()

    def _check_relations(self):
        if self.category_id and self.project_id and self.category.project_id != self.project_id:
            raise ValidationError({"category": "That category belongs to a different project."})
        if not self.prompt_version_id:
            return
        version = self.prompt_version
        brief = version.prompt.brief
        if self.brief_id and self.brief_id != brief.pk:
            raise ValidationError({"prompt_version": "that prompt belongs to a different brief"})
        if self.project_id and brief.project_id != self.project_id:
            project_name = self.project.name if self.project_id else "this project"
            raise ValidationError({
                "prompt_version": (
                    f"Brief '{brief.ref}' belongs to {brief.project.name}, not {project_name}. "
                    "Clear the prompt version or link a prompt on a brief in the new project."
                ),
            })
        if not self.brief_id:
            self.brief = brief

    def save(self, *args, **kwargs):
        self._check_relations()
        self.normalize_names()
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("change_detail", args=[self.pk])

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `C-145` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""


class Milestone(models.Model):
    """A dated, newsworthy achievement on a project: deliberately just a headline with optional notes."""

    REF_PREFIX = "M-"

    project = models.ForeignKey(Project, related_name="milestones", on_delete=models.PROTECT)
    milestone_date = models.DateField(default=timezone.localdate, db_index=True)
    title = models.CharField(max_length=240)
    notes = models.TextField(blank=True)
    source = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-milestone_date", "-id"]

    def __str__(self):
        return f"{self.milestone_date} {self.title}"

    def get_absolute_url(self):
        return reverse("milestone_detail", args=[self.pk])

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `M-12` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""


def hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


LOG_STREAM_PREFIX = "lablog:logs:"
# Path segments under /logs/ that a log space slug would shadow.
RESERVED_LOG_SLUGS = {"setup", "new"}
LOG_SLUG_LENGTH = 6
LOG_SLUG_ALPHABET = string.ascii_lowercase + string.digits
log_slug_validator = RegexValidator(
    rf"^[a-z0-9]{{{LOG_SLUG_LENGTH}}}$", f"Use exactly {LOG_SLUG_LENGTH} lowercase letters or digits, e.g. k3x9qa."
)


def generate_log_slug():
    """A random, unused 6-character `[a-z0-9]` slug (about 2 billion possibilities)."""
    while True:
        slug = "".join(secrets.choice(LOG_SLUG_ALPHABET) for _ in range(LOG_SLUG_LENGTH))
        if slug not in RESERVED_LOG_SLUGS and not LogSpace.objects.filter(slug=slug).exists():
            return slug


DEFAULT_LOG_APPNAME = "test-app"


class LogSpaceQuerySet(models.QuerySet):
    def visible(self):
        """What Logger lists, the API and MCP show: everything except internal (hidden) spaces."""
        return self.filter(is_hidden=False)


class LogSpace(models.Model):
    """
    A named machine-log stream for a project. The entries live in the Redis Stream `lablog:logs:<slug>`
    (changelog.services.logs); this row holds the name and the slug. The slug is the only thing a script needs
    to post to the webhook, so anyone who knows it can write to the space.
    """

    REF_PREFIX = "L-"

    project = models.ForeignKey(Project, related_name="log_spaces", on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    slug = models.SlugField(
        max_length=LOG_SLUG_LENGTH,
        unique=True,
        validators=[log_slug_validator],
        help_text="6 lowercase letters or digits, used in the webhook URL and the Redis key; fixed once created.",
    )
    description = models.TextField(blank=True)
    default_appname = models.CharField(
        max_length=120, blank=True, help_text="Suggested appname for the example snippets."
    )
    is_active = models.BooleanField(default=True, help_text="Inactive spaces refuse new entries (HTTP 403).")
    is_hidden = models.BooleanField(
        default=False,
        help_text="Internal space (the System → Status perf-check target); left out of the Logger lists, API and MCP.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = LogSpaceQuerySet.as_manager()

    class Meta:
        ordering = ["project__sort_order", "project__name", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        if self.slug in RESERVED_LOG_SLUGS:
            raise ValidationError({"slug": f"'{self.slug}' is reserved; pick another slug."})

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = generate_log_slug()
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("log_view", args=[self.slug])

    @property
    def ref(self):
        """Short, permanent reference for chatting with bots, e.g. `L-3` (from the primary key)."""
        return f"{self.REF_PREFIX}{self.pk}" if self.pk else ""

    @property
    def stream_key(self):
        return f"{LOG_STREAM_PREFIX}{self.slug}"


def _months_before(moment, months):
    index = moment.year * 12 + moment.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))


class LogRetentionSetting(models.Model):
    """Singleton (pk=1): how long AppLogs entries are kept. Load it with `LogRetentionSetting.load()`."""

    class Unit(models.TextChoices):
        DAYS = "days", "Days"
        WEEKS = "weeks", "Weeks"
        MONTHS = "months", "Months"

    retention_value = models.PositiveIntegerField(default=30, validators=[MinValueValidator(1)])
    retention_unit = models.CharField(max_length=10, choices=Unit.choices, default=Unit.DAYS)
    auto_trim_enabled = models.BooleanField(
        default=True, help_text="Trim entries older than the retention period as new ones arrive."
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "log retention setting"

    def __str__(self):
        return f"Keep logs {self.retention_value} {self.get_retention_unit_display().lower()}"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]

    def cutoff(self, now=None):
        """The moment before which entries are expired."""
        now = now or timezone.now()
        value = max(1, self.retention_value or 1)
        if self.retention_unit == self.Unit.MONTHS:
            return _months_before(now, value)
        days = value * 7 if self.retention_unit == self.Unit.WEEKS else value
        return now - timedelta(days=days)

    def cutoff_ms(self, now=None):
        """`cutoff()` in epoch milliseconds, for `XTRIM <key> MINID ~ <ms>-0`."""
        return int(self.cutoff(now).timestamp() * 1000)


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


class LogStreamSnapshot(models.Model):
    """One log space's Redis Stream size at a moment, for the System → Redis growth chart (one set per hour)."""

    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    log_space = models.ForeignKey(LogSpace, related_name="stream_snapshots", on_delete=models.CASCADE)
    entries = models.BigIntegerField(default=0)
    memory_bytes = models.BigIntegerField(default=0)

    class Meta:
        ordering = ["recorded_at"]

    def __str__(self):
        return f"{self.log_space} stream snapshot {self.recorded_at:%Y-%m-%d %H:%M}"
