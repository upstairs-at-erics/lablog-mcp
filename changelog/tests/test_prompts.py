from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from changelog.models import Brief, ChangeEntry, Prompt, PromptVersion
from changelog.services.filters import filter_briefs, filter_prompts
from changelog.services.lookups import (
    LOG_SPACE_REF_RE,
    LookupFailed,
    parse_brief_ref,
    parse_change_ref,
    parse_milestone_ref,
    parse_project_ref,
    parse_prompt_ref,
    resolve_prompt,
    resolve_prompt_version,
)
from changelog.services.prompts import PromptError, add_version, create_prompt, set_status, summary
from changelog.templatetags.lablog import ref_badge


@pytest.mark.parametrize(
    "value,expected",
    [
        ("I-1", (1, None)),
        ("i1", (1, None)),
        ("I-1 v3", (1, 3)),
        ("I-1v3", (1, 3)),
        ("I-1.3", (1, 3)),
        ("I-1@3", (1, 3)),
        ("I-1/3", (1, 3)),
        ("i-7", (7, None)),
    ],
)
def test_parse_prompt_ref_accepts_the_instruction_forms(value, expected):
    assert parse_prompt_ref(value) == expected


@pytest.mark.parametrize("value", ["B-1", "P-1", "C-1", "M-1", "L-1", "PR-1", "1", "#1"])
def test_parse_prompt_ref_rejects_other_refs(value):
    assert parse_prompt_ref(value) is None


@pytest.mark.parametrize("value", ["I-1", "i1", "I-1 v3", "I-1v3", "I-1.3", "I-1@3", "I-1/3", "i-7"])
def test_other_ref_parsers_ignore_instruction_refs(value):
    assert parse_project_ref(value) is None
    assert parse_brief_ref(value) is None
    assert parse_change_ref(value) is None
    assert parse_milestone_ref(value) is None
    assert LOG_SPACE_REF_RE.match(value) is None


def test_refs_and_badges(brief):
    assert Prompt().ref == "" and PromptVersion().ref == ""
    prompt = create_prompt(brief, title="First", text="Do the thing.")
    version = prompt.versions.get()
    assert prompt.ref == f"I-{prompt.pk}"
    assert version.ref == f"I-{prompt.pk} v1"
    add_version(prompt, text="Do the thing, carefully.")
    add_version(prompt, text="Do the thing, carefully, twice.")
    third = prompt.versions.get(number=3)
    assert third.ref == f"{prompt.ref} v3"
    assert "text-danger" in str(ref_badge(prompt)) and prompt.ref in str(ref_badge(prompt))
    assert third.ref in str(ref_badge(third))


def test_deleted_prompt_pk_is_not_reused(brief):
    first = create_prompt(brief, title="One", text="alpha")
    second = create_prompt(brief, title="Two", text="beta")
    second_pk = second.pk
    second.delete()
    third = create_prompt(brief, title="Three", text="gamma")
    assert third.pk > second_pk > first.pk


def test_resolve_prompt_and_version(brief):
    prompt = create_prompt(brief, title="First", text="alpha")
    add_version(prompt, text="beta")
    add_version(prompt, text="gamma")
    assert resolve_prompt(f"I-{prompt.pk}").pk == prompt.pk
    assert resolve_prompt(prompt.pk).pk == prompt.pk
    assert resolve_prompt_version(f"I-{prompt.pk} v2").number == 2
    assert resolve_prompt_version(f"I-{prompt.pk}.2").number == 2
    assert resolve_prompt_version(f"I-{prompt.pk}", "latest").number == 3
    assert resolve_prompt_version(prompt.pk).number == 3
    with pytest.raises(LookupFailed, match="Unknown prompt 'nope'"):
        resolve_prompt("nope")
    with pytest.raises(LookupFailed, match=rf"Prompt {prompt.ref} has no version 9 \(latest is 3\)"):
        resolve_prompt_version(f"{prompt.ref} v9")


