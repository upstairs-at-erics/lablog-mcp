from django.apps import AppConfig
from django.db.backends.signals import connection_created
from django.db.models.signals import post_delete, post_save


def _invalidate_space_cache(sender, **kwargs):
    from changelog.services.ingest_cache import invalidate_spaces

    invalidate_spaces()


def _invalidate_retention_cache(sender, **kwargs):
    from changelog.services.ingest_cache import invalidate_retention

    invalidate_retention()


def _sqlite_pragmas(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA synchronous=NORMAL;")


class ChangelogConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "changelog"
    verbose_name = "LabLog"

    def ready(self):
        connection_created.connect(_sqlite_pragmas, dispatch_uid="lablog_sqlite_pragmas")
        from changelog.models import LogRetentionSetting, LogSpace

        post_save.connect(_invalidate_space_cache, sender=LogSpace, dispatch_uid="lablog_space_cache_save")
        post_delete.connect(_invalidate_space_cache, sender=LogSpace, dispatch_uid="lablog_space_cache_delete")
        post_save.connect(
            _invalidate_retention_cache, sender=LogRetentionSetting, dispatch_uid="lablog_retention_cache_save"
        )
        post_delete.connect(
            _invalidate_retention_cache, sender=LogRetentionSetting, dispatch_uid="lablog_retention_cache_delete"
        )
