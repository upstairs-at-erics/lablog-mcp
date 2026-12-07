import re

import pytest
from django.urls import reverse

from changelog.models import ApiToken, Brief, BriefNote, Category, ChangeEntry, LogSpace, Project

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
    ("quickstart", {}),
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
    response = client.post(reverse("login"), {"username": "mark", "password": "correct-horse-battery"})
    assert response.status_code == 302
    assert client.get(reverse("token_list")).status_code == 200
    client.post(reverse("logout"))
    assert client.get(reverse("token_list")).status_code == 302


def test_login_is_remembered_for_30_days(client, user):
    response = client.post(reverse("login"), {"username": "mark", "password": "correct-horse-battery"})
    cookie = response.cookies["lablog_sessionid"]
    assert cookie["max-age"] == 60 * 60 * 24 * 30
    assert cookie["expires"]
    # A later visit renews the same 30 days instead of leaving the original expiry to run out.
    again = client.get(reverse("changelog"))
    assert again.cookies["lablog_sessionid"]["max-age"] == 60 * 60 * 24 * 30


def test_other_hosts_redirect_to_the_canonical_one(client, settings):
    settings.CANONICAL_HOST = "lab.example.com"
    response = client.get("/logs/setup/", HTTP_HOST="192.0.2.10:8005")
    assert response.status_code == 302
    assert response["Location"] == "http://lab.example.com:8005/logs/setup/"
    short = client.get("/logs/ydpt5g/?severity=error", HTTP_HOST="node-1:8005")
    assert short["Location"] == "http://lab.example.com:8005/logs/ydpt5g/?severity=error"


def test_canonical_host_leaves_hooks_api_posts_and_loopback(client, settings, db):
    settings.CANONICAL_HOST = "lab.example.com"
    assert client.get("/login/", HTTP_HOST="127.0.0.1:8005").status_code == 200
    assert client.get("/login/", HTTP_HOST="lab.example.com:8005").status_code == 200
    hook = client.post(
        "/hooks/logs/missing/",
        data=b"{}",
        content_type="application/json",
        HTTP_HOST="192.0.2.10:8005",
    )
    assert hook.status_code == 404
    posted = client.post("/login/", HTTP_HOST="192.0.2.10:8005")
    assert posted.status_code != 302 or "lab.example.com" not in posted.get("Location", "")


def test_cookie_names_do_not_clash_with_other_apps(client, user):
    from django.conf import settings as live

    assert live.SESSION_COOKIE_NAME == "lablog_sessionid" and live.CSRF_COOKIE_NAME == "lablog_csrftoken"
    login_page = client.get(reverse("login"))
    assert "lablog_csrftoken" in login_page.cookies and "csrftoken" not in login_page.cookies
    response = client.post(reverse("login"), {"username": "mark", "password": "correct-horse-battery"})
    assert response.status_code == 302
    assert "lablog_sessionid" in response.cookies and "sessionid" not in response.cookies
    assert client.get(reverse("token_list")).status_code == 200


def test_csrf_cookie_name_works_with_enforced_checks(user):
    from django.test import Client

    client = Client(enforce_csrf_checks=True)
    page = client.get(reverse("login")).content.decode()
    token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page).group(1)
    response = client.post(reverse("login"), {"username": "mark", "password": "correct-horse-battery", "csrfmiddlewaretoken": token})
    assert response.status_code == 302 and "lablog_sessionid" in response.cookies


def test_cookie_names_overridable_from_env(monkeypatch):
    import importlib

    import lablog_project.settings as module

    monkeypatch.setenv("DJANGO_SESSION_COOKIE_NAME", "custom_session")
    monkeypatch.setenv("DJANGO_CSRF_COOKIE_NAME", "custom_csrf")
    try:
        reloaded = importlib.reload(module)
        assert reloaded.SESSION_COOKIE_NAME == "custom_session" and reloaded.CSRF_COOKIE_NAME == "custom_csrf"
    finally:
        monkeypatch.delenv("DJANGO_SESSION_COOKIE_NAME")
        monkeypatch.delenv("DJANGO_CSRF_COOKIE_NAME")
        importlib.reload(module)


