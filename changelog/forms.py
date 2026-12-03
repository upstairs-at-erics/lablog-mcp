from django import forms
from django.conf import settings

from changelog.models import Brief, Category, ChangeEntry, Guest, Host, Project, Service
from changelog.namelists import join_names, split_names


class BootstrapMixin:
    """Gives every widget the Bootstrap 5 class it needs."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                css = "form-check-input"
            elif isinstance(widget, forms.Select):
                css = "form-select"
            elif isinstance(widget, forms.TextInput) and widget.input_type == "color":
                css = "form-control form-control-color"
            else:
                css = "form-control"
            widget.attrs["class"] = f"{widget.attrs.get('class', '')} {css}".strip()


class CategorySelect(forms.Select):
    """Options carry data-project so the form can show only the chosen project's categories."""

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, "instance", None)
        if instance is not None:
            option["attrs"]["data-project"] = str(instance.project_id)
        return option


class CategoryChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.name


def lookup_names(model, *keep):
    """Active names from a lookup table, plus any `keep` values (legacy free text) not already listed."""
    names = list(model.objects.filter(is_active=True).values_list("name", flat=True))
    for value in keep:
        value = (value or "").strip()
        if value and value.lower() not in {name.lower() for name in names}:
            names.append(value)
    return names


class PillCheckboxes(forms.CheckboxSelectMultiple):
    """Multi-select as toggleable pills (Bootstrap `btn-check`), no JavaScript."""

    template_name = "changelog/widgets/pill_checkboxes.html"
    input_type = "pills"


class LookupChoiceMixin:
    """
    Turns free-text `host` / `guest` into pill multi-selects and `service` into a dropdown of the active
    lookup rows, keeping any legacy value on the entry selectable. Hosts and guests save as name lists.
    """

    LOOKUPS = (
        ("host", Host, True, "System → Hosts"),
        ("guest", Guest, True, "System → Guests"),
        ("service", Service, False, "System → Services"),
    )

    def _setup_lookup_choices(self):
        for field_name, model, multi, where in self.LOOKUPS:
            label = self.fields[field_name].label
            current = getattr(self.instance, field_name, "")
            help_text = f"Manage the list under {where}."
            if multi:
                selected = split_names(self.initial.get(field_name) or current)
                self.initial[field_name] = selected
                names = lookup_names(model, *selected, *split_names(current))
                self.fields[field_name] = forms.MultipleChoiceField(
                    choices=[(name, name) for name in names], required=False, label=f"{label}s",
                    widget=PillCheckboxes, help_text=help_text,
                )
                continue
            names = lookup_names(model, self.initial.get(field_name), current)
            self.fields[field_name] = forms.ChoiceField(
                choices=[("", "—")] + [(name, name) for name in names],
                required=False,
                label=label,
                widget=forms.Select(attrs={"class": "form-select"}),
                help_text=help_text,
            )

    def clean_host(self):
        return join_names(self.cleaned_data.get("host"))

    def clean_guest(self):
        return join_names(self.cleaned_data.get("guest"))


class ChangeEntryForm(LookupChoiceMixin, BootstrapMixin, forms.ModelForm):
    category = CategoryChoiceField(
        queryset=Category.objects.select_related("project"), required=False, widget=CategorySelect
    )

    class Meta:
        model = ChangeEntry
        fields = [
            "project", "category", "entry_date", "title", "description",
            "host", "guest", "service", "source", "rollback_path", "brief",
        ]
        widgets = {
            "entry_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "description": forms.Textarea(attrs={"rows": 10, "placeholder": "Markdown supported"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["project"].queryset = Project.objects.filter(is_archived=False) | Project.objects.filter(
            pk=getattr(self.instance, "project_id", None)
        )
        self.fields["brief"].queryset = Brief.objects.select_related("project").order_by("-updated_at")
        self.fields["brief"].label_from_instance = lambda brief: f"{brief.ref} · {brief.title}"
        self.fields["brief"].required = False
        self._setup_lookup_choices()

    def clean(self):
        cleaned = super().clean()
        project, category = cleaned.get("project"), cleaned.get("category")
        if project and category and category.project_id != project.pk:
            self.add_error("category", f"'{category.name}' belongs to {category.project.name}, not {project.name}.")
        return cleaned