def test_prompt_search_matches_refs(brief):
    prompt = create_prompt(brief, title="Ship the panel", text="alpha", target="lablog")
    add_version(prompt, text="beta")
    assert list(filter_prompts({"q": prompt.ref})) == [prompt]
    assert list(filter_prompts({"q": f"{prompt.ref} v2"})) == [prompt]
    assert list(filter_briefs({"q": f"{prompt.ref} v2"})) == [brief]
    assert list(filter_briefs({"q": "Ship the panel"})) == [brief]


def test_versions_are_numbered_per_prompt_and_immutable(brief, homelab):
    prompt = create_prompt(brief, title="One", text="a\r\nb")
    other = Brief.objects.create(project=homelab, title="Else", slug="else-brief")
    second_prompt = create_prompt(other, title="Two", text="other")
    version = prompt.versions.get()
    assert version.number == 1 and second_prompt.versions.get().number == 1
    assert version.text == "a\nb"
    assert version.text_sha256 == __import__("hashlib").sha256(b"a\nb").hexdigest()
    add_version(prompt, text="second")
    add_version(prompt, text="third")
    assert list(prompt.versions.values_list("number", flat=True)) == [1, 2, 3]
    with pytest.raises(PromptError, match="identical to the latest version"):
        add_version(prompt, text="third")
    version.text = "changed"
    with pytest.raises(ValidationError):
        version.save()
    version.refresh_from_db()
    version.number = 9
    with pytest.raises(ValidationError):
        version.save()
    version.refresh_from_db()
    version.text_sha256 = "f" * 64
    with pytest.raises(ValidationError):
        version.save()
    version.refresh_from_db()
    version.created_at = timezone.now() - timedelta(days=1)
    with pytest.raises(ValidationError):
        version.save()


def test_text_limits(brief, settings):
    with pytest.raises(PromptError, match="NUL"):
        create_prompt(brief, title="T", text="bad\x00text")
    with pytest.raises(PromptError, match="required"):
        create_prompt(brief, title="T", text="  \n")
    settings.LABLOG_PROMPT_MAX_CHARS = 8
    with pytest.raises(PromptError, match="too long"):
        create_prompt(brief, title="T", text="123456789")
    settings.LABLOG_PROMPT_MAX_CHARS = 262144
    body = "word " * 20_001
    prompt = create_prompt(brief, title="Big", text=body)
    assert prompt.versions.get().text == body
    assert len(body) > 100_000


def test_status_and_applied_rules(brief):
    prompt = create_prompt(brief, title="Work", text="v1")
    v1 = prompt.versions.get()
    assert v1.status == "draft" and summary(prompt)["status"] == "draft"
    v1 = set_status(v1, "sent")
    assert v1.sent_at is not None
    v2 = add_version(prompt, text="v2")
    v3 = add_version(prompt, text="v3")
    v4 = add_version(prompt, text="v4")
    set_status(v1, "applied", applied_by="Ada")
    v1.refresh_from_db()
    applied_at = v1.applied_at
    assert v1.applied_by == "Ada" and v1.status == "applied"
    set_status(v3, "applied", result_summary="shipped")
    v1.refresh_from_db()
    v2.refresh_from_db()
    v3.refresh_from_db()
    v4.refresh_from_db()
    assert v1.status == "applied" and v1.applied_at == applied_at
    assert v2.status == "superseded" and v3.status == "applied" and v4.status == "draft"
    again = v3.applied_at
    set_status(v3, "applied", result_summary="shipped")
    v3.refresh_from_db()
    assert v3.applied_at == again
    with pytest.raises(PromptError, match="applied versions keep their status"):
        set_status(v3, "draft")
    with pytest.raises(PromptError, match="applied versions keep their status"):
        set_status(v3, "sent")
    with pytest.raises(PromptError, match="applied versions keep their status"):
        set_status(v3, "superseded")
    v3.refresh_from_db()
    assert v3.status == "applied"
    set_status(v2, "applied")
    v2.refresh_from_db()
    assert v2.status == "applied"
    set_status(v4, result_summary="early note")
    v4.refresh_from_db()
    assert v4.status == "draft" and v4.result_summary == "early note"
    set_status(v4, result_summary="")
    v4.refresh_from_db()
    assert v4.result_summary == ""
    facts = summary(prompt)
    assert facts["version_count"] == 4 and facts["latest_version"] == 4
    assert facts["applied_version"] == 3
    assert "v1" not in str(facts)


