from django.contrib import admin

from changelog.models import (
    ApiToken,
    Brief,
    BriefNote,
    Category,
    ChangeEntry,
    Guest,
    Host,
    LogRetentionSetting,
    LogSpace,
    LogStreamSnapshot,
    Milestone,
    Project,
    Prompt,
    PromptVersion,
    Service,
    SystemSnapshot,
)


class CategoryInline(admin.TabularInline):
    model = Category
    extra = 0
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "color", "sort_order", "is_archived"]
    list_editable = ["sort_order", "is_archived"]
    prepopulated_fields = {"slug": ("name",)}
    inlines = [CategoryInline]


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ["name", "project", "slug", "sort_order"]
    list_filter = ["project"]
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Host)
class HostAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "address", "is_active", "sort_order"]
    list_editable = ["is_active", "sort_order"]
    search_fields = ["name", "address", "description"]
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Guest)
class GuestAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "vmid", "default_host", "is_active", "sort_order"]
    list_editable = ["is_active", "sort_order"]
    list_filter = ["default_host", "is_active"]
    search_fields = ["name", "vmid", "description"]
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "default_host", "is_active", "sort_order"]
    list_editable = ["is_active", "sort_order"]
    list_filter = ["default_host", "is_active"]
    search_fields = ["name", "description"]
    prepopulated_fields = {"slug": ("name",)}


class BriefNoteInline(admin.StackedInline):
    model = BriefNote
    extra = 0
    readonly_fields = ["created_at"]


@admin.register(Brief)
class BriefAdmin(admin.ModelAdmin):
    list_display = ["title", "project", "status", "priority", "updated_at"]
    list_filter = ["project", "status", "priority"]
    search_fields = ["title", "description"]
    prepopulated_fields = {"slug": ("title",)}
    inlines = [BriefNoteInline]


class PromptVersionInline(admin.StackedInline):
    model = PromptVersion
    extra = 0
    fields = [
        "number", "status", "text", "text_sha256", "change_summary", "author", "created_at",
        "status_updated_at", "sent_at", "applied_at", "applied_by", "result_summary",
    ]
    readonly_fields = ["number", "text", "text_sha256", "author", "created_at", "change_summary"]

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Prompt)
class PromptAdmin(admin.ModelAdmin):
    list_display = ["ref_label", "title", "brief", "target", "updated_at"]
    search_fields = ["title", "target", "target_path"]
    raw_id_fields = ["brief"]
    inlines = [PromptVersionInline]

    @admin.display(description="Ref", ordering="id")
    def ref_label(self, obj):
        return obj.ref

    def has_add_permission(self, request):
        return False


@admin.register(PromptVersion)
class PromptVersionAdmin(admin.ModelAdmin):
    list_display = ["prompt", "number", "status", "author", "created_at"]
    list_filter = ["status"]
    fields = [
        "prompt", "number", "status", "text", "text_sha256", "change_summary", "author", "created_at",
        "status_updated_at", "sent_at", "applied_at", "applied_by", "result_summary",
    ]
    readonly_fields = ["prompt", "number", "text", "text_sha256", "author", "created_at", "change_summary"]
    search_fields = ["prompt__title"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ChangeEntry)
class ChangeEntryAdmin(admin.ModelAdmin):
    list_display = ["entry_date", "title", "project", "category", "host", "guest", "service", "source"]
    list_filter = ["project", "category", "source"]
    search_fields = ["title", "description", "host", "guest", "service", "external_ref"]
    date_hierarchy = "entry_date"
    raw_id_fields = ["brief"]


@admin.register(Milestone)
class MilestoneAdmin(admin.ModelAdmin):
    list_display = ["milestone_date", "title", "project", "source"]
    list_filter = ["project", "source"]
    search_fields = ["title", "notes", "source"]
    date_hierarchy = "milestone_date"


@admin.register(LogSpace)
class LogSpaceAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "project", "is_active", "is_hidden", "updated_at"]
    list_filter = ["project", "is_active", "is_hidden"]
    search_fields = ["name", "slug", "description", "default_appname"]
    readonly_fields = ["created_at", "updated_at"]


@admin.register(LogRetentionSetting)
class LogRetentionSettingAdmin(admin.ModelAdmin):
    list_display = ["__str__", "auto_trim_enabled", "updated_at"]

    def has_add_permission(self, request):
        return not LogRetentionSetting.objects.exists()


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ["name", "prefix", "can_read", "can_write", "allow_mcp", "is_active", "last_used_at", "last_used_ip"]
    readonly_fields = ["prefix", "token_hash", "last_used_at", "last_used_ip", "created_at"]

    def has_add_permission(self, request):
        return False


@admin.register(LogStreamSnapshot)
class LogStreamSnapshotAdmin(admin.ModelAdmin):
    list_display = ["recorded_at", "log_space", "entries", "memory_bytes"]
    list_filter = ["log_space"]
    list_select_related = ["log_space"]
    date_hierarchy = "recorded_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SystemSnapshot)
class SystemSnapshotAdmin(admin.ModelAdmin):
    list_display = ["recorded_at", "db_size_bytes", "change_count", "brief_count", "note_count"]
