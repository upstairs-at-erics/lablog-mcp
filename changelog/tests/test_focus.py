import re

import pytest
from django.test import Client

from changelog.models import Brief, Category, ChangeEntry, Project


@pytest.fixture
def browser(db):
    return Client()


@pytest.fixture
def data(homelab, shakedown, networking):
    deploy = Category.objects.create(project=shakedown, name="Deploys")
    ChangeEntry.objects.create(project=homelab, category=networking, title="Homelab VLAN change")
    ChangeEntry.objects.create(project=shakedown, category=deploy, title="Shakedown deploy change")
    Brief.objects.create(project=homelab, title="Homelab queued brief", status="queued")
    Brief.objects.create(project=homelab, title="Homelab done brief", status="done")
    Brief.objects.create(project=shakedown, title="Shakedown queued brief", status="queued")
    return {"deploy": deploy}


def page(client, path):
    return client.get(path, follow=True).content.decode()


# -- switching ------------------------------------------------------------------------


def test_focus_menu_stars_projects_with_log_spaces(browser, homelab, shakedown):
    from changelog.models import LogSpace

    LogSpace.objects.create(project=homelab, name="PBS sync", slug="pbsync")
    LogSpace.objects.create(project=shakedown, name="Hidden", slug="hidlog", is_hidden=True)
    html = page(browser, "/")
    start = html.index('id="project-focus"')
    menu = html[start:html.index("</ul>", start)]
    assert "focus-menu" in menu and "data-bs-boundary=\"viewport\"" in html[start:start + 600]
    assert menu.count("bi-star-fill") == 1
    items = re.findall(r'<button type="submit" class="dropdown-item.*?</button>', menu, flags=re.S)
    starred = next(item for item in items if homelab.ref in item)
    assert starred.index(homelab.ref) < starred.index("bi-star-fill")
    assert "bi-star-fill" not in next(item for item in items if shakedown.ref in item)
    names = [
        re.search(r"bi-circle-fill.*?</i>\s*([^<]+)", item, flags=re.S).group(1).strip()
        for item in items if "bi-circle-fill" in item
    ]
    assert names[0] == homelab.name
    assert names[1:] == sorted(names[1:], key=str.casefold)


def test_default_is_all_projects(browser, data):
    body = page(browser, "/")
    assert "Homelab VLAN change" in body and "Shakedown deploy change" in body
    assert 'class="text-truncate focus-pill-name">All Projects</span>' in body
    assert "focused_project" not in browser.session


def test_post_focus_sets_session_and_redirects_back(browser, data):
    response = browser.post("/focus/homelab/", {"next": "/briefs/?status=queued"})
    assert response.status_code == 302 and response["Location"] == "/briefs/?status=queued"
    assert browser.session["focused_project"] == "homelab"