def test_linked_changes(brief, homelab, shakedown):
    prompt = create_prompt(brief, title="Work", text="v1")
    version = prompt.versions.get()
    other = Brief.objects.create(project=homelab, title="Other", slug="other-prompt-brief")
    wrong_brief = ChangeEntry.objects.create(project=homelab, title="Wrong brief", brief=other)
    with pytest.raises(PromptError, match="different brief"):
        set_status(version, "applied", changes=[wrong_brief.ref])
    version.refresh_from_db()
    wrong_brief.refresh_from_db()
    assert version.status == "draft" and wrong_brief.prompt_version_id is None
    wrong_project = ChangeEntry.objects.create(project=shakedown, title="Wrong project")
    with pytest.raises(PromptError, match="belongs to"):
        set_status(version, "applied", changes=[wrong_project.ref])
    version.refresh_from_db()
    assert version.status == "draft"
    linked = ChangeEntry.objects.create(project=homelab, title="From the prompt", brief=brief)
    bare = ChangeEntry.objects.create(project=homelab, title="No brief yet")
    set_status(version, "applied", changes=[linked.ref, bare.ref], result_summary="done")
    linked.refresh_from_db()
    bare.refresh_from_db()
    assert linked.prompt_version_id == version.pk and bare.prompt_version_id == version.pk
    assert bare.brief_id == brief.pk
    with pytest.raises(ValidationError, match="different brief"):
        ChangeEntry.objects.create(project=homelab, title="Mismatch", brief=other, prompt_version=version)
    prompt_id = prompt.pk
    prompt.delete()
    linked.refresh_from_db()
    assert linked.pk and linked.prompt_version_id is None and not Prompt.objects.filter(pk=prompt_id).exists()
    again = create_prompt(brief, title="Again", text="fresh")
    kept = ChangeEntry.objects.create(project=homelab, title="Kept", brief=brief, prompt_version=again.versions.get())
    brief.delete()
    kept.refresh_from_db()
    assert kept.brief_id is None and kept.prompt_version_id is None and ChangeEntry.objects.filter(pk=kept.pk).exists()


def _body(response):
    return response.content.decode()


def test_brief_page_lists_prompts_without_inlining_the_text(auth_client, brief):
    prompt = create_prompt(brief, title="Ship the panel", text="Do the thing.\nSecond line.", target="lablog", target_path="changelog/")
    version = prompt.versions.get()
    set_status(version, "applied")
    page = _body(auth_client.get(brief.get_absolute_url()))
    assert prompt.ref in page and "Ship the panel" in page
    assert "text-bg-success" in page and f"Applied v1" in page
    assert f"/prompts/?applied=true&amp;brief={brief.ref}" in page or f"/prompts/?applied=true&brief={brief.ref}" in page
    assert f'id="prompt-text-{prompt.ref}"' in page
    assert f'data-copy-target="#prompt-text-{prompt.ref}"' in page
    assert 'data-copy-text="Do the thing.' not in page
    assert 'class="prompt-text' in page and "Do the thing." not in page.split("<pre", 1)[1].split("</pre>", 1)[0]
    assert '<h3 class="h6 fw-bold text-white mb-0">Do the thing.</h3>' in page
    assert f'data-prompt-key="{prompt.ref}"' in page
    assert f'class="collapse" id="prompt-body-{prompt.ref}"' in page
    assert f'data-open-key="lablog_prompt_open_{prompt.ref}"' in page
    assert "lablog_prompt_view_" in page and "lablog_prompt_text_view" not in page
    assert 'value="raw" checked' in page and "collapse-pin" in page and "Show text" not in page
    assert f'id="prompt-edit-{prompt.ref}"' in page and "Edit raw" in page and ">Cancel</button>" in page and "Save</button>" in page
    assert "prompts and their versions" in page
    assert 'bi-file-earmark-code' in page