def test_changelog_shows_and_filters(client, change, homelab, shakedown):
    ChangeEntry.objects.create(project=shakedown, title="Deployed site v2", host="web1")
    body = client.get(reverse("changelog")).content.decode()
    assert "Moved VLAN 20" in body and "Deployed site v2" in body
    body = client.get(reverse("changelog"), {"q": "vlan"}).content.decode()
    assert "Moved VLAN 20" in body and "Deployed site v2" not in body
    client.get(reverse("project_changelog", args=["shakedown-online"]))
    body = client.get(reverse("changelog"), {"q": ""}).content.decode()
    assert "Deployed site v2" in body and "Moved VLAN 20" not in body


def test_markdown_is_sanitised(client, homelab):
    entry = ChangeEntry.objects.create(project=homelab, title="XSS", description="**bold** <script>alert(1)</script>")
    body = client.get(reverse("change_detail", args=[entry.pk])).content.decode()
    assert "<strong>bold</strong>" in body
    assert "<script>alert(1)</script>" not in body


def test_changelog_layout_pill_is_remembered(client, auth_client, homelab):
    ChangeEntry.objects.create(project=homelab, title="Release notes", description="**bold** <script>alert(1)</script>")
    signed_out = client.get(reverse("changelog")).content.decode()
    assert "filter-layout-compact" in signed_out and "list-group-item" in signed_out and 'class="gh-log"' not in signed_out
    signed_in = auth_client.get(reverse("changelog")).content.decode()
    assert signed_in.index("filter-layout-compact") < signed_in.index("filter-layout-standard") < signed_in.index("Log Change")
    standard = client.get(reverse("changelog"), {"layout": "standard"}).content.decode()
    assert 'class="gh-log"' in standard and "<strong>bold</strong>" in standard and "<script>alert(1)</script>" not in standard
    assert "list-group-item" not in standard
    assert client.get(reverse("changelog")).status_code == 302
    remembered = client.get(reverse("changelog"), follow=True)
    assert "layout=standard" in remembered.redirect_chain[-1][0]
    assert client.get(reverse("changelog"), {"layout": "nope"}).url == reverse("changelog")
    assert 'class="gh-log"' not in client.get(reverse("changelog")).content.decode()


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


def test_web_change_rejects_foreign_category(auth_client, shakedown, networking):
    response = auth_client.post(
        reverse("change_create"),
        {"project": shakedown.pk, "category": networking.pk, "entry_date": "2026-11-01", "title": "Bad"},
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


def test_brief_detail_autosaves_dropdowns_and_title(auth_client, brief):
    page = auth_client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert 'id="brief-form"' in page and "X-Autosave" in page and ">Reset</a>" not in page
    assert 'getElementById("id_status")' in page and "event.detail" in page
    assert 'live-mark' in page.split('for="id_status"', 1)[1].split("</label>", 1)[0]
    assert 'data-bs-target="#description-modal"' in page and "Save</button>" in page
    brief.description = "Keep **this**"
    brief.save()
    saved = auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {
            "project": brief.project_id, "title": "Renamed from the card", "status": "queued", "priority": "high",
            "description": "Keep **this**", "rationale": brief.rationale, "source": "desk",
        },
        HTTP_X_AUTOSAVE="1",
    )
    assert saved.status_code == 200 and saved.json()["ok"] is True
    brief.refresh_from_db()
    assert brief.title == "Renamed from the card" and brief.status == "queued" and brief.priority == "high"
    assert brief.description == "Keep **this**" and brief.source == "desk"
    rejected = auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {"project": brief.project_id, "title": brief.title, "status": "rejected", "priority": brief.priority, "description": brief.description},
        HTTP_X_AUTOSAVE="1",
    )
    assert rejected.status_code == 400 and "reason" in rejected.content.decode()
    brief.refresh_from_db()
    assert brief.status == "queued"


