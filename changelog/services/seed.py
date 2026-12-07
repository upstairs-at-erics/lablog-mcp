"""Starter projects and Homelab categories. Used by the seed data migration and `manage.py seed_lablog`."""

STARTER_PROJECTS = [
    ("Homelab", "homelab", "#3b82f6"),
]

HOMELAB_CATEGORIES = [
    ("Infrastructure", "infrastructure", "#3b82f6"),
    ("Networking", "networking", "#0ea5e9"),
    ("Storage", "storage", "#a855f7"),
    ("Backups", "backups", "#22c55e"),
    ("Monitoring", "monitoring", "#eab308"),
    ("Security", "security", "#ef4444"),
    ("Apps & Docker", "apps-docker", "#06b6d4"),
]

STARTER_HOSTS = [
    ("node-1", "node-1", "Example hypervisor. Replace it with your own hosts."),
]


def seed_hosts(host_model):
    """Create any missing starter hosts. Returns the number created."""
    made = 0
    for order, (name, slug, description) in enumerate(STARTER_HOSTS, start=1):
        _, created = host_model.objects.get_or_create(
            slug=slug, defaults={"name": name, "description": description, "sort_order": order * 10}
        )
        made += created
    return made


STARTER_SERVICES = [
    ("lablog-app", "lablog-app", "This changelog app.", "node-1"),
]


def seed_services(service_model, host_model):
    """Create any missing starter services, linking each to its default host if that host exists."""
    made = 0
    for order, (name, slug, description, host_slug) in enumerate(STARTER_SERVICES, start=1):
        _, created = service_model.objects.get_or_create(
            slug=slug,
            defaults={
                "name": name,
                "description": description,
                "sort_order": order * 10,
                "default_host": host_model.objects.filter(slug=host_slug).first(),
            },
        )
        made += created
    return made


def seed_guests_from_entries(guest_model, host_model, *entry_models):
    """
    A Guest row for every distinct name in the entries' `guest` lists (first spelling wins), with a default
    host when every entry naming that guest has the same single, known host. Returns the number created.
    """
    from changelog.models import unique_slug
    from changelog.namelists import split_names

    hosts_by_guest = {}
    spelling = {}
    for model in entry_models:
        for guest_value, host_value in model.objects.exclude(guest="").order_by("pk").values_list("guest", "host"):
            entry_hosts = {name.lower() for name in split_names(host_value)}
            for name in split_names(guest_value):
                spelling.setdefault(name.lower(), name)
                hosts_by_guest.setdefault(name.lower(), set()).update(entry_hosts or {""})
    made = 0
    for key, name in spelling.items():
        if guest_model.objects.filter(name__iexact=name).exists():
            continue
        hosts = hosts_by_guest[key]
        default_host = host_model.objects.filter(name__iexact=next(iter(hosts))).first() if len(hosts) == 1 else None
        guest_model.objects.create(
            name=name, slug=unique_slug(guest_model, name, max_length=120), default_host=default_host
        )
        made += 1
    return made


def seed(project_model, category_model):
    """Create any missing starter rows; existing rows are left alone. Returns (projects, categories) created."""
    made_projects = made_categories = 0
    for order, (name, slug, color) in enumerate(STARTER_PROJECTS, start=1):
        _, created = project_model.objects.get_or_create(
            slug=slug, defaults={"name": name, "color": color, "sort_order": order * 10}
        )
        made_projects += created
    homelab = project_model.objects.get(slug="homelab")
    for order, (name, slug, color) in enumerate(HOMELAB_CATEGORIES, start=1):
        _, created = category_model.objects.get_or_create(
            project=homelab, slug=slug, defaults={"name": name, "color": color, "sort_order": order * 10}
        )
        made_categories += created
    return made_projects, made_categories