def test_prompt_raw_modal_saves_a_new_version(auth_client, client, brief):
    prompt = create_prompt(brief, title="Ship", text="alpha", author="Ada")
    anon = _body(client.get(brief.get_absolute_url()))
    assert f'id="prompt-edit-{prompt.ref}"' not in anon
    saved = auth_client.post(
        f"/prompts/{prompt.ref}/versions/new/",
        {"text": "rewritten", "author": "Ada", "status": "draft", "change_summary": ""},
        HTTP_X_PROMPT_MODAL="1",
    )
    assert saved.status_code == 200 and saved.json()["ok"] is True
    assert saved.json()["url"].endswith(f"/prompts/{prompt.ref}/v/2/")
    assert prompt.versions.count() == 2 and prompt.versions.order_by("-number").first().text == "rewritten"
    same = auth_client.post(
        f"/prompts/{prompt.ref}/versions/new/",
        {"text": "rewritten", "author": "Ada", "status": "draft", "change_summary": ""},
        HTTP_X_PROMPT_MODAL="1",
    )
    assert same.status_code == 400 and "identical" in same.json()["error"]
    assert prompt.versions.count() == 2


def test_prompt_pages_are_open_and_writes_need_login(client, auth_client, brief):
    prompt = create_prompt(brief, title="Ship", text="alpha")
    version = prompt.versions.get()
    add_version(prompt, text="beta <script>alert(1)</script>")
    assert client.get(f"/prompts/{prompt.ref}/").status_code == 200
    assert prompt.title in _body(client.get(brief.get_absolute_url()))
    assert client.get(f"/prompts/i{prompt.pk}/")["Location"].endswith(f"/prompts/{prompt.ref}/")
    dotted = client.get(f"/prompts/{prompt.ref}.{version.number}/")
    assert dotted["Location"].endswith(f"/prompts/{prompt.ref}/v/{version.number}/")
    assert client.get(f"/prompts/{prompt.ref}/v/2/").status_code == 200
    raw = client.get(f"/prompts/{prompt.ref}/raw/")
    assert raw["Content-Type"].startswith("text/plain") and "charset=utf-8" in raw["Content-Type"]
    assert raw.content.decode() == "beta <script>alert(1)</script>"
    assert raw["X-Prompt-Ref"] == prompt.ref and raw["X-Prompt-Version"] == "2"
    assert raw["X-Prompt-Sha256"] == raw["ETag"].strip('"')
    assert raw["X-Content-Type-Options"] == "nosniff" and raw["Cache-Control"] == "no-cache"
    assert "inline" in raw["Content-Disposition"]
    downloaded = client.get(f"/prompts/{prompt.ref}/v/2/raw/?download=1")
    assert f'filename="{prompt.ref}-v2.md"' in downloaded["Content-Disposition"] and "attachment" in downloaded["Content-Disposition"]
    for path in ("/prompts/new/", f"/prompts/{prompt.ref}/edit/", f"/prompts/{prompt.ref}/versions/new/"):
        assert client.get(path).status_code == 302 and "/login/" in client.get(path)["Location"]
    assert client.post(f"/prompts/{prompt.ref}/delete/").status_code == 302
    assert "/login/" in client.post(f"/prompts/{prompt.ref}/v/2/status/")["Location"]
    saved = auth_client.post(
        f"/prompts/new/?brief={brief.slug}",
        {"brief": brief.slug, "title": "Second", "text": "body", "author": "Mark", "status": "draft", "target": "", "target_path": "", "change_summary": "", "source": ""},
    )
    assert saved.status_code == 302 and "/prompts/I-" in saved["Location"]


