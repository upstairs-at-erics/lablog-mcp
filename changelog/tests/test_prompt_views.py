"""Web cases for prompts that test_prompts.py does not already assert.

Anonymous reads, redirects, raw, rendered, diff, the brief card, list filters
and the change form are covered there. These checks are the write routes.
"""

from changelog.models import Prompt, PromptVersion
from changelog.services.prompts import add_version, create_prompt


def _redirects_to_login(response):
    assert response.status_code == 302
    assert "/login/" in response["Location"]


def test_anonymous_writes_redirect_to_login_and_change_nothing(client, brief):
    prompt = create_prompt(brief, title="Ship", text="alpha", target="lablog")
    version = prompt.versions.get()
    posts = [
        ("/prompts/new/", {"brief": brief.slug, "title": "Nope", "text": "body", "author": "Mark", "status": "draft", "target": "", "target_path": "", "change_summary": "", "source": ""}),
        (f"/prompts/{prompt.ref}/edit/", {"title": "Renamed", "target": "elsewhere", "target_path": "x/"}),
        (f"/prompts/{prompt.ref}/versions/new/", {"text": "beta", "change_summary": "", "author": "Mark", "status": "sent"}),
        (f"/prompts/{prompt.ref}/delete/", {}),
        (f"/prompts/{prompt.ref}/v/{version.number}/status/", {"status": "applied", "result_summary": "done", "applied_by": "Mark", "applied_at": "", "changes": ""}),
    ]
    for path, data in posts:
        _redirects_to_login(client.post(path, data))
    for path in (f"/prompts/{prompt.ref}/delete/", f"/prompts/{prompt.ref}/v/{version.number}/status/"):
        _redirects_to_login(client.get(path))
    prompt.refresh_from_db()
    version.refresh_from_db()
    assert Prompt.objects.count() == 1
    assert prompt.title == "Ship" and prompt.target == "lablog"
    assert PromptVersion.objects.count() == 1
    assert version.status == "draft" and version.result_summary == ""


def test_brief_page_refreshes_status_and_linked_changes(client, brief):
    from changelog.models import ChangeEntry
    from changelog.services.prompts import set_status

    prompt = create_prompt(brief, title="Ship", text="alpha")
    version = prompt.versions.get()
    page = _body(client.get(brief.get_absolute_url()))
    assert 'data-keys="briefs,changes"' in page
    assert 'id="brief-status"' in page and 'id="brief-changes"' in page and 'id="brief-prompt-cards"' in page
    assert page.count("data-live-part") >= 3
    detail = _body(client.get(f"/prompts/{prompt.ref}/"))
    assert 'data-keys="prompts,changes"' in detail and 'id="prompt-versions"' in detail
    before = client.get("/live/stamp/", {"keys": "briefs,changes"}).json()["stamp"]
    ChangeEntry.objects.create(project=brief.project, title="From a bot", brief=brief)
    linked = client.get("/live/stamp/", {"keys": "briefs,changes"}).json()["stamp"]
    assert linked != before
    set_status(version, "sent")
    assert client.get("/live/stamp/", {"keys": "briefs,changes"}).json()["stamp"] != linked


def _body(response):
    return response.content.decode()


def test_prompt_cards_show_an_autosaving_status_dropdown(auth_client, client, brief):
    prompt = create_prompt(brief, title="Ship", text="alpha")
    older = prompt.versions.get()
    newer = add_version(prompt, text="beta")
    for page in (_body(auth_client.get(brief.get_absolute_url())), _body(auth_client.get(f"/prompts/{prompt.ref}/"))):
        assert page.index("data-prompt-status ") < page.index(f'id="prompt-raw-{prompt.ref}"')
        assert 'class="form-select form-select-sm prompt-status prompt-status-draft"' in page
        assert 'value="draft" selected' in page
        assert f'data-status-url="/prompts/{prompt.ref}/v/{newer.number}/status/"' in page
    for page in (_body(client.get(brief.get_absolute_url())), _body(client.get(f"/prompts/{prompt.ref}/"))):
        assert "data-prompt-status " not in page and ">Draft</span>" in page

    plain = auth_client.post(
        f"/prompts/{prompt.ref}/v/{older.number}/status/",
        {"status": "sent", "result_summary": "noted", "applied_by": "Ada", "changes": ""},
    )
    assert plain.status_code == 302 and plain["Location"].endswith(f"/prompts/{prompt.ref}/v/{older.number}/")
    older.refresh_from_db()
    assert older.status == "sent" and older.result_summary == "noted"

    url = f"/prompts/{prompt.ref}/v/{newer.number}/status/"
    headers = {"HTTP_ACCEPT": "application/json", "HTTP_X_REQUESTED_WITH": "fetch"}
    sent = auth_client.post(url, {"status": "sent"}, **headers)
    assert sent.status_code == 200
    payload = sent.json()
    assert payload == {"ok": True, "status": "sent", "status_label": "Sent to Cursor", "applied_version": None, "applied_at": None}
    applied = auth_client.post(url, {"status": "applied"}, **headers)
    body = applied.json()
    assert applied.status_code == 200 and body["ok"] is True and body["status"] == "applied"
    assert body["status_label"] == "Applied" and body["applied_version"] == newer.number and body["applied_at"]
    assert "text" not in body
    newer.refresh_from_db()
    older.refresh_from_db()
    assert newer.applied_at is not None and newer.applied_by == "operator" and older.status == "superseded"
    bad = auth_client.post(url, {"status": "nope"}, **headers)
    assert bad.status_code == 400 and bad.json()["ok"] is False
    refused = client.post(url, {"status": "sent"}, **headers)
    _redirects_to_login(refused)
    newer.refresh_from_db()
    assert newer.status == "applied"
