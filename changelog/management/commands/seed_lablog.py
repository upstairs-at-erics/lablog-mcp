from django.core.management.base import BaseCommand

from changelog.models import Category, Host, Project, Service
from changelog.services.seed import seed, seed_hosts, seed_services


class Command(BaseCommand):
    help = "Create the starter projects, Homelab categories, hosts and services (existing rows are left alone)."

    def handle(self, *args, **options):
        projects, categories = seed(Project, Category)
        hosts = seed_hosts(Host)
        services = seed_services(Service, Host)
        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {projects} project(s), {categories} categor(ies), {hosts} host(s) and {services} service(s)."
            )
        )
