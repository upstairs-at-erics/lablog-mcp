# LabLog

A self-hosted changelog and work-brief tracker for a homelab or small team. Record what changed (and how to roll it back), keep a backlog of ideas and jobs, and let assistants log along with you over a REST API or MCP.

LabLog stores everything in a single SQLite database. There is no extra data store to run.

## Screenshots

### Dashboard
![LabLog Dashboard](docs/screenshots/dashboard.png)

### Changelog
![LabLog Changelog](docs/screenshots/changelog.png)

### Briefs
![LabLog Briefs](docs/screenshots/briefs.png)

### Brief detail
![LabLog Brief detail](docs/screenshots/brief-detail.png)

## Features

- **Changelog** — dated entries with project, category, host, guest, service, source, and a rollback path. Markdown is supported in descriptions.
- **Briefs** — ideas, queued work, in-progress jobs, and rejected proposals, with timestamped notes and a one-step “mark done and log a change”.
- **Lookups** — hosts, guests (VMs/LXCs/containers), and services so names stay consistent.
- **Projects** — start with a Homelab project and its standard categories; add as many projects as you need.
- **REST API** — `/api/v1/` with bearer tokens (read, write, or both).
- **MCP** — `/mcp` exposes the same workflow as JSON-RPC tools, so Cursor, Claude, or any MCP client can list, create, and update entries.
- **System page** — database size, token management, and API/MCP status.

## Quick start

You need Docker and Docker Compose.

```bash
git clone https://github.com/upstairs-at-erics/lablog-selfhosted.git
cd lablog-selfhosted
cp .env.example .env
# Put a long random value in DJANGO_SECRET_KEY (see the comment in .env.example).
docker compose up --build
```

