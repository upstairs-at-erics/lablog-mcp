from datetime import date

import pytest
from django.test import Client

from changelog.models import Brief, ChangeEntry


@pytest.fixture
def browser(db):
    return Client()


def _titles(response, items):
    body = response.content.decode()
    return sorted((body.index(t), t) for t in items if t in body)


# -- changelog ------------------------------------------------------------------------


def test_bare_changelog_visit_restores_saved_filters(browser, homelab):
    browser.get("/", {"q": "vlan", "host": "sw1", "sort": "oldest", "guest": ""})
    response = browser.get("/")
    assert response.status_code == 302
    location = response["Location"]
    assert location.startswith("/?") and "q=vlan" in location and "host=sw1" in location and "sort=oldest" in location
    assert "guest=" not in location


def test_restored_changelog_shows_filters_in_form(browser, change):
    browser.get("/", {"q": "VLAN"})
    response = browser.get("/", follow=True)
    body = response.content.decode()
    assert 'name="q" value="VLAN"' in body and "Moved VLAN 20" in body
    assert 'href="?reset=1"' in body


def test_first_visit_does_not_redirect(browser):
    assert browser.get("/").status_code == 200


def test_submitting_empty_filters_clears_saved(browser):
    browser.get("/", {"q": "vlan"})
    browser.get("/", {"q": "", "host": "", "sort": "newest"})
    assert browser.get("/").status_code == 200


def test_reset_forgets_and_redirects_clean(browser):
    browser.get("/", {"q": "vlan"})
    response = browser.get("/", {"reset": "1"})
    assert response.status_code == 302 and response["Location"] == "/"
    assert browser.get("/").status_code == 200


def test_paging_does_not_overwrite_saved_filters(browser):
    browser.get("/", {"q": "vlan"})
    browser.get("/", {"page": "2"})
    assert "q=vlan" in browser.get("/")["Location"]


def test_old_saved_project_param_is_ignored(browser, homelab):
    session = browser.session
    session["lablog_filters:changelog"] = {"project": "homelab", "service": "unifi"}
    session.save()
    location = browser.get("/")["Location"]
    assert "service=unifi" in location and "project=" not in location


def test_changelog_sort_oldest(browser, homelab):
    ChangeEntry.objects.create(project=homelab, title="Older change", entry_date=date(2026, 1, 1))
    ChangeEntry.objects.create(project=homelab, title="Newer change", entry_date=date(2026, 6, 1))
    newest = _titles(browser.get("/"), ["Older change", "Newer change"])
    oldest = _titles(browser.get("/", {"sort": "oldest"}), ["Older change", "Newer change"])
    assert [t for _i, t in newest] == ["Newer change", "Older change"]
    assert [t for _i, t in oldest] == ["Older change", "Newer change"]


def test_saved_filters_survive_login(client, user, change):
    client.get("/", {"q": "VLAN"})
    client.post("/accounts/login/", {"username": "alice", "password": "correct-horse-battery"})
    assert "q=VLAN" in client.get("/")["Location"]


# -- briefs ---------------------------------------------------------------------------


def test_brief_status_tab_and_filters_persist(browser, homelab):
    browser.get("/briefs/", {"status": "queued", "priority": "high", "sort": "priority"})
    location = browser.get("/briefs/")["Location"]
    assert "status=queued" in location and "priority=high" in location and "sort=priority" in location


def test_all_pill_clears_saved_status(browser, homelab):
    browser.get("/briefs/", {"status": "queued"})
    body = browser.get("/briefs/", {"status": "queued"}).content.decode()
    assert 'href="?status="' in body
    browser.get("/briefs/", {"status": ""})
    assert browser.get("/briefs/").status_code == 200


def test_brief_reset(browser, homelab):
    browser.get("/briefs/", {"q": "proxmox"})
    assert browser.get("/briefs/", {"reset": "1"})["Location"] == "/briefs/"
    assert browser.get("/briefs/").status_code == 200


@pytest.mark.parametrize(
    "sort,expected",
    [
        ("title", ["Alpha", "Bravo", "Charlie"]),
        ("priority", ["Charlie", "Alpha", "Bravo"]),
        ("newest", ["Charlie", "Bravo", "Alpha"]),
        ("", ["Charlie", "Bravo", "Alpha"]),
        ("oldest", ["Alpha", "Bravo", "Charlie"]),
    ],
)
def test_brief_sorts(browser, homelab, sort, expected):
    Brief.objects.create(project=homelab, title="Alpha", priority="medium")
    Brief.objects.create(project=homelab, title="Bravo", priority="low")
    Brief.objects.create(project=homelab, title="Charlie", priority="urgent")
    response = browser.get("/briefs/", {"sort": sort})
    assert [t for _i, t in _titles(response, expected)] == expected


def test_brief_oldest_sort_persists(browser, homelab):
    browser.get("/briefs/", {"sort": "oldest"})
    assert "sort=oldest" in browser.get("/briefs/")["Location"]


def test_brief_sort_priority_with_search_distinct(browser, homelab):
    brief = Brief.objects.create(project=homelab, title="Tune ZFS", priority="high")
    brief.notes.create(body="zfs arc size")
    brief.notes.create(body="zfs again")
    response = browser.get("/briefs/", {"sort": "priority", "q": "zfs"})
    assert response.content.decode().count("Tune ZFS") == 1


def test_unknown_sort_falls_back(browser, homelab):
    assert browser.get("/briefs/", {"sort": "bogus"}).status_code == 200
    assert browser.get("/", {"sort": "bogus"}).status_code == 200
