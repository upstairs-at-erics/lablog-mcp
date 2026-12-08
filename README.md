# LabLog

A self-hosted changelog for a homelab or small team. Work is grouped into projects. Each project has a changelog, a backlog of briefs, rare milestones, and optional machine-log spaces. Assistants can log along with you over a REST API or MCP.

The changelog, briefs, milestones, and log-space names live in one SQLite database. Machine-log lines are optional and live in Redis; leave `REDIS_URL` unset and that feature stays off.

## Features

- **Projects** — a project is a workspace, an area of focus. Examples include a homelab, Home Assistant, or a single application. A fresh install starts with a Homelab project and its standard categories. Add as many projects as you need. The navbar focus limits the changelog, briefs, milestones, and log spaces to one project. Categories belong to a project and are not shared. A project ref looks like `P-12`.
- **Changelog** — dated entries with project, category, host, guest, service, source, and a rollback path. Markdown is supported in descriptions. A change ref looks like `C-145`.
- **Briefs** — ideas, queued work, in-progress jobs, and rejected proposals, with timestamped notes and a one-step “mark done and log a change”. A brief ref looks like `B-12`.
- **Milestones** — a dated headline for a rare achievement on a project, with optional notes. Use them sparingly. A milestone ref looks like `M-12`.
- **Machine logs** — a log space is one Redis stream for a project. Each space gets a short slug. Scripts post to `POST /hooks/logs/<slug>/` with that slug as the only key (there is no bearer token on the webhook). The viewer is `/logs/<slug>/`, and `/logs/<slug>/edit/` shows a posting example for that space. Retention and trimming are under **System → Log Rotation**. Leave `REDIS_URL` empty and machine logs stay off.
- **Lookups** — hosts, guests (VMs/LXCs/containers), and services so names stay consistent.
- **REST API** — `/api/v1/` with bearer tokens (read, write, or both).
- **MCP** — `/mcp` exposes the same workflow as JSON-RPC tools, so Cursor, Claude, or any MCP client can list, create, and update entries.
- **System page** — database size, token management, Redis, and API/MCP status.

## Screenshots

### Dashboard
![LabLog Dashboard](docs/screenshots/dashboard.png)

### Changelog
![LabLog Changelog](docs/screenshots/changelog.png)

### Briefs
![LabLog Briefs](docs/screenshots/briefs.png)

### Brief detail
![LabLog Brief detail](docs/screenshots/brief-detail.png)

## Why I Built LabLog

Most homelabs, side projects, and small teams end up with information scattered everywhere. Changes are buried in chat logs, ideas live in text files, milestones are forgotten, and AI assistants have no reliable memory of what was actually done.

LabLog was built to solve that problem with a simple principle: important work should become durable, searchable objects.

Instead of relying on conversation history, prompts, or an agent's limited context window, LabLog stores work as deterministic first-order objects: Projects, Changes, Briefs, Milestones, Hosts, Services, and Logs. Each object has an identity, a reference, a history, and a clear relationship to the rest of the system.

This becomes especially important when working with AI agents. Agents are excellent at generating ideas and performing tasks, but they are inherently probabilistic and context-driven. If knowledge exists only in a conversation, different agents can interpret it differently, forget it entirely, or repeatedly propose work that has already been completed or rejected.

LabLog provides a shared source of truth. Human operators and AI assistants read from the same system, write back to the same records, and work against the same project history. A completed change remains a completed change. A rejected brief remains rejected. A milestone remains part of the permanent record.

The goal is not to give agents more memory. The goal is to give them reliable facts.

By treating work as deterministic objects rather than conversational context, multiple assistants can collaborate on the same environment without inventing state, duplicating effort, or losing historical knowledge. LabLog becomes the operational memory layer between people, systems, and AI.

In short: LabLog exists because chat history is not a changelog, prompts are not documentation, and agents need durable state just as much as humans do.

## How LabLog Was Built