def test_focus_all_clears(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    response = browser.post("/focus/all/", {"next": "/"})
    assert response["Location"] == "/" and "focused_project" not in browser.session


def test_focus_unknown_project_is_404(browser, db):
    assert browser.post("/focus/nope/").status_code == 404


def test_focus_falls_back_to_referer_then_root(browser, data):
    assert browser.post("/focus/homelab/", HTTP_REFERER="http://testserver/briefs/")["Location"] == "/briefs/"
    assert browser.post("/focus/homelab/")["Location"] == "/"


def test_focus_rejects_offsite_next(browser, data):
    assert browser.post("/focus/homelab/", {"next": "https://evil.example/"})["Location"] == "/"


def test_focus_leaves_other_projects_detail_page(browser, data, shakedown):
    entry = ChangeEntry.objects.get(project=shakedown)
    brief = Brief.objects.get(project=shakedown)
    assert browser.post("/focus/homelab/", {"next": f"/changes/{entry.pk}/"})["Location"] == "/"
    assert browser.post("/focus/homelab/", {"next": f"/briefs/{brief.slug}/"})["Location"] == "/briefs/"
    assert browser.post("/focus/shakedown-online/", {"next": f"/changes/{entry.pk}/"})["Location"] == f"/changes/{entry.pk}/"
    assert browser.post("/focus/all/", {"next": f"/briefs/{brief.slug}/"})["Location"] == f"/briefs/{brief.slug}/"


def test_focus_drops_page_and_project_from_next(browser, data):
    assert browser.post("/focus/homelab/", {"next": "/?page=3&project=x&q=vlan"})["Location"] == "/?q=vlan"


def test_projects_route_sets_focus_and_redirects(browser, data):
    response = browser.get("/projects/shakedown-online/")
    assert response.status_code == 302 and response["Location"] == "/"
    assert browser.session["focused_project"] == "shakedown-online"
    assert browser.get("/projects/nope/").status_code == 404


def test_stale_saved_focus_falls_back_to_all(browser, data):
    session = browser.session
    session["focused_project"] = "deleted-project"
    session.save()
    body = page(browser, "/")
    assert "Shakedown deploy change" in body and "Homelab VLAN change" in body


# -- persistence ----------------------------------------------------------------------


def test_focus_persists_across_changelog_and_briefs(browser, data):
    browser.post("/focus/shakedown-online/", {"next": "/"})
    changelog = page(browser, "/")
    briefs = page(browser, "/briefs/")
    assert "Shakedown deploy change" in changelog and "Homelab VLAN change" not in changelog
    assert "Shakedown queued brief" in briefs and "Homelab queued brief" not in briefs
    assert 'focus-pill-name">Shakedown Online</span>' in changelog and 'focus-pill-name">Shakedown Online</span>' in briefs


def test_focus_survives_login_and_logout(client, user, data):
    client.post("/focus/homelab/", {"next": "/"})
    client.post("/login/", {"username": "mark", "password": "correct-horse-battery"})
    assert client.session["focused_project"] == "homelab"
    client.post("/logout/")
    assert client.session["focused_project"] == "homelab"
    assert "Shakedown deploy change" not in page(client, "/")


def test_logout_keeps_remembered_filters_too(client, user, data):
    client.force_login(user)
    client.get("/briefs/", {"priority": "high"})
    client.post("/logout/")
    assert "priority=high" in client.get("/briefs/")["Location"]


# -- category reset -------------------------------------------------------------------


def test_switching_project_clears_stale_remembered_category(browser, data, networking):
    browser.post("/focus/homelab/", {"next": "/"})
    browser.get("/", {"category": "networking", "host": "pve1"})
    browser.post("/focus/shakedown-online/", {"next": "/"})
    location = browser.get("/")["Location"]
    assert "category=" not in location and "host=pve1" in location
    assert "category" not in browser.session["lablog_filters:changelog"]


def test_refocusing_same_project_keeps_category(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    browser.get("/", {"category": "networking"})
    browser.post("/focus/homelab/", {"next": "/"})
    assert "category=networking" in browser.get("/")["Location"]


def test_switching_project_strips_category_from_next(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    assert browser.post("/focus/shakedown-online/", {"next": "/?category=networking&q=x"})["Location"] == "/?q=x"
    assert browser.post("/focus/shakedown-online/", {"next": "/?category=deploys"})["Location"] == "/?category=deploys"


def test_focus_all_keeps_plain_remembered_values(browser, data):
    browser.get("/dashboard/", {"tab": "changes", "period": "day"})
    response = browser.post("/focus/all/", {"next": "/dashboard/?tab=changes&period=day"})
    assert response.status_code == 302
    assert browser.session["lablog_filters:dashboard:changes"] == "day"


def test_focus_all_drops_category(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    browser.get("/", {"category": "networking"})
    browser.post("/focus/all/", {"next": "/"})
    assert browser.get("/").status_code == 200


def test_category_badge_link_focuses_and_filters(browser, data):
    response = browser.get("/focus/homelab/", {"next": "/?category=networking"})
    assert response["Location"] == "/?category=networking"
    body = page(browser, response["Location"])
    assert "Homelab VLAN change" in body and 'value="networking" selected' in body


# -- scoping --------------------------------------------------------------------------


def test_changelog_category_dropdown_follows_focus(browser, data):
    body = page(browser, "/")
    assert 'name="category" class="form-select form-select-sm" onchange="this.form.requestSubmit()" disabled' in body
    browser.post("/focus/shakedown-online/", {"next": "/"})
    body = page(browser, "/")
    assert 'value="deploys"' in body and 'value="networking"' not in body


def test_unfocused_category_param_is_ignored(browser, data):
    body = browser.get("/", {"category": "networking"}).content.decode()
    assert "Shakedown deploy change" in body


def test_search_is_scoped(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    assert "Shakedown deploy change" not in browser.get("/", {"q": "change"}).content.decode()
    assert "Shakedown queued brief" not in browser.get("/briefs/", {"q": "brief"}).content.decode()


def test_project_query_param_cannot_override_focus(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    body = browser.get("/", {"project": "shakedown-online"}).content.decode()
    assert "Homelab VLAN change" in body and "Shakedown deploy change" not in body


def test_brief_status_counts_are_scoped(browser, data):
    def counts(body):
        import re

        return dict(re.findall(r'status=(\w*)">\s*\w[\w ]*<span class="badge [^"]+">(\d+)</span>', body))

    everything = counts(page(browser, "/briefs/"))
    assert everything[""] == "3" and everything["queued"] == "2" and everything["done"] == "1"
    browser.post("/focus/shakedown-online/", {"next": "/briefs/"})
    scoped = counts(page(browser, "/briefs/"))
    assert scoped[""] == "1" and scoped["queued"] == "1" and scoped["done"] == "0"


def test_project_badge_hidden_when_focused(browser, data):
    assert "/focus/homelab/?next=%2F" in page(browser, "/")
    browser.post("/focus/homelab/", {"next": "/"})
    assert "/focus/homelab/?next=%2F" not in page(browser, "/")
    assert "/focus/homelab/?next=%2Fbriefs%2F" not in page(browser, "/briefs/")


def test_project_filter_dropdowns_removed(browser, data):
    for path in ("/", "/briefs/"):
        body = page(browser, path)
        assert 'name="project"' not in body and "All projects</option>" not in body


def test_api_and_mcp_ignore_focus(api, mcp, data):
    api.client.post("/focus/homelab/", {"next": "/"})
    titles = {c["title"] for c in api.get("/api/v1/changes/").json()["results"]}
    assert titles == {"Homelab VLAN change", "Shakedown deploy change"}
    assert {c["title"] for c in api.get("/api/v1/changes/", {"project": "shakedown-online"}).json()["results"]} == {"Shakedown deploy change"}
    mcp.client.post("/focus/homelab/", {"next": "/"})
    result = mcp.call("list_changes").json()["result"]["structuredContent"]
    assert result["count"] == 2


# -- create forms ---------------------------------------------------------------------


def test_create_forms_preselect_focus(auth_client, data, shakedown):
    auth_client.post("/focus/shakedown-online/", {"next": "/"})
    for path in ("/changes/new/", "/briefs/new/"):
        body = auth_client.get(path).content.decode()
        assert f'<option value="{shakedown.pk}" selected>' in body, path


def test_create_forms_without_focus_preselect_nothing(auth_client, data, homelab):
    assert f'<option value="{homelab.pk}" selected>' not in auth_client.get("/changes/new/").content.decode()


def test_explicit_project_or_brief_beats_focus(auth_client, data, homelab, shakedown):
    auth_client.post("/focus/shakedown-online/", {"next": "/"})
    assert f'<option value="{homelab.pk}" selected>' in auth_client.get("/changes/new/", {"project": "homelab"}).content.decode()
    brief = Brief.objects.get(title="Homelab queued brief")
    assert f'<option value="{homelab.pk}" selected>' in auth_client.get("/changes/new/", {"brief": brief.slug}).content.decode()


# -- navbar ---------------------------------------------------------------------------


def test_navbar_switcher_lists_active_projects_and_all(browser, data):
    Project.objects.create(name="Old Thing", is_archived=True)
    body = page(browser, "/")
    assert 'action="/focus/all/"' in body and 'action="/focus/homelab/"' in body and 'action="/focus/shakedown-online/"' in body
    assert 'action="/focus/old-thing/"' not in body
    assert 'name="next" value="/"' in body
    assert "Manage Projects" not in body


def test_navbar_manage_link_when_logged_in(auth_client, data):
    body = page(auth_client, "/")
    system = body[body.index("> System"):body.index("Django Admin")]
    assert system.index("> Status") < system.index("Projects &amp; Categories") < system.index("> Hosts")
    focus = body[body.index('id="project-focus"'):body.index("</ul>", body.index('id="project-focus"'))]
    assert "Projects &amp; Categories" not in focus


def test_navbar_focus_on_every_page(browser, data):
    browser.post("/focus/homelab/", {"next": "/"})
    for path in ("/system/status/", "/briefs/", "/login/"):
        assert 'focus-pill-name">Homelab</span>' in page(browser, path), path