def test_brief_status_dropdown_records_status_history(auth_client, brief):
    from changelog.services import dashboard as dash

    saved = auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {
            "project": brief.project_id, "title": brief.title, "status": "queued", "priority": brief.priority,
            "description": brief.description, "rationale": brief.rationale,
        },
        HTTP_X_AUTOSAVE="1",
    )
    assert saved.status_code == 200 and saved.json()["ok"] is True
    brief.refresh_from_db()
    note = brief.notes.get()
    assert brief.status == "queued" and note.status_change == "idea → queued"
    timelines = dash.status_timelines(Brief.objects.filter(pk=brief.pk))
    assert [status for _moment, status in timelines[brief.pk]] == ["idea", "queued"]
    now = {series["key"]: series["now"] for series in dash.status_over_time(timelines)["series"]}
    assert now["idea"] == 0 and now["queued"] == 1
    done = auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {
            "project": brief.project_id, "title": brief.title, "status": "done", "priority": brief.priority,
            "description": brief.description, "rationale": brief.rationale,
        },
        HTTP_X_AUTOSAVE="1",
    )
    assert done.status_code == 200
    brief.refresh_from_db()
    assert brief.status == "done" and brief.completed_at is not None and brief.changes.count() == 0
    assert list(brief.notes.order_by("id").values_list("status_change", flat=True)) == ["idea → queued", "queued → done"]
    rejected = auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {
            "project": brief.project_id, "title": brief.title, "status": "rejected", "priority": brief.priority,
            "description": brief.description, "rationale": brief.rationale, "rejection_reason": "Not now",
        },
        HTTP_X_AUTOSAVE="1",
    )
    assert rejected.status_code == 200
    brief.refresh_from_db()
    assert brief.status == "rejected" and brief.rejection_reason == "Not now" and brief.completed_at is None
    assert brief.notes.order_by("id").last().status_change == "done → rejected"


def test_brief_form_has_rationale(auth_client, brief, homelab):
    body = auth_client.get(reverse("brief_create")).content.decode()
    assert 'name="rationale"' in body and 'placeholder="Why this brief matters"' in body
    auth_client.post(
        reverse("brief_detail", args=[brief.slug]),
        {"project": homelab.pk, "title": brief.title, "status": "idea", "priority": "medium", "rationale": "Single point of **failure**"},
    )
    brief.refresh_from_db()
    assert brief.rationale == "Single point of **failure**"


def test_brief_tagging_card_leads_with_hosts_and_a_remembered_collapse(auth_client, brief):
    brief.guest = "ubuntu22-server"
    brief.save()
    body = auth_client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert body.index('id="brief-tagging"') < body.index('id="id_description"')
    header = body[body.index('id="tagging-summary"'):body.index('id="brief-tagging"')]
    assert "pve1" in header and "bi-hdd-rack" in header
    assert "ubuntu22-server" in header and "bi-box" in header
    assert "pihole" in header and "bi-gear-wide-connected" in header
    assert 'aria-controls="brief-tagging"' in header and 'aria-expanded="false"' in header
    assert 'class="collapse" id="brief-tagging"' in body
    assert "lablog_brief_tagging_open" in body


def test_logged_in_brief_detail_renders_description_markdown(auth_client, brief):
    body = auth_client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert "<strong>reasons</strong>" in body and 'name="description"' in body
    header = body[body.index("> Description"):body.index('name="description"')]
    from changelog.templatetags.lablog import hr_ago
    assert f"created: {hr_ago(brief.created_at)}" in header and f"updated: {hr_ago(brief.updated_at)}" in header
    assert "hr ago" in header or "min ago" in header
    assert body.index('id="id_rationale"') < body.index('id="id_description"')
    assert 'form-label h6 fw-bold text-white mb-2" for="id_rationale"' in body
    assert 'form-label h6 fw-bold text-white mb-2" for="id_description"' in body
    assert 'id="rationale-preview"' in body and 'data-markdown-preview="rationale-preview"' in body
    assert header.count("text-body-secondary") >= 2
    assert 'id="description-preview"' in body and "/markdown/preview/" in body
    assert 'data-bs-target="#description-modal"' in body
    modal = body[body.index('id="description-modal"'):]
    assert modal.index('id="id_description"') < modal.index('id="description-preview"')
    assert "Cancel</button>" in modal and "Save</button>" in modal
    assert 'class="collapse" id="brief-description"' in body
    assert 'aria-controls="brief-description"' in body and "lablog_brief_description_open" in body
    assert 'data-bs-target="#rationale-modal"' in body
    rationale = body[body.index('id="rationale-modal"'):body.index('id="description-modal"')]
    assert rationale.index('id="id_rationale"') < rationale.index('id="rationale-preview"')
    assert "Cancel</button>" in rationale and "Save</button>" in rationale
    assert 'class="collapse show" id="brief-rationale-body"' in body
    assert 'aria-controls="brief-rationale-body" aria-expanded="true"' in body or 'aria-expanded="true" aria-controls="brief-rationale-body"' in body
    assert 'data-open-key="lablog_brief_rationale_open"' in body


