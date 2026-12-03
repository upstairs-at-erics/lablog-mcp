import pytest
from django.urls import reverse

from changelog.models import ApiToken, Brief, BriefNote, Category, ChangeEntry, Project

OPEN_PAGES = [
    ("changelog", {}),
    ("brief_list", {}),
    ("system_status", {}),
    ("login", {}),
]


@pytest.mark.parametrize("name,kwargs", OPEN_PAGES)
def test_read_pages_are_open(client, db, name, kwargs):
    assert client.get(reverse(name, kwargs=kwargs)).status_code == 200


def test_detail_pages_are_open(client, change, brief):
    assert client.get(reverse("change_detail", args=[change.pk])).status_code == 200
    assert client.get(reverse("brief_detail", args=[brief.slug])).status_code == 200


LOGIN_REQUIRED_GET = [
    ("change_create", {}),
    ("brief_create", {}),
    ("manage_projects", {}),
    ("project_create", {}),
    ("project_edit", {"slug": "homelab"}),
    ("category_create", {"slug": "homelab"}),
    ("token_list", {}),
]


@pytest.mark.parametrize("name,kwargs", LOGIN_REQUIRED_GET)
def test_mutation_pages_need_login(client, db, name, kwargs):
    response = client.get(reverse(name, kwargs=kwargs))
    assert response.status_code == 302
    assert response.url.startswith(reverse("login"))


@pytest.mark.parametrize("name,kwargs", LOGIN_REQUIRED_GET)
def test_mutation_pages_render_when_logged_in(auth_client, name, kwargs):
    assert auth_client.get(reverse(name, kwargs=kwargs)).status_code == 200


def test_anonymous_posts_are_rejected(client, change, brief, homelab):
    targets = [
        reverse("change_delete", args=[change.pk]),
        reverse("brief_delete", args=[brief.slug]),
        reverse("brief_add_note", args=[brief.slug]),
        reverse("brief_complete", args=[brief.slug]),
        reverse("project_delete", args=[homelab.slug]),
        reverse("token_list"),
    ]
    for url in targets:
        response = client.post(url, {"body": "x", "name": "x"})
        assert response.status_code == 302 and response.url.startswith(reverse("login")), url
    assert ChangeEntry.objects.filter(pk=change.pk).exists()
    assert Brief.objects.filter(pk=brief.pk).exists()
    assert not BriefNote.objects.exists()
    assert not ApiToken.objects.exists()


def test_login_and_logout(client, user):
    response = client.post(reverse("login"), {"username": "alice", "password": "correct-horse-battery"})
    assert response.status_code == 302
    assert client.get(reverse("token_list")).status_code == 200
    client.post(reverse("logout"))
    assert client.get(reverse("token_list")).status_code == 302


def test_login_is_remembered_for_30_days(client, user):
    response = client.post(reverse("login"), {"username": "alice", "password": "correct-horse-battery"})
    cookie = response.cookies["sessionid"]
    assert cookie["max-age"] == 60 * 60 * 24 * 30
    assert cookie["expires"]


def test_changelog_shows_and_filters(client, change, homelab, demo_app):
    ChangeEntry.objects.create(project=demo_app, title="Deployed site v2", host="web1")
    body = client.get(reverse("changelog")).content.decode()
    assert "Moved VLAN 20" in body and "Deployed site v2" in body
    body = client.get(reverse("changelog"), {"q": "vlan"}).content.decode()
    assert "Moved VLAN 20" in body and "Deployed site v2" not in body
    client.get(reverse("project_changelog", args=["demo-app"]))
    body = client.get(reverse("changelog"), {"q": ""}).content.decode()
    assert "Deployed site v2" in body and "Moved VLAN 20" not in body


def test_markdown_is_sanitised(client, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="XSS", description="**bold** <script>alert(1)</script>")
    body = client.get(reverse("change_detail", args=[entry.pk])).content.decode()
    assert "<strong>bold</strong>" in body
    assert "<script>alert(1)</script>" not in body


def test_log_change_button_only_when_logged_in(client, auth_client, db):
    assert "Log Change" not in client.get(reverse("changelog")).content.decode()
    assert "Log Change" in auth_client.get(reverse("changelog")).content.decode()