The app listens on [http://127.0.0.1:8005](http://127.0.0.1:8005) by default (localhost only). Create your first user, then sign in:

```bash
docker compose exec lablog python manage.py createsuperuser
```

Optionally load a fictional lab (hosts `node-1` / `node-2` / `nas-1`, a few briefs and changes) so the UI is not empty:

```bash
docker compose exec lablog python manage.py seed_demo
```

`seed_demo` is idempotent and will not overwrite rows you have already edited. Re-run it safely.

To publish on another address or port, set `LABLOG_BIND_ADDR` and `LABLOG_PORT` in `.env` (and add that hostname to `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS`).

Data lives in `./data/db.sqlite3` on the host. Back that folder up.

### Running without Docker

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8005
```

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | insecure dev fallback | **Required in production.** Generate with `python -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `DJANGO_DEBUG` | `false` | Set `true` only while developing |
| `DJANGO_ALLOWED_HOSTS` | `*` | Comma-separated hostnames |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | empty | Full origins, e.g. `http://localhost:8005` |
| `LABLOG_DEFAULT_AUTHOR` | `operator` | Author stored on a brief note when none is supplied |
| `DJANGO_SECURE_COOKIES` | `false` | Set `true` when serving over HTTPS |
| `LABLOG_BIND_ADDR` / `LABLOG_PORT` | `127.0.0.1` / `8005` | Published address for Docker Compose |
| `LABLOG_DATA_DIR` | `./data` | Directory for `db.sqlite3` |
| `SQLITE_PATH` | `$LABLOG_DATA_DIR/db.sqlite3` | Override the database path |

## REST API

Create a token in **System → API & MCP** (or `python manage.py create_api_token ops-bot`). Send it as `Authorization: Bearer <token>` (tokens start with `llg_`).

Useful routes under `/api/v1/`:

- `GET/POST /projects/`, `/categories/`, `/changes/`, `/briefs/`
- `GET/PATCH /changes/<id>/`, `/briefs/<slug>/`
- `POST /briefs/<slug>/notes/` and `/briefs/<slug>/complete/`
- `GET/POST /hosts/`, `/guests/`, `/services/`
- `GET /system/status/`

The browsable API is available in the browser once you are signed in.

## MCP

LabLog serves [Model Context Protocol](https://modelcontextprotocol.io/) tools at `POST /mcp` (JSON-RPC 2.0, JSON responses). Use a token that has the **MCP** scope enabled.

Point any streamable-HTTP MCP client at your LabLog URL. If the client must be on the same machine as the app:

```json
{
  "mcpServers": {
    "lablog": {
      "url": "http://127.0.0.1:8005/mcp",
      "headers": {
        "Authorization": "Bearer llg_your_token_here"
      }
    }
  }
}
```

Claude Desktop, Cursor, and similar tools that only speak stdio can sit behind a tiny bridge that forwards JSON-RPC to that URL. A minimal example:

```python
#!/usr/bin/env python3
"""Forward MCP stdio to a LabLog /mcp endpoint. Usage: LABLOG_URL=... LABLOG_TOKEN=... python lablog-mcp-bridge.py"""
import json, os, sys, urllib.request

URL = os.environ["LABLOG_URL"].rstrip("/") + "/mcp"
TOKEN = os.environ["LABLOG_TOKEN"]

def rpc(payload: bytes) -> bytes:
    req = urllib.request.Request(
        URL, data=payload,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()

def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        sys.stdout.write(rpc(line.encode()).decode() + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
```

Then, in Cursor / Claude Desktop:

```json
{
  "mcpServers": {
    "lablog": {
      "command": "python",
      "args": ["/path/to/lablog-mcp-bridge.py"],
      "env": {
        "LABLOG_URL": "http://127.0.0.1:8005",
        "LABLOG_TOKEN": "llg_your_token_here"
      }
    }
  }
}
```

Do not commit real tokens. Tools include `list_projects`, `list_categories`, `list_changes`, `log_change`, `list_briefs`, `create_brief`, `update_brief_status`, `add_brief_note`, and the host/guest/service lookup tools.

## Development

```bash
pip install -r requirements-dev.txt
pytest
```

## License

MIT — see [LICENSE](LICENSE).

## Using with Grok Bot (or other AI assistants)

### 1. Paste-in prompt to wire up LabLog

Once LabLog is running and reachable from your assistant’s machine (for example over Tailscale or LAN), paste this prompt into your Grok Bot chat (substituting your URL):

```text
Wire up my self-hosted LabLog instance at http://<your-host>:8005 for all my bots:
1. Create a read/write/MCP API token in LabLog (System -> API & MCP, or `python manage.py create_api_token grok-bots-mcp`) and save it securely in a chmod-600 env file (never print the token in chat).
2. Set up a local stdio-to-HTTP JSON-RPC bridge script pointing at http://<your-host>:8005/mcp with Bearer auth and register it as an MCP server named `lablog` shared across all my bots.
3. Verify `list_projects`, `list_categories`, `list_hosts`, and `/api/v1/system/status/` work end to end.
4. Save a shared skill with the LabLog logging rules below so every bot follows them consistently.
```

### 2. Recommended bot logging rules

Paste or save these as a shared skill / standing instruction for any bot that writes to LabLog:

- **Single source of truth:** Every bot logs its own changes and briefs directly through the `lablog` MCP tools, setting `source` to its own name.
- **Check before planning:** Read `list_briefs` (including `status="rejected"`) and `list_changes` before proposing work so rejected ideas are not re-suggested.
- **Use exact lookups:** Always check `list_projects`, `list_categories(project=...)`, `list_hosts`, `list_guests`, and `list_services` before writing — never invent host/guest/service aliases or cross-project categories.
- **Required fields on `log_change`:** `project`, project-matched `category`, one-line `title`, concise `description`, lookup-matched `host`/`guest`/`service`, `source`, `brief_id` when tied to a brief, and `rollback_path` when relevant.
- **Required fields on briefs:** `project`, `title`, `description`, one-line `rationale`, `status`, and lookup-matched targets. Never delete rejected briefs — set `status="rejected"` with `rejection_reason`.
- **No secrets:** Never write passwords, API keys, tokens, or private credentials into any LabLog field.
- **Keep lookups clean:** Only call `upsert_host`, `upsert_guest`, or `upsert_service` when a real host, VM/LXC, or service is newly deployed or retired.