def test_markdown_preview_follows_the_editor(auth_client, client):
    denied = client.post(reverse("markdown_preview"), {"text": "Hello **there**"})
    assert denied.status_code == 302 and "/login/" in denied["Location"]
    response = auth_client.post(reverse("markdown_preview"), {"text": "Hello **there**\n\n<script>alert(1)</script>"})
    assert response.status_code == 200
    body = response.content.decode()
    assert "<strong>there</strong>" in body and "<script" not in body.lower()
    empty = auth_client.post(reverse("markdown_preview"), {"text": "   "})
    assert "Markdown preview" in empty.content.decode()


def test_brief_detail_rationale_block_only_when_set(client, brief):
    body = client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert 'id="brief-rationale"' not in body
    brief.rationale = "Single point of **failure**"
    brief.save()
    body = client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert 'id="brief-rationale"' in body and "<strong>failure</strong>" in body
    assert body.index('id="brief-rationale"') < body.index("Because <strong>reasons</strong>")


def test_add_note_with_status_change(auth_client, brief):
    auth_client.post(reverse("brief_add_note", args=[brief.slug]), {"body": "Started", "author": "Mark", "status": "in_progress"})
    brief.refresh_from_db()
    note = brief.notes.get()
    assert brief.status == "in_progress"
    assert note.status_change == "idea → in_progress"
    body = auth_client.get(reverse("brief_detail", args=[brief.slug])).content.decode()
    assert "idea → in_progress" in body and "Started" in body


def test_mark_done_and_log_change(auth_client, brief, networking):
    auth_client.post(
        reverse("brief_complete", args=[brief.slug]),
        {"note": "All moved", "log_change": "on", "title": "Pi-hole now in LXC 105", "category": networking.pk, "author": "Mark"},
    )
    brief.refresh_from_db()
    assert brief.status == "done" and brief.completed_at
    entry = brief.changes.get()
    assert entry.title == "Pi-hole now in LXC 105" and entry.category == networking and entry.host == "pve1"
    assert brief.notes.get().status_change == "idea → done"


def test_project_cards_star_log_spaces_by_how_recently_they_logged(auth_client, homelab, shakedown, fake_redis):
    from datetime import timedelta

    from django.utils import timezone

    from changelog.tests.test_logs import add_at

    LogSpace.objects.create(project=homelab, name="Empty", slug="emptys")
    recent = LogSpace.objects.create(project=shakedown, name="Web", slug="shkweb")
    quiet = Project.objects.create(name="Quiet", slug="quiet", color="#888888")
    LogSpace.objects.create(project=quiet, name="Hidden", slug="hidlog", is_hidden=True)
    stale = Project.objects.create(name="Stale", slug="stale", color="#888888")
    old = LogSpace.objects.create(project=stale, name="Old", slug="oldlog")
    now = timezone.now()
    add_at(fake_redis, recent.slug, now - timedelta(hours=1), "now")
    add_at(fake_redis, old.slug, now - timedelta(days=3), "old")
    body = auth_client.get(reverse("manage_projects")).content.decode()

    def star(project):
        card = body.split(f'id="project-{project.slug}"', 1)[1]
        return card.split(project.ref, 1)[1].split("<code", 1)[0]

    assert "log-star-empty" in star(homelab) and "mdi-star-outline" in star(homelab)
    assert "log-star-active" in star(shakedown) and "mdi-star\"" in star(shakedown)
    assert "log-star-stale" in star(stale)
    assert "log-star" not in star(quiet)


def test_project_card_filters_apply_before_the_cards_and_are_remembered(auth_client, homelab, shakedown, fake_redis):
    from datetime import timedelta

    from django.utils import timezone

    from changelog.tests.test_logs import add_at

    ChangeEntry.objects.create(project=homelab, title="A change")
    Brief.objects.create(project=shakedown, title="A brief", status="queued")
    space = LogSpace.objects.create(project=homelab, name="Live", slug="livlog")
    add_at(fake_redis, space.slug, timezone.now() - timedelta(hours=1), "now")
    logging = auth_client.get(reverse("manage_projects"), {"logging": "1"}).content.decode()
    assert f'id="project-{homelab.slug}"' in logging
    assert f'id="project-{shakedown.slug}"' not in logging
    assert 'id="filter-logging-1" value="1" autocomplete="off" checked' in logging
    quiet = auth_client.get(reverse("manage_projects"), {"changes": "0", "briefs": "1"}).content.decode()
    assert f'id="project-{shakedown.slug}"' in quiet and f'id="project-{homelab.slug}"' not in quiet
    assert auth_client.get(reverse("manage_projects")).status_code == 302
    remembered = auth_client.get(reverse("manage_projects"), follow=True)
    assert "briefs=1" in remembered.redirect_chain[-1][0] and "changes=0" in remembered.redirect_chain[-1][0]
    assert auth_client.get(reverse("manage_projects"), {"logging": "nope"}).url == reverse("manage_projects")
    cleared = auth_client.get(reverse("manage_projects"), {"reset": "1"})
    assert cleared.status_code == 302 and cleared.url == reverse("manage_projects")
    assert f'id="project-{homelab.slug}"' in auth_client.get(reverse("manage_projects")).content.decode()