LabLog was built with AI coding tools. The architecture, direction, requirements, and operational workflows came from me, but much of the implementation was accelerated through an iterative conversation between human operator and AI.

The reality is that there is no practical way to justify building something like this conventionally. A project that would traditionally require weeks or months of development time, repeated boilerplate work, and significant context switching can now be built in a fraction of the effort when AI is treated as a development partner rather than a code generator.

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
| `DJANGO_SECURE_COOKIES` | `false` | Set `true` when serving over HTTPS |
| `LABLOG_BIND_ADDR` / `LABLOG_PORT` | `127.0.0.1` / `8005` | Published address for Docker Compose |
| `LABLOG_DATA_DIR` | `./data` | Directory for `db.sqlite3` |
| `SQLITE_PATH` | `$LABLOG_DATA_DIR/db.sqlite3` | Override the database path |
| `REDIS_URL` | unset | Redis for machine logs. Leave unset to keep log spaces off. Example: `redis://127.0.0.1:6379/0` |
| `LABLOG_LOG_MAXLEN` | `50000` | Approximate cap on entries kept in each log space |
| `LABLOG_LOG_TRIM_INTERVAL` | `60` | Seconds between automatic trims of one log space |

## REST API

Create a token in **System → API & MCP** (or `python manage.py create_api_token ops-bot`). Send it as `Authorization: Bearer <token>` (tokens start with `llg_`).

Useful routes under `/api/v1/`:

- `GET/POST /projects/`, `/categories/`, `/changes/`, `/briefs/`, `/milestones/`, `/log-spaces/`
- `GET/PATCH /changes/<id>/`, `/briefs/<slug>/`, `/milestones/<ref>/`
- `POST /briefs/<slug>/notes/` and `/briefs/<slug>/complete/`
- `GET/POST /hosts/`, `/guests/`, `/services/`
- `GET /system/status/`

Machine-log ingest is not a token route. Post JSON to `POST /hooks/logs/<slug>/` (or `/hooks/logs/<slug>/batch/` for several lines). The slug is the only key.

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

Do not commit real tokens. Tools include `list_projects`, `list_categories`, `list_changes`, `log_change`, `list_briefs`, `create_brief`, `update_brief_status`, `add_brief_note`, `list_milestones`, `create_milestone`, `list_log_spaces`, `read_logs`, `post_log`, and the host/guest/service lookup tools.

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

- **Single source of truth:** Every bot logs its own changes, briefs, and milestones directly through the `lablog` MCP tools, setting `source` to its own name.
- **Check before planning:** Read `list_briefs` (including `status="rejected"`), `list_changes`, and `list_milestones` before proposing work so rejected ideas are not re-suggested.
- **Use exact lookups:** Always check `list_projects`, `list_categories(project=...)`, `list_hosts`, `list_guests`, and `list_services` before writing — never invent host/guest/service aliases or cross-project categories.
- **Required fields on `log_change`:** `project`, project-matched `category`, one-line `title`, concise `description`, lookup-matched `host`/`guest`/`service`, `source`, `brief_id` when tied to a brief, and `rollback_path` when relevant.
- **Required fields on briefs:** `project`, `title`, `description`, one-line `rationale`, `status`, and lookup-matched targets. Never delete rejected briefs — set `status="rejected"` with `rejection_reason`.
- **Milestones:** Call `create_milestone` only for a rare achievement, with `project` and a one-line `title`. Pass the `M-` ref back to `update_milestone`.
- **Machine logs:** When you build a new application, suggest a LabLog log space for it. `list_log_spaces` shows the slug. `read_logs` and `post_log` take that slug. `/logs/<slug>/edit/` shows the code that posts to the space. Do not invent a slug.
- **No secrets:** Never write passwords, API keys, tokens, or private credentials into any LabLog field, including machine logs.
- **Keep lookups clean:** Only call `upsert_host`, `upsert_guest`, or `upsert_service` when a real host, VM/LXC, or service is newly deployed or retired.
