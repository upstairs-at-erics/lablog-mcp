from django.contrib import admin

from changelog.models import (
    ApiToken,
    Brief,
    BriefNote,
    Category,
    ChangeEntry,
    Guest,
    Host,
    Project,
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


@admin.register(ChangeEntry)
class ChangeEntryAdmin(admin.ModelAdmin):
    list_display = ["entry_date", "title", "project", "category", "host", "guest", "service", "source"]
    list_filter = ["project", "category", "source"]
    search_fields = ["title", "description", "host", "guest", "service", "external_ref"]
    date_hierarchy = "entry_date"
    raw_id_fields = ["brief"]


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ["name", "prefix", "can_read", "can_write", "allow_mcp", "is_active", "last_used_at", "last_used_ip"]
    readonly_fields = ["prefix", "token_hash", "last_used_at", "last_used_ip", "created_at"]

    def has_add_permission(self, request):
        return False


@admin.register(SystemSnapshot)
class SystemSnapshotAdmin(admin.ModelAdmin):
    list_display = ["recorded_at", "db_size_bytes", "change_count", "brief_count", "note_count"]