def test_create_change_via_web(auth_client, homelab, networking):
    response = auth_client.post(
        reverse("change_create"),
        {"project": homelab.pk, "category": networking.pk, "entry_date": "2026-11-01", "title": "Web change", "description": "x"},
    )
    entry = ChangeEntry.objects.get(title="Web change")
    assert response.status_code == 302 and response.url == entry.get_absolute_url()
    assert entry.category == networking


def test_web_change_rejects_foreign_category(auth_client, demo_app, networking):
    response = auth_client.post(
        reverse("change_create"),
        {"project": demo_app.pk, "category": networking.pk, "entry_date": "2026-11-01", "title": "Bad"},
    )
    assert response.status_code == 200
    assert not ChangeEntry.objects.filter(title="Bad").exists()


def test_change_form_options_carry_project(auth_client, networking):
    body = auth_client.get(reverse("change_create")).content.decode()
    assert f'data-project="{networking.project_id}"' in body


def test_edit_and_delete_change(auth_client, change):
    data = {"project": change.project_id, "entry_date": "2026-11-02", "title": "Renamed", "description": ""}
    auth_client.post(reverse("change_detail", args=[change.pk]), data)
    change.refresh_from_db()
    assert change.title == "Renamed" and change.category is None
    auth_client.post(reverse("change_delete", args=[change.pk]))
    assert not ChangeEntry.objects.filter(pk=change.pk).exists()


def test_detail_pages_edit_in_place_when_logged_in(client, auth_client, change, brief):
    for obj, edit_name in ((change, "change_edit"), (brief, "brief_edit")):
        url = obj.get_absolute_url()
        assert 'name="title"' in auth_client.get(url).content.decode()
        assert 'name="title"' not in client.get(url).content.decode()
        assert client.post(url, {"title": "Hacked"})["Location"].startswith("/login/")
        assert auth_client.get(reverse(edit_name, args=[obj.pk if obj is change else obj.slug]))["Location"] == url
    response = auth_client.post(change.get_absolute_url(), {"project": change.project_id, "title": ""})
    assert response.status_code == 200 and response.context["form"].errors


def test_brief_list_counts_and_filter(client, homelab):
    Brief.objects.create(project=homelab, title="A", status="queued")
    Brief.objects.create(project=homelab, title="B", status="queued")
    Brief.objects.create(project=homelab, title="C", status="done")
    response = client.get(reverse("brief_list"))
    pills = {p["key"]: p["count"] for p in response.context["pills"]}
    assert pills[""] == 3 and pills["queued"] == 2 and pills["done"] == 1 and pills["rejected"] == 0
    response = client.get(reverse("brief_list"), {"status": "queued"})
    assert {b.title for b in response.context["page"]} == {"A", "B"}


def test_create_brief_via_web_and_rejection_reason(auth_client, homelab):
    auth_client.post(reverse("brief_create"), {"project": homelab.pk, "title": "Idea", "status": "idea", "priority": "high"})
    assert Brief.objects.get(title="Idea").priority == "high"
    response = auth_client.post(
        reverse("brief_create"), {"project": homelab.pk, "title": "Nope", "status": "rejected", "priority": "low"}
    )
    assert response.status_code == 200
    assert not Brief.objects.filter(title="Nope").exists()


def test_brief_form_has_rationale(auth_client, brief, homelab):
    body = auth_client.get(reverse("brief_create")).content.decode()
    assert 'name="rationale"' in body and 'placeholder="Why this brief matters"' in body
    auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {"project": homelab.pk, "title": brief.title, "status": "idea", "priority": "medium", "rationale": "Single point of **failure**"},
    )
    brief.refresh_from_db()
    assert brief.rationale == "Single point of **failure**"


def test_brief_detail_rationale_block_only_when_set(client, brief):
    body = client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert 'id="brief-rationale"' not in body
    brief.rationale = "Single point of **failure**"
    brief.save()
    body = client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert 'id="brief-rationale"' in body and "<strong>failure</strong>" in body
    assert body.index("Because <strong>reasons</strong>") < body.index('id="brief-rationale"')


def test_add_note_with_status_change(auth_client, brief):
    auth_client.post(reverse("brief_add_note", args=[brief.slug]), {"body": "Started", "author": "operator", "status": "in_progress"})
    brief.refresh_from_db()
    note = brief.notes.get()
    assert brief.status == "in_progress"
    assert note.status_change == "idea → in_progress"
    body = auth_client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert "idea → in_progress" in body and "Started" in body