class BriefForm(LookupChoiceMixin, BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Brief
        fields = [
            "project", "title", "status", "priority", "description", "rationale", "rejection_reason",
            "host", "guest", "service", "source",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 10, "placeholder": "Markdown: the idea and its context"}),
            "rationale": forms.Textarea(attrs={"rows": 3, "placeholder": "Why this brief matters"}),
            "rejection_reason": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["project"].queryset = Project.objects.filter(is_archived=False) | Project.objects.filter(
            pk=getattr(self.instance, "project_id", None)
        )
        self._setup_lookup_choices()


class NoteForm(BootstrapMixin, forms.Form):
    body = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Progress note (Markdown)…"})
    )
    author = forms.CharField(max_length=120)
    status = forms.ChoiceField(
        required=False, choices=[("", "— keep status —")] + list(Brief.Status.choices)
    )
    rejection_reason = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 2, "placeholder": "Required when rejecting"})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["author"].initial = settings.DEFAULT_AUTHOR


class CompleteForm(BootstrapMixin, forms.Form):
    note = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3, "placeholder": "What was done (Markdown)…"})
    )
    log_change = forms.BooleanField(required=False, initial=True, label="Also log a change entry")
    title = forms.CharField(required=False, max_length=200)
    category = CategoryChoiceField(queryset=Category.objects.none(), required=False)
    entry_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    rollback_path = forms.CharField(required=False, max_length=500)
    author = forms.CharField(max_length=120)

    def __init__(self, *args, brief=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["author"].initial = settings.DEFAULT_AUTHOR
        if brief is not None:
            self.fields["category"].queryset = brief.project.categories.all()
            self.fields["title"].initial = brief.title


class ProjectForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Project
        fields = ["name", "slug", "description", "color", "sort_order", "is_archived"]
        widgets = {
            "color": forms.TextInput(attrs={"type": "color"}),
            "description": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False
        self.fields["slug"].help_text = "Leave blank to generate from the name."


class CategoryForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "slug", "color", "sort_order"]
        widgets = {"color": forms.TextInput(attrs={"type": "color"})}

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project or getattr(self.instance, "project", None)
        self.fields["slug"].required = False

    def clean(self):
        cleaned = super().clean()
        others = Category.objects.filter(project=self.project)
        if self.instance.pk:
            others = others.exclude(pk=self.instance.pk)
        if cleaned.get("name") and others.filter(name=cleaned["name"]).exists():
            self.add_error("name", f"{self.project.name} already has a category with that name.")
        if cleaned.get("slug") and others.filter(slug=cleaned["slug"]).exists():
            self.add_error("slug", f"{self.project.name} already has a category with that slug.")
        return cleaned

    def save(self, commit=True):
        self.instance.project = self.project
        return super().save(commit)


class HostForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Host
        fields = ["name", "slug", "address", "description", "sort_order", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. node-1"}),
            "description": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False
        self.fields["slug"].help_text = "Leave blank to generate from the name."


class ServiceForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Service
        fields = ["name", "slug", "default_host", "description", "sort_order", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. traefik"}),
            "description": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False
        self.fields["slug"].help_text = "Leave blank to generate from the name."
        current = getattr(self.instance, "default_host_id", None)
        self.fields["default_host"].queryset = Host.objects.filter(is_active=True) | Host.objects.filter(pk=current)
        self.fields["default_host"].empty_label = "—"


class GuestForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Guest
        fields = ["name", "slug", "vmid", "default_host", "description", "sort_order", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. docker-1"}),
            "vmid": forms.TextInput(attrs={"placeholder": "e.g. VM 108 or CT 800"}),
            "description": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False
        self.fields["slug"].help_text = "Leave blank to generate from the name."
        current = getattr(self.instance, "default_host_id", None)
        self.fields["default_host"].queryset = Host.objects.filter(is_active=True) | Host.objects.filter(pk=current)
        self.fields["default_host"].empty_label = "—"


class TokenForm(BootstrapMixin, forms.Form):
    name = forms.CharField(max_length=120, widget=forms.TextInput(attrs={"placeholder": "e.g. ops-bot, Cursor"}))
    can_read = forms.BooleanField(required=False, initial=True, label="Read")
    can_write = forms.BooleanField(required=False, initial=True, label="Write")
    allow_mcp = forms.BooleanField(required=False, initial=True, label="MCP")