def test_manage_projects_categories_collapse_in_the_card(auth_client, homelab):
    body = auth_client.get(reverse("manage_projects")).content.decode()
    card = body.split(f'id="project-{homelab.slug}"', 1)[1].split('id="project-', 1)[0]
    header, collapse = card.split(f'id="categories-{homelab.slug}"', 1)
    assert f'sort {homelab.sort_order}' in header
    assert f'aria-controls="categories-{homelab.slug}"' in header
    assert "Add category" not in header
    assert 'data-project-categories="' + homelab.slug + '"' in collapse
    assert "Add category" in collapse
    assert "Networking" in collapse
    assert "lablog_project_categories_open" in body
    assert body.index("Expand all") < body.index("Collapse all") < body.index("New Project")


def test_project_edit_opens_in_a_modal_and_saves(auth_client, homelab):
    page = auth_client.get(reverse("manage_projects")).content.decode()
    assert f'data-bs-target="#edit-project-{homelab.slug}"' in page
    assert f'href="{reverse("project_edit", args=[homelab.slug])}"' not in page
    response = auth_client.post(reverse("manage_projects"), {
        "edit_slug": homelab.slug,
        "homelab-name": "Home Lab",
        "homelab-slug": homelab.slug,
        "homelab-description": "From the modal",
        "homelab-color": "#112233",
        "homelab-sort_order": homelab.sort_order,
    })
    assert response.status_code == 302 and response.url == reverse("manage_projects")
    homelab.refresh_from_db()
    assert (homelab.name, homelab.description, homelab.color) == ("Home Lab", "From the modal", "#112233")


def test_project_edit_modal_stays_open_when_the_name_is_missing(auth_client, homelab):
    response = auth_client.post(reverse("manage_projects"), {
        "edit_slug": homelab.slug,
        "homelab-name": "",
        "homelab-slug": homelab.slug,
        "homelab-color": "#112233",
        "homelab-sort_order": homelab.sort_order,
    })
    assert response.status_code == 200
    html = response.content.decode()
    modal = html[html.index(f'id="edit-project-{homelab.slug}"'):]
    assert "data-open-on-load" in modal[:modal.index(">")]
    assert "This field is required." in modal
    homelab.refresh_from_db()
    assert homelab.name == "Homelab"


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


def test_quickstart_is_on_the_profile_menu(auth_client):
    page = auth_client.get(reverse("quickstart"))
    body = page.content.decode()
    assert page.status_code == 200
    assert 'href="/quickstart/"' in body
    assert "API Panel" in body
    assert 'dropdown-item text-warning" href="/api/v1/"' in body
    assert ">Environment<" in body
    assert ">App Kickstart<" in body
    assert ">Agent<" in body
    assert 'start="4"' in body
    assert "REDIS_URL" in body
    assert "log_change" in body
    assert "suggest a LabLog log space" in body
    assert "/logs/&lt;slug&gt;/edit/" in body
    assert "http://testserver/mcp" in body
    assert "http://testserver/api/v1/" in body
    assert 'data-copy-target="#agent-brief"' in body
    assert "data-copy-plain" in body


def test_navbar_lists_projects_and_system(client, db):
    body = client.get(reverse("changelog")).content.decode()
    for text in ("LabLog", "All Projects", "Shakedown Online", "API &amp; MCP", "Django Admin", "Sign In"):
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


def test_api_root_links_back_to_the_app(auth_client):
    page = auth_client.get("/api/v1/", HTTP_ACCEPT="text/html")
    body = page.content.decode()
    assert page.status_code == 200
    assert "text/html" in page["Content-Type"]
    assert 'href="/" style="color:#fff">Back to app</a>' in body