def test_mark_done_and_log_change(auth_client, brief, networking):
    auth_client.post(
        reverse("brief_complete", args=[brief.slug]),
        {"note": "All moved", "log_change": "on", "title": "Pi-hole now in LXC 105", "category": networking.pk, "author": "operator"},
    )
    brief.refresh_from_db()
    assert brief.status == "done" and brief.completed_at
    entry = brief.changes.get()
    assert entry.title == "Pi-hole now in LXC 105" and entry.category == networking and entry.host == "pve1"
    assert brief.notes.get().status_change == "idea → done"


def test_manage_projects_crud(auth_client, homelab):
    auth_client.post(reverse("project_create"), {"name": "Garden", "slug": "", "color": "#22c55e", "sort_order": 99})
    garden = Project.objects.get(name="Garden")
    assert garden.slug == "garden"
    auth_client.post(reverse("category_create", args=["garden"]), {"name": "Irrigation", "slug": "", "color": "#00aaff", "sort_order": 10})
    auth_client.post(reverse("category_create", args=["garden"]), {"name": "Lighting", "slug": "", "color": "#00aaff", "sort_order": 20})
    cats = list(garden.categories.order_by("sort_order"))
    assert [c.name for c in cats] == ["Irrigation", "Lighting"]
    auth_client.post(reverse("category_move", args=["garden", cats[1].pk, "up"]))
    assert [c.name for c in garden.categories.order_by("sort_order")] == ["Lighting", "Irrigation"]
    auth_client.post(reverse("category_edit", args=["garden", cats[0].pk]), {"name": "Watering", "slug": "watering", "color": "#00aaff", "sort_order": 5})
    assert Category.objects.get(pk=cats[0].pk).name == "Watering"
    auth_client.post(reverse("category_delete", args=["garden", cats[0].pk]))
    assert garden.categories.count() == 1
    auth_client.post(reverse("project_delete", args=["garden"]))
    assert not Project.objects.filter(name="Garden").exists()


def test_duplicate_category_name_rejected(auth_client, homelab):
    response = auth_client.post(reverse("category_create", args=["homelab"]), {"name": "Networking", "slug": "", "color": "#00aaff", "sort_order": 1})
    assert response.status_code == 200
    assert homelab.categories.filter(name="Networking").count() == 1


def test_project_with_changes_cannot_be_deleted(auth_client, change, homelab):
    auth_client.post(reverse("project_delete", args=["homelab"]))
    assert Project.objects.filter(pk=homelab.pk).exists()


def test_navbar_lists_projects_and_system(client, db):
    body = client.get(reverse("changelog")).content.decode()
    for text in ("LabLog", "All Projects", "Homelab", "API &amp; MCP", "Django Admin", "Sign In"):
        assert text in body
    assert 'data-bs-theme="dark"' in body and "bootstrap@5.3.3" in body and "bootstrap-icons@1.11.3" in body
    assert "Signed in" not in body and "Manage Projects" not in body


def test_navbar_profile_pill_when_logged_in(auth_client, user):
    user.is_staff = True
    user.save()
    body = auth_client.get(reverse("changelog")).content.decode()
    assert "rounded-pill" in body and "Staff" in body and "Signed in" in body
    assert "Sign Out" in body and f'action="{reverse("logout")}"' in body
    assert "Sign In" not in body


def test_live_stamps_move_and_pages_carry_markers(client, change, brief):
    def stamp(keys):
        return client.get("/live/stamp/", {"keys": keys}).json()["stamp"]

    changes, briefs = stamp("changes"), stamp("briefs")
    assert f'data-keys="changes" data-stamp="{changes}"' in client.get("/", follow=True).content.decode()
    assert f'data-keys="briefs" data-stamp="{briefs}"' in client.get("/briefs/", follow=True).content.decode()
    assert 'data-keys="changes,briefs"' in client.get("/dashboard/").content.decode()
    ChangeEntry.objects.create(project=change.project, title="From a bot")
    assert stamp("changes") != changes and stamp("briefs") == briefs
    brief.notes.create(body="progress")
    assert stamp("briefs") != briefs
