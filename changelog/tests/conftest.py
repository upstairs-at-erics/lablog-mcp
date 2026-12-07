import json

import fakeredis
import pytest
from django.contrib.auth import get_user_model
from fakeredis._commands import Key, command
from fakeredis._socket import FakeSocket
from django.test import Client

from changelog.models import Brief, Category, ChangeEntry, Project
from changelog.services import logs
from changelog.services.tokens import create_token


FAKE_STREAM_BASE_BYTES = 600
FAKE_ENTRY_BYTES = 100


@command(name="MEMORY USAGE", fixed=(Key(missing_return=None),), repeat=(bytes,))
def _fake_memory_usage(self, key, *args):
    """fakeredis has no MEMORY USAGE: a stream costs FAKE_STREAM_BASE_BYTES + FAKE_ENTRY_BYTES per entry."""
    return FAKE_STREAM_BASE_BYTES + FAKE_ENTRY_BYTES * len(key.value)


FakeSocket._fake_memory_usage = _fake_memory_usage


@pytest.fixture(autouse=True)
def no_canonical_host_redirect(settings):
    """Tests use host `testserver`. The live .env sends every other host to MagicDNS."""
    settings.CANONICAL_HOST = ""


@pytest.fixture(autouse=True)
def clear_ingest_cache():
    """The slug and retention caches live for the process; a test must not inherit another's."""
    from changelog.services.ingest_cache import clear

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def fake_redis(settings, monkeypatch):
    """
    Every test gets its own in-memory Redis; nothing ever reaches a live Redis. REDIS_URL
    points at a closed port too, so a code path that skipped get_client() would fail rather than connect.
    """
    client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    settings.REDIS_URL = "redis://127.0.0.1:1/15"
    monkeypatch.setattr(logs, "get_client", lambda: client)
    monkeypatch.setattr(logs, "_last_trim", {})
    return client


# Extra projects the tests use. A fresh install only seeds Homelab.
SAMPLE_PROJECTS = [
    ("Shakedown Online", "shakedown-online", "#10b981"),
    ("Shakedown App", "shakedown-app", "#8b5cf6"),
    ("Active-Lab", "active-lab", "#f59e0b"),
    ("Active-Shelf", "active-shelf", "#06b6d4"),
]


@pytest.fixture(autouse=True)
def sample_projects(db):
    for order, (name, slug, color) in enumerate(SAMPLE_PROJECTS, start=2):
        Project.objects.get_or_create(
            slug=slug, defaults={"name": name, "color": color, "sort_order": order * 10}
        )


@pytest.fixture
def homelab(db):
    return Project.objects.get(slug="homelab")


@pytest.fixture
def shakedown(sample_projects):
    return Project.objects.get(slug="shakedown-online")


@pytest.fixture
def networking(homelab):
    return Category.objects.get(project=homelab, slug="networking")


@pytest.fixture
def user(db):
    return get_user_model().objects.create_user("mark", password="correct-horse-battery")


@pytest.fixture
def auth_client(user):
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def brief(homelab):
    return Brief.objects.create(
        project=homelab, title="Move Pi-hole to its own LXC", description="Because **reasons**.", host="pve1", service="pihole"
    )


@pytest.fixture
def change(homelab, networking):
    return ChangeEntry.objects.create(
        project=homelab, category=networking, title="Moved VLAN 20", description="Re-tagged ports", host="sw1", service="unifi"
    )


@pytest.fixture
def make_token(db):
    def _make(name="tester", **scopes):
        return create_token(name, **scopes)

    return _make


@pytest.fixture
def rw_token(make_token):
    return make_token("full")[1]


@pytest.fixture
def api(rw_token):
    """A client that sends a read/write bearer token on every request."""
    return BearerClient(rw_token)


class BearerClient:
    def __init__(self, raw):
        self.client = Client()
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    def get(self, path, data=None):
        return self.client.get(path, data, **self.headers)

    def post(self, path, data=None):
        return self.client.post(path, json.dumps(data or {}), content_type="application/json", **self.headers)

    def patch(self, path, data):
        return self.client.patch(path, json.dumps(data), content_type="application/json", **self.headers)

    def put(self, path, data):
        return self.client.put(path, json.dumps(data), content_type="application/json", **self.headers)

    def delete(self, path):
        return self.client.delete(path, **self.headers)


class McpClient:
    def __init__(self, raw=None):
        self.client = Client()
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {raw}"} if raw else {}
        self._id = 0

    def raw(self, payload, **extra):
        return self.client.post("/mcp", json.dumps(payload), content_type="application/json", **self.headers, **extra)

    def rpc(self, method, params=None):
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        return self.raw(message)

    def call(self, tool, **arguments):
        return self.rpc("tools/call", {"name": tool, "arguments": arguments})


@pytest.fixture
def mcp(rw_token):
    return McpClient(rw_token)


@pytest.fixture
def mcp_factory():
    return McpClient
