from django.core.management.base import BaseCommand, CommandError

from changelog.models import LogRetentionSetting
from changelog.services.logs import LogError, trim_all_log_spaces


class Command(BaseCommand):
    help = "Remove AppLogs entries older than the retention period (System → Log Rotation) from every log space."

    def handle(self, *args, **options):
        try:
            removed = trim_all_log_spaces()
        except LogError as exc:
            raise CommandError(str(exc)) from exc
        for slug, count in removed.items():
            self.stdout.write(f"{slug}: removed {count}")
        total = sum(removed.values())
        self.stdout.write(self.style.SUCCESS(
            f"Trimmed {len(removed)} log space(s), removed {total} entr{'y' if total == 1 else 'ies'} "
            f"({LogRetentionSetting.load()})."
        ))
