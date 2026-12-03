import hashlib
import re

import pytest
from django.core.management import call_command
from django.urls import reverse

from changelog.models import ApiToken
from changelog.services.tokens import authenticate_raw, create_token, rotate_token
from changelog.tests.conftest import BearerClient


def test_token_format_and_only_hash_stored(db):
    token, raw = create_token("ops-bot")
    assert re.fullmatch(r"llg_[A-Za-z0-9_\-]{43}", raw)
    assert token.prefix == raw[:8] and token.prefix.startswith("llg_")
    assert token.token_hash == hashlib.sha256(raw.encode()).hexdigest()
    stored = ApiToken.objects.filter(pk=token.pk).values()[0]
    assert raw not in [str(v) for v in stored.values()]


def test_tokens_are_unique(db):
    raws = {create_token(f"t{i}")[1] for i in range(5)}
    assert len(raws) == 5


def test_authenticate_updates_last_used(db):
    token, raw = create_token("Cursor")
    assert token.last_used_at is None
    found = authenticate_raw(raw, "100.64.0.7")
    token.refresh_from_db()
    assert found.pk == token.pk
    assert token.last_used_at is not None and token.last_used_ip == "100.64.0.7"


def test_authenticate_rejects_wrong_and_revoked(db):
    token, raw = create_token("bot")
    assert authenticate_raw(raw + "x") is None
    assert authenticate_raw("") is None
    token.is_active = False
    token.save()
    assert authenticate_raw(raw) is None


def test_rotate_invalidates_old_secret(db):
    token, old = create_token("bot")
    new = rotate_token(token)
    assert new != old
    assert authenticate_raw(old) is None
    assert authenticate_raw(new).pk == token.pk


def test_api_request_tracks_last_used_ip(db):
    token, raw = create_token("bot")
    BearerClient(raw).client.get("/api/v1/projects/", HTTP_AUTHORIZATION=f"Bearer {raw}", REMOTE_ADDR="100.100.1.2")
    token.refresh_from_db()
    assert token.last_used_ip == "100.100.1.2"


def test_web_create_shows_token_once(auth_client):
    response = auth_client.post(reverse("token_list"), {"name": "ops-bot", "can_read": "on", "allow_mcp": "on"})
    assert response.status_code == 302
    page = auth_client.get(reverse("token_list"))
    raw = page.context["revealed"]["raw"]
    token = ApiToken.objects.get(name="ops-bot")
    assert token.can_read and not token.can_write and token.allow_mcp
    assert token.token_hash == hashlib.sha256(raw.encode()).hexdigest()
    assert raw in page.content.decode() and "will not be shown again" in page.content.decode()
    again = auth_client.get(reverse("token_list"))
    assert again.context["revealed"] is None and raw not in again.content.decode()
    assert "no-cache" in page["Cache-Control"] or "no-store" in page["Cache-Control"]


def test_web_list_shows_prefix_scopes_and_status(auth_client):
    token, _raw = create_token("ops-bot", can_write=False)
    body = auth_client.get(reverse("token_list")).content.decode()
    assert f"{token.prefix}…" in body and "ops-bot" in body and "Active" in body
    assert "/api/v1/" in body and "/mcp" in body and "Authorization: Bearer &lt;token&gt;" in body


def test_web_rotate_toggle_delete(auth_client):
    token, old = create_token("bot")
    auth_client.post(reverse("token_rotate", args=[token.pk]))
    new = auth_client.get(reverse("token_list")).context["revealed"]["raw"]
    assert authenticate_raw(old) is None and authenticate_raw(new)
    auth_client.post(reverse("token_toggle", args=[token.pk]))
    token.refresh_from_db()
    assert not token.is_active
    assert "Revoked" in auth_client.get(reverse("token_list")).content.decode()
    auth_client.post(reverse("token_toggle", args=[token.pk]))
    token.refresh_from_db()
    assert token.is_active
    auth_client.post(reverse("token_delete", args=[token.pk]))
    assert not ApiToken.objects.filter(pk=token.pk).exists()


def test_token_actions_need_login(client, db):
    token, _raw = create_token("bot")
    for name in ("token_rotate", "token_toggle", "token_delete"):
        response = client.post(reverse(name, args=[token.pk]))
        assert response.status_code == 302 and response.url.startswith(reverse("login"))
    token.refresh_from_db()
    assert token.is_active


@pytest.mark.parametrize(
    "args,read,write,mcp",
    [([], True, True, True), (["--read-only"], True, False, True), (["--no-mcp"], True, True, False), (["--read-only", "--no-mcp"], True, False, False)],
)
def test_create_api_token_command(db, capsys, args, read, write, mcp):
    call_command("create_api_token", "CLI bot", *args)
    raw = capsys.readouterr().out.strip()
    token = ApiToken.objects.get(name="CLI bot")
    assert (token.can_read, token.can_write, token.allow_mcp) == (read, write, mcp)
    assert authenticate_raw(raw).pk == token.pk