def test_rendered_is_sanitised_and_cached(client, brief, monkeypatch):
    prompt = create_prompt(brief, title="Render", text="Hello\n\n<script>alert(1)</script>")
    version = prompt.versions.get()
    from changelog.services.markdown_render import render_markdown
    import changelog.prompt_views as views

    calls = {"n": 0}
    real = render_markdown

    def counted(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(views, "render_markdown", counted)
    first = client.get(f"/prompts/{prompt.ref}/v/{version.number}/rendered/")
    second = client.get(f"/prompts/{prompt.ref}/v/{version.number}/rendered/")
    assert "<script" not in first.content.decode().lower()
    assert first.content == second.content and calls["n"] == 1


def test_diff_escapes_html_and_falls_back_when_huge(client, brief):
    prompt = create_prompt(brief, title="Diff", text="alpha")
    add_version(prompt, text="beta <script>alert(1)</script>")
    page = _body(client.get(f"/prompts/{prompt.ref}/diff/?from=1&to=2"))
    assert "1 added" in page and "1 removed" in page
    assert "<script>alert" not in page and "&lt;script&gt;" in page
    huge = "\n".join(f"row {i}" for i in range(6001))
    prompt = create_prompt(brief, title="Huge", text=huge)
    add_version(prompt, text=huge + "\nextra")
    page = _body(client.get(f"/prompts/{prompt.ref}/diff/"))
    assert "over 6000 lines" in page and "format=text" in page
    assert "row 6000" not in page
    plain = client.get(f"/prompts/{prompt.ref}/diff/?format=text")
    assert plain["Content-Type"].startswith("text/plain") and "extra" in plain.content.decode()


def test_prompt_list_filters_and_live_key(client, brief, homelab):
    prompt = create_prompt(brief, title="Ship the panel", text="alpha", target="lablog")
    set_status(prompt.versions.get(), "applied")
    other = Brief.objects.create(project=homelab, title="Other", slug="other-list-brief")
    create_prompt(other, title="Draft only", text="beta", target="pbs")
    page = _body(client.get("/prompts/", {"q": prompt.ref}))
    assert prompt.title in page and "Draft only" not in page
    assert 'data-keys="prompts"' in page
    applied = _body(client.get("/prompts/", {"applied": "true"}))
    assert "Ship the panel" in applied and "Draft only" not in applied
    drafts = _body(client.get("/prompts/", {"status": "draft"}))
    assert "Draft only" in drafts and "Ship the panel" not in drafts
    assert "Ship the panel" in _body(client.get("/prompts/", {"target": "lablog"}))
    assert "Ship the panel" in _body(client.get("/prompts/", {"brief": brief.ref}))
    assert brief.title in _body(client.get("/briefs/", {"q": prompt.ref}))


def test_change_form_prefills_the_prompt_version(auth_client, brief, homelab):
    prompt = create_prompt(brief, title="Ship", text="alpha")
    version = prompt.versions.get()
    page = _body(auth_client.get(f"/changes/new/?brief={brief.slug}&prompt_version={prompt.ref}v{version.number}"))
    assert "Prompt version" in page and f"{version.ref} · {prompt.title} ({brief.ref})" in page
    selected = f'value="{version.pk}" selected'
    assert selected in page
    entry = ChangeEntry.objects.create(project=homelab, title="Done", brief=brief, prompt_version=version)
    detail = _body(auth_client.get(entry.get_absolute_url()))
    assert "Linked prompt" in detail
    assert f"/prompts/{prompt.ref}/v/{version.number}/" in detail


def test_version_ref_with_a_space_redirects(client, brief):
    from urllib.parse import quote

    prompt = create_prompt(brief, title="Ship", text="alpha")
    version = prompt.versions.get()
    target = f"/prompts/{quote(prompt.ref + ' v' + str(version.number))}/"
    assert client.get(target)["Location"].endswith(f"/prompts/{prompt.ref}/v/{version.number}/")


def test_change_form_rejects_a_prompt_from_another_brief_or_project(auth_client, brief, homelab, shakedown):
    prompt = create_prompt(brief, title="Ship", text="alpha")
    version = prompt.versions.get()
    other = Brief.objects.create(project=homelab, title="Other", slug="other-change-brief")
    fields = {
        "project": homelab.pk, "title": "Wrong brief", "description": "", "entry_date": "2026-12-06",
        "brief": other.pk, "prompt_version": version.pk, "category": "", "host": "", "guest": "",
        "service": "", "source": "", "rollback_path": "",
    }
    page = _body(auth_client.post("/changes/new/", fields))
    assert "different brief" in page and ChangeEntry.objects.filter(title="Wrong brief").count() == 0
    fields["project"] = shakedown.pk
    fields["brief"] = ""
    fields["title"] = "Wrong project"
    page = _body(auth_client.post("/changes/new/", fields))
    assert "belongs to" in page and not ChangeEntry.objects.filter(title="Wrong project").exists()
