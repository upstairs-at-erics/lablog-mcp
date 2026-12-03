from datetime import date, timedelta

from django.core.management.base import BaseCommand

from changelog.models import Brief, BriefNote, Category, ChangeEntry, Guest, Host, Project, Service
from changelog.services.seed import seed, seed_hosts, seed_services


DEMO_HOSTS = [
    ("node-1", "node-1", "Primary hypervisor.", 10),
    ("node-2", "node-2", "Secondary hypervisor.", 20),
    ("nas-1", "nas-1", "Network storage.", 30),
]

DEMO_GUESTS = [
    ("docker-1", "docker-1", "CT 101", "node-1", "Docker app host.", 10),
    ("db-1", "db-1", "VM 102", "node-1", "Database guest.", 20),
]

DEMO_SERVICES = [
    ("traefik", "traefik", "Reverse proxy.", "node-1", 10),
    ("postgres", "postgres", "Primary database.", "node-1", 20),
    ("lablog", "lablog", "This changelog and briefs app.", "node-1", 30),
]


class Command(BaseCommand):
    help = (
        "Populate fictional sample hosts, guests, services, briefs and changes so a fresh install "
        "is easier to explore. Existing rows are left alone; safe to re-run."
    )

    def handle(self, *args, **options):
        seed(Project, Category)
        seed_hosts(Host)
        seed_services(Service, Host)
        counts = self._seed_lookups()
        briefs, changes, notes = self._seed_entries()
        self.stdout.write(
            self.style.SUCCESS(
                "Demo data: "
                f"{counts['hosts']} host(s), {counts['guests']} guest(s), {counts['services']} service(s), "
                f"{briefs} brief(s), {notes} note(s), {changes} change(s)."
            )
        )

    def _seed_lookups(self):
        made = {"hosts": 0, "guests": 0, "services": 0}
        hosts = {}
        for name, slug, description, order in DEMO_HOSTS:
            host, created = Host.objects.get_or_create(
                slug=slug, defaults={"name": name, "description": description, "sort_order": order}
            )
            hosts[slug] = host
            made["hosts"] += created
        for name, slug, vmid, host_slug, description, order in DEMO_GUESTS:
            _, created = Guest.objects.get_or_create(
                slug=slug,
                defaults={
                    "name": name,
                    "vmid": vmid,
                    "default_host": hosts.get(host_slug),
                    "description": description,
                    "sort_order": order,
                },
            )
            made["guests"] += created
        for name, slug, description, host_slug, order in DEMO_SERVICES:
            _, created = Service.objects.get_or_create(
                slug=slug,
                defaults={
                    "name": name,
                    "description": description,
                    "default_host": hosts.get(host_slug),
                    "sort_order": order,
                },
            )
            made["services"] += created
        return made

    def _seed_entries(self):
        homelab = Project.objects.get(slug="homelab")
        categories = {c.slug: c for c in homelab.categories.all()}
        today = date.today()
        briefs_made = notes_made = changes_made = 0

        proxy_brief, created = Brief.objects.get_or_create(
            external_ref="demo:brief-reverse-proxy",
            defaults={
                "project": homelab,
                "title": "Put the lab behind a reverse proxy",
                "status": Brief.Status.DONE,
                "priority": Brief.Priority.HIGH,
                "description": "Terminate TLS in one place and route apps by hostname.",
                "rationale": "Makes certificates and access logs much easier to manage.",
                "host": "node-1",
                "guest": "docker-1",
                "service": "traefik",
                "source": "ops-bot",
            },
        )
        briefs_made += created
        if created:
            BriefNote.objects.create(
                brief=proxy_brief,
                body="Rolled out Traefik on docker-1 and migrated the first three apps.",
                author="operator",
                status_change="in_progress → done",
            )
            notes_made += 1

        backup_brief, created = Brief.objects.get_or_create(
            external_ref="demo:brief-offsite-backups",
            defaults={
                "project": homelab,
                "title": "Add an off-site backup copy",
                "status": Brief.Status.IN_PROGRESS,
                "priority": Brief.Priority.MEDIUM,
                "description": "Replicate nightly snapshots from nas-1 to a second location.",
                "rationale": "A second copy is the difference between a bad afternoon and data loss.",
                "host": "nas-1",
                "service": "postgres",
                "source": "operator",
            },
        )
        briefs_made += created
        if created:
            BriefNote.objects.create(
                brief=backup_brief,
                body="Local snapshots are in place. Next step is the off-site sync job.",
                author="operator",
                status_change="idea → in_progress",
            )
            notes_made += 1

        monitor_brief, created = Brief.objects.get_or_create(
            external_ref="demo:brief-uptime-monitors",
            defaults={
                "project": homelab,
                "title": "Monitor the public endpoints",
                "status": Brief.Status.QUEUED,
                "priority": Brief.Priority.LOW,
                "description": "Alert if the reverse proxy or LabLog itself stops answering.",
                "rationale": "Better to hear about downtime from a monitor than from a person.",
                "host": "node-1, node-2",
                "service": "traefik",
                "source": "operator",
            },
        )
        briefs_made += created

        samples = [
            {
                "external_ref": "demo:change-traefik",
                "title": "Deployed Traefik on docker-1",
                "description": "New compose stack, first TLS certificate, and a catch-all dashboard route.",
                "category": categories.get("apps-docker"),
                "entry_date": today - timedelta(days=12),
                "host": "node-1",
                "guest": "docker-1",
                "service": "traefik",
                "source": "ops-bot",
                "rollback_path": "docker compose -f /opt/traefik/compose.yml down",
                "brief": proxy_brief,
            },
            {
                "external_ref": "demo:change-postgres",
                "title": "Moved Postgres onto db-1",
                "description": "Restored the dump onto a dedicated guest and pointed apps at the new host.",
                "category": categories.get("apps-docker"),
                "entry_date": today - timedelta(days=7),
                "host": "node-1",
                "guest": "db-1",
                "service": "postgres",
                "source": "operator",
                "rollback_path": "Point apps back at the previous DSN and start the old container.",
            },
            {
                "external_ref": "demo:change-vlan",
                "title": "Split lab traffic onto its own VLAN",
                "description": "Tagged a new VLAN on both hypervisors and moved the Docker bridge onto it.",
                "category": categories.get("networking"),
                "entry_date": today - timedelta(days=3),
                "host": "node-1, node-2",
                "guest": "",
                "service": "",
                "source": "operator",
                "rollback_path": "Restore the previous switch config and untag the Docker bridge.",
            },
            {
                "external_ref": "demo:change-snapshot",
                "title": "Enabled nightly snapshots on nas-1",
                "description": "Daily snapshots retained for 14 days. Off-site copy still outstanding (see brief).",
                "category": categories.get("backups"),
                "entry_date": today - timedelta(days=1),
                "host": "nas-1",
                "guest": "",
                "service": "postgres",
                "source": "ops-bot",
                "rollback_path": "Disable the snapshot cron and keep the last known-good copy.",
                "brief": backup_brief,
            },
        ]
        for row in samples:
            _, created = ChangeEntry.objects.get_or_create(
                external_ref=row["external_ref"],
                defaults={
                    "project": homelab,
                    "category": row["category"],
                    "brief": row.get("brief"),
                    "entry_date": row["entry_date"],
                    "title": row["title"],
                    "description": row["description"],
                    "host": row["host"],
                    "guest": row["guest"],
                    "service": row["service"],
                    "source": row["source"],
                    "rollback_path": row["rollback_path"],
                },
            )
            changes_made += created
        return briefs_made, changes_made, notes_made
