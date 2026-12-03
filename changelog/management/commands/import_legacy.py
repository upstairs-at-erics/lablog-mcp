from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from changelog.services.legacy_import import LegacyImporter


class Command(BaseCommand):
    help = (
        "Import legacy Shipnote posts and Lab change/brief CSVs. Idempotent (deduplicated by external_ref); "
        "--dry-run reports what would happen and rolls everything back."
    )

    def add_arguments(self, parser):
        parser.add_argument("--shipnote-db", help="Path to a Shipnote SQLite database (projects, categories, posts).")
        parser.add_argument("--changes-csv", help="Path to the Lab Master Change Sheet CSV.")
        parser.add_argument("--briefs-csv", help="Path to a Lab Briefs / Selfhost App Briefs CSV.")
        parser.add_argument("--default-project", default="homelab", help="Project slug or name for rows without one (default: homelab).")
        parser.add_argument("--dry-run", action="store_true", help="Show the counts without saving anything.")

    def handle(self, *args, **options):
        sources = [options["shipnote_db"], options["changes_csv"], options["briefs_csv"]]
        if not any(sources):
            raise CommandError("Give at least one of --shipnote-db, --changes-csv or --briefs-csv.")

        importer = LegacyImporter(default_project=options["default_project"])
        try:
            with transaction.atomic():
                if options["shipnote_db"]:
                    importer.import_shipnote(options["shipnote_db"])
                if options["changes_csv"]:
                    importer.import_changes_csv(options["changes_csv"])
                if options["briefs_csv"]:
                    importer.import_briefs_csv(options["briefs_csv"])
                if options["dry_run"]:
                    transaction.set_rollback(True)
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        self._summary(importer.stats, options["dry_run"])

    def _summary(self, stats, dry_run):
        heading = "DRY RUN — nothing was saved" if dry_run else "Import complete"
        self.stdout.write(self.style.MIGRATE_HEADING(heading))
        rows = stats.summary_rows()
        if not rows:
            self.stdout.write("  Nothing to import.")
        else:
            self.stdout.write(f"  {'':<20}{'created':>9}{'updated':>9}{'skipped':>9}")
            for kind, created, updated, skipped in rows:
                self.stdout.write(f"  {kind:<20}{created:>9}{updated:>9}{skipped:>9}")
        for warning in stats.warnings[:50]:
            self.stdout.write(self.style.WARNING(f"  ! {warning}"))
        if len(stats.warnings) > 50:
            self.stdout.write(self.style.WARNING(f"  … and {len(stats.warnings) - 50} more warnings"))
