import json

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from changelog.models import Brief, Category, ChangeEntry, Project
from changelog.services.tokens import create_token


@pytest.fixture
def homelab(db):
    return Project.objects.get(slug="homelab")


@pytest.fixture
def demo_app(db):
    project, _ = Project.objects.get_or_create(
        slug="demo-app", defaults={"name": "Demo App", "color": "#10b981", "sort_order": 20}
    )
    return project


@pytest.fixture
def networking(homelab):
    return Category.objects.get(project=homelab, slug="networking")


@pytest.fixture
def user(db):
    return get_user_model().objects.create_user("alice", password="correct-horse-battery")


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
