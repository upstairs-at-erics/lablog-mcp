from django.core.management.base import BaseCommand

from changelog.services.system import record_snapshot


class Command(BaseCommand):
    help = "Take this hour's SystemSnapshot (DB size and row counts) if there isn't one yet. Run hourly from cron."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Take a snapshot even if one exists for this hour.")

    def handle(self, *args, force, **options):
        snapshot = record_snapshot(force=force)
        if snapshot:
            self.stdout.write(self.style.SUCCESS(f"Recorded {snapshot}."))
        else:
            self.stdout.write("This hour's snapshot already exists.")
