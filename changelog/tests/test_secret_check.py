import logging

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from changelog.models import PromptVersion
from changelog.services.prompts import create_prompt
from changelog.services.secret_check import SecretDetected, ensure_clean, find_secrets


def _secret(prefix, body):
    return prefix + body


def _payload(kind):
    """Build a fake credential at runtime so this file never contains one."""
    mixed = "Ab" + "12" * 4
    builders = {
        "assignment": _secret("password=", mixed),
        "quoted": _secret('DB_PASSWORD="', mixed) + '"',
        "github": _secret("gh" + "p_", "A1b2" * 9),
        "aws": _secret("AKIA", "0A1B" * 4),
        "stripe": _secret("sk_" + "live_", "a1B2" * 5),
        "lablog": _secret("llg_", "a1" * 12),
        "bearer": _secret("Authorization: Bearer ", "aA1." * 8),
        "url": _secret("postgres://app:", mixed) + "@db.internal/lab",
        "flag": _secret("--password ", mixed),
        "keyblock": "-----BEGIN PRIVATE KEY-----\n" + ("Ab12" * 12) + "\n-----END PRIVATE KEY-----",
        "long": "Qm7" + "xL2" + "pV9" + "nB4" + "kR8" + "wH3" + "cY6" + "tJ1" + "fD5" + "sA0" + "uE",
    }
    return builders[kind]


FALSE_POSITIVES = [
    "parsing username=/password=/domain= in the worker only",
    "mount options include credentials=/root/backups/pbs-auth",
    '"credential_types": "credential_kinds"',
    "backups/legacy_hosts_tables_2026-11-19.json",
    "password=",
    "password=TEST-FAKE-VALUE",
    "token: <redacted>",
    "REDIS_PASSWORD=",
    "export PBS_PASSWORD=$PBS_PASSWORD",
    "api_key = os.environ['GOTIFY_TOKEN']",
    "secret_key = settings.SECRET_KEY",
    "redis://:***@redis.example:6379/0",
    "Authorization: Bearer <token>",
    "commit 0123456789abcdef0123456789abcdef01234567 landed",
    "Keep token and password out of git",
]


@pytest.mark.parametrize("line", FALSE_POSITIVES)
def test_ordinary_lines_are_not_secrets(line):
    assert find_secrets(line) == []


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("assignment", "secret assignment with a literal value"),
        ("quoted", "secret assignment with a literal value"),
        ("github", "github token"),
        ("aws", "aws access key id"),
        ("stripe", "stripe key"),
        ("lablog", "lablog api token"),
        ("bearer", "bearer token"),
        ("url", "password inside a URL"),
        ("flag", "secret passed as a command-line flag"),
        ("keyblock", "private key block"),
        ("long", "long high-entropy string"),
    ],
)
def test_generated_secrets_are_flagged_without_echoing_the_value(kind, expected, caplog):
    text = _payload(kind)
    marker = text.split("\n")[1] if kind == "keyblock" else text
    caplog.set_level(logging.DEBUG)
    found = find_secrets("intro\n" + text)
    assert [(item.line, item.kind) for item in found] == [(2, expected)]
    with pytest.raises(SecretDetected) as caught:
        ensure_clean(text="intro\n" + text)
    message = str(caught.value)
    assert "Line 2 of text" in message and expected in message
    assert marker not in message and marker not in repr(caught.value) and marker not in caplog.text
    assert all(marker not in str(arg) for arg in caught.value.args)


def test_header_alone_is_not_a_private_key():
    assert find_secrets("never commit -----BEGIN PRIVATE KEY----- blocks") == []


def test_long_prose_is_clean():
    paragraph = "The operator checked the host, wrote the change, and left the usual notes about the path.\n"
    document = paragraph * 2500 + "```\nprint('hello from the fence')\n```\n"
    assert len(document) > 100_000
    assert find_secrets(document) == []


def test_admin_clean_rejects_a_secret_without_repeating_it(homelab, brief):
    prompt = create_prompt(brief, title="Ship it", text="Plain instructions.")
    secret = _payload("assignment")
    version = PromptVersion(
        prompt=prompt,
        number=2,
        text=secret,
        text_sha256="0" * 64,
        author="Mark",
        status=PromptVersion.Status.DRAFT,
        status_updated_at=timezone.now(),
    )
    with pytest.raises(ValidationError) as caught:
        version.full_clean()
    assert secret not in str(caught.value)
