import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from changelog.models import Prompt
from changelog.services.prompts import add_version, create_prompt
from changelog.tests.conftest import BearerClient


def _secret():
    return "password=" + "Ab12" * 3


def test_prompt_api_creates_lists_and_hides_text_until_asked(api, brief, homelab):
    created = api.post("/api/v1/prompts/", {
        "brief": brief.ref, "title": "Ship", "text": "alpha\r\nbeta", "target": "lablog", "author": "Mark",
    })
    assert created.status_code == 201, created.content
    body = created.json()
    assert body["version"]["number"] == 1 and "text" not in body["version"]
    assert body["raw_url"].endswith(f"/prompts/{body['ref']}/v/1/raw/")
    assert body["version"]["sha256"]
    listed = api.get("/api/v1/prompts/").json()["results"]
    assert "text" not in listed[0]
    ref = body["ref"]
    detail = api.get(f"/api/v1/prompts/{ref}/", {"include_text": "false"}).json()
    assert "text" not in detail["version"]
    full = api.get(f"/api/v1/prompts/{ref}/", {"version": 1}).json()
    assert full["version"]["text"] == "alpha\nbeta"
    assert api.get("/api/v1/prompts/", {"q": ref, "status": "draft", "applied": "false", "target": "lablog", "brief": brief.ref, "project": homelab.ref}).json()["count"] == 1


def test_prompt_api_versions_are_immutable_and_raw_needs_a_token(api, client, brief, make_token):
    prompt = create_prompt(brief, title="Ship", text="alpha")
    ref = prompt.ref
    added = api.post(f"/api/v1/prompts/{ref}/versions/", {"text": "beta", "change_summary": "second", "author": "Mark"})
    assert added.status_code == 201 and added.json()["number"] == 2 and "text" not in added.json()
    versions = api.get(f"/api/v1/prompts/{ref}/versions/").json()
    assert [row["number"] for row in versions] == [1, 2] and all("text" not in row for row in versions)
    assert "beta" in api.get(f"/api/v1/prompts/{ref}/versions/2/").json()["text"]
    rejected = api.patch(f"/api/v1/prompts/{ref}/versions/2/", {"text": "nope"})
    assert rejected.status_code == 400 and "versions are immutable" in rejected.json()["detail"]
    meta = api.patch(f"/api/v1/prompts/{ref}/", {"title": "Renamed"})
    assert meta.status_code == 200 and meta.json()["title"] == "Renamed"
    assert api.patch(f"/api/v1/prompts/{ref}/", {"text": "nope"}).status_code == 400
    raw = api.get(f"/api/v1/prompts/{ref}/versions/2/raw/")
    assert raw.status_code == 200 and raw["Content-Type"].startswith("text/plain") and raw.content.decode() == "beta"
    assert client.get(f"/api/v1/prompts/{ref}/versions/2/raw/").status_code == 401
    _token, ro = make_token("ro", can_write=False)
    reader = BearerClient(ro)
    assert reader.get(f"/api/v1/prompts/{ref}/").status_code == 200
    assert reader.post(f"/api/v1/prompts/{ref}/versions/", {"text": "gamma"}).status_code == 403
    assert reader.patch(f"/api/v1/prompts/{ref}/", {"title": "no"}).status_code == 403
    assert reader.delete(f"/api/v1/prompts/{ref}/").status_code == 403
    diff = api.get(f"/api/v1/prompts/{ref}/diff/", {"from": 1, "to": 2}).json()
    assert diff["added"] == 1 and diff["removed"] == 1 and "beta" in diff["diff"]
    assert api.delete(f"/api/v1/prompts/{ref}/").status_code == 204
    assert not Prompt.objects.filter(pk=prompt.pk).exists()


def test_prompt_api_rejects_a_secret_without_echoing_it(api, brief, caplog):
    secret = _secret()
    response = api.post("/api/v1/prompts/", {"brief": brief.ref, "title": "Ship", "text": secret})
    assert response.status_code == 400
    body = response.content.decode()
    assert "secret_findings" in body and "looks like a secret" in body
    assert secret not in body and secret not in caplog.text


def test_change_serializer_round_trips_prompt_refs(api, brief, homelab, shakedown):
    prompt = create_prompt(brief, title="Ship", text="alpha")
    add_version(prompt, text="beta")
    version = prompt.versions.get(number=2)
    created = api.post("/api/v1/changes/", {
        "project": homelab.slug, "title": "From the prompt", "description": "done",
        "prompt_version": f"{prompt.ref} v2",
    })
    assert created.status_code == 201, created.content
    body = created.json()
    assert body["prompt_version"] == f"{prompt.ref} v2" and body["prompt_ref"] == prompt.ref
    assert body["brief_ref"] == brief.ref
    dotted = api.patch(f"/api/v1/changes/{body['ref']}/", {"prompt_version": f"{prompt.ref}.1"})
    assert dotted.json()["prompt_version"] == f"{prompt.ref} v1"
    compact = api.patch(f"/api/v1/changes/{body['ref']}/", {"prompt_version": f"{prompt.ref}v2"})
    assert compact.json()["prompt_version"] == f"{prompt.ref} v2"
    assert api.get("/api/v1/changes/", {"prompt": prompt.ref}).json()["count"] == 1
    cleared = api.patch(f"/api/v1/changes/{body['ref']}/", {"prompt_version": ""})
    assert cleared.json()["prompt_version"] is None
    mismatch = api.post("/api/v1/changes/", {
        "project": "shakedown-online", "title": "Nope", "description": "x", "prompt_version": f"{prompt.ref} v1",
    })
    assert mismatch.status_code == 400 and "belongs to" in mismatch.content.decode()


def test_brief_detail_lists_prompts_without_text(api, brief):
    create_prompt(brief, title="Ship", text="alpha secret-looking-but-plain")
    detail = api.get(f"/api/v1/briefs/{brief.ref}/").json()
    assert detail["prompt_count"] == 1
    assert detail["prompts"][0]["title"] == "Ship" and "text" not in detail["prompts"][0]
    assert "alpha secret-looking-but-plain" not in str(detail["prompts"])


def test_add_prompt_command(brief, tmp_path):
    path = tmp_path / "prompt.md"
    path.write_text("hello from the file\n", encoding="utf-8")
    from io import StringIO
    out = StringIO()
    call_command("add_prompt", "--brief", brief.ref, "--title", "Imported", "--file", str(path), stdout=out)
    assert "I-" in out.getvalue() and "/prompts/" in out.getvalue()
    prompt = Prompt.objects.get()
    assert prompt.versions.get().text == "hello from the file\n"
    path.write_text(_secret(), encoding="utf-8")
    with pytest.raises(CommandError) as caught:
        call_command("add_prompt", "--prompt", prompt.ref, "--file", str(path), "--change-summary", "next")
    assert _secret() not in str(caught.value)
