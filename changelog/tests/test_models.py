import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction

from changelog.models import Brief, BriefNote, Category, ChangeEntry, Project
from changelog.services.seed import HOMELAB_CATEGORIES, STARTER_PROJECTS


def test_seed_creates_starter_projects_in_order(db):
    Project.objects.exclude(slug="homelab").delete()
    assert list(Project.objects.values_list("name", "slug", "color")) == STARTER_PROJECTS


def test_seed_creates_homelab_categories(homelab):
    assert [c.name for c in homelab.categories.all()] == [name for name, _slug, _color in HOMELAB_CATEGORIES]


def test_seed_command_is_idempotent(db):
    from django.core.management import call_command

    Project.objects.exclude(slug="homelab").delete()
    call_command("seed_lablog")
    call_command("seed_lablog")
    assert list(Project.objects.values_list("slug")) == [("homelab",)]
    assert Category.objects.count() == len(HOMELAB_CATEGORIES)


def test_sqlite_runs_in_wal_with_foreign_keys(db):
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA foreign_keys")
        assert cursor.fetchone()[0] == 1
        cursor.execute("PRAGMA journal_mode")
        # The in-memory test database cannot use WAL; a file database reports "wal".
        assert cursor.fetchone()[0] in {"wal", "memory"}


def test_project_slug_generated(db):
    project = Project.objects.create(name="New Thing")
    assert project.slug == "new-thing"


def test_category_name_unique_per_project_not_globally(homelab, shakedown):
    Category.objects.create(project=shakedown, name="Networking")
    with pytest.raises(IntegrityError), transaction.atomic():
        Category.objects.create(project=homelab, name="Networking", slug="networking-x")


def test_category_slug_unique_per_project(homelab):
    with pytest.raises(IntegrityError), transaction.atomic():
        Category.objects.create(project=homelab, name="Other", slug="networking")


def test_change_category_must_belong_to_project(shakedown, networking):
    entry = ChangeEntry(project=shakedown, category=networking, title="Wrong")
    with pytest.raises(ValidationError):
        entry.full_clean()
    with pytest.raises(ValidationError):
        entry.save()


def test_change_category_same_project_ok(homelab, networking):
    entry = ChangeEntry(project=homelab, category=networking, title="Right")
    entry.full_clean()
    entry.save()
    assert entry.pk


def test_deleting_category_uncategorises_changes(change, networking):
    networking.delete()
    change.refresh_from_db()
    assert change.category is None


def test_project_with_changes_is_protected(change, homelab):
    from django.db.models import ProtectedError

    with pytest.raises(ProtectedError):
        homelab.delete()


def test_brief_slug_unique_and_suffixed(homelab):
    a = Brief.objects.create(project=homelab, title="Same title")
    b = Brief.objects.create(project=homelab, title="Same title")
    assert a.slug == "same-title"
    assert b.slug == "same-title-2"


def test_brief_completed_at_follows_status(brief):
    brief.status = Brief.Status.DONE
    brief.save()
    assert brief.completed_at is not None
    brief.status = Brief.Status.IN_PROGRESS
    brief.save()
    assert brief.completed_at is None


def test_brief_rationale_defaults_blank(brief):
    assert brief.rationale == ""
    brief.rationale = "Keeps DNS up when pve1 reboots"
    brief.full_clean()
    brief.save()
    brief.refresh_from_db()
    assert brief.rationale == "Keeps DNS up when pve1 reboots"


def test_rejected_brief_needs_reason(brief):
    brief.status = Brief.Status.REJECTED
    with pytest.raises(ValidationError):
        brief.full_clean()
    brief.rejection_reason = "Not worth it"
    brief.full_clean()


def test_notes_ordered_chronologically(brief):
    first = BriefNote.objects.create(brief=brief, body="one")
    second = BriefNote.objects.create(brief=brief, body="two")
    assert list(brief.notes.all()) == [first, second]
    assert first.author == "operator"


def test_brief_delete_keeps_changes(brief, homelab):
    entry = ChangeEntry.objects.create(project=homelab, brief=brief, title="Did it")
    brief.delete()
    entry.refresh_from_db()
    assert entry.brief is None


def test_hex_colour_validated(db):
    project = Project(name="Bad", slug="bad", color="red; background:url(x)")
    with pytest.raises(ValidationError):
        project.full_clean()
