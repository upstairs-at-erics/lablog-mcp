"""
Built-in MCP server: JSON-RPC 2.0 over `POST /mcp` (streamable HTTP, JSON responses only).

Auth: `Authorization: Bearer llg_…` for an active ApiToken with `allow_mcp` (HTTP 401 otherwise).
Read tools need `can_read`, mutating tools need `can_write` (HTTP 403 otherwise).
"""

import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from changelog.api.serializers import (
    BriefDetailSerializer,
    BriefNoteSerializer,
    BriefSerializer,
    CategorySerializer,
    ChangeEntrySerializer,
    GuestSerializer,
    HostSerializer,
    LogSpaceSerializer,
    MilestoneSerializer,
    ProjectSerializer,
    ServiceSerializer,
)
from changelog.models import Brief, Category, ChangeEntry, Guest, Host, LogSpace, Project, Prompt, Service
from changelog.services import briefs as workflow
from changelog.services import logs
from django.urls import reverse

from changelog.services.filters import filter_briefs, filter_changes, filter_guests, filter_milestones, filter_prompts, filter_services
from changelog.services.lookups import (
    LookupFailed,
    project_filter_q,
    resolve_brief,
    resolve_category,
    resolve_change,
    resolve_guest,
    resolve_host,
    resolve_log_space,
    resolve_milestone,
    resolve_project,
    resolve_prompt_version,
    resolve_service,
)
from changelog.services.prompts import PromptError, add_version, create_prompt, set_status, version_public
from changelog.services.secret_check import SecretDetected
from changelog.services.tokens import authenticate_request

SERVER_NAME = "lablog"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNAUTHORIZED = -32001
FORBIDDEN = -32003

LOG_SEVERITIES = logs.SEVERITIES
STATUS_ENUM = [key for key, _ in Brief.Status.choices]
PROMPT_STATUS_ENUM = ["draft", "sent", "applied", "superseded"]
PRIORITY_ENUM = [key for key, _ in Brief.Priority.choices]


class ToolError(Exception):
    """Bad tool input: reported to the model as an isError result, not a protocol error."""


class ScopeDenied(Exception):
    pass


def _str(description):
    return {"type": "string", "description": description}


def _names(description):
    return {"type": ["string", "array"], "items": {"type": "string"}, "description": description}


HOST_GUEST_INPUT = {
    "host": _names("Host name, comma-separated names or a list; each snapped to a known host (see list_hosts)."),
    "hosts": {"type": "array", "items": {"type": "string"}, "description": "Hosts as a list, e.g. ['pve1', 'pve2']; wins over `host`."},
    "guest": _names("Guest VM / LXC name, comma-separated names or a list; each snapped to a known guest (see list_guests)."),
    "guests": {"type": "array", "items": {"type": "string"}, "description": "Guests as a list, e.g. ['ubuntu22-server', 'ubuntu24-db']; wins over `guest`."},
}
HOST_GUEST_FILTERS = {
    "host": _str("Entries tagged with this host (exact name or slug; entries may have several hosts)."),
    "guest": _str("Entries tagged with this guest (exact name or slug; entries may have several guests)."),
}


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


BRIEF_REF = {
    "ref": _str("Brief ref as shown in the app, e.g. 'B-12' (preferred)."),
    "id": {"type": ["integer", "string"], "description": "Brief ID, ref or slug (alternative to ref)."},
    "slug": _str("Brief slug (alternative to ref)."),
}
LOG_SPACE_REF = {
    "space": {"type": ["integer", "string"], "description": "Log space slug, ref like 'L-3', or ID (see list_log_spaces)."},
}
MILESTONE_REF = {
    "ref": {"type": ["integer", "string"], "description": "Milestone ref as shown in the app, e.g. 'M-12' (preferred), or the ID."},
    "id": {"type": ["integer", "string"], "description": "Milestone ID or ref (alternative to ref)."},
}

TOOLS = [
    {
        "name": "list_projects",
        "description": "List all LabLog projects (ref like 'P-1', name, slug, colour, archived flag).",
        "write": False,
        "inputSchema": _schema({"include_archived": {"type": "boolean", "description": "Include archived projects."}}),
    },
    {
        "name": "list_categories",
        "description": "List changelog categories, optionally for one project.",
        "write": False,
        "inputSchema": _schema({"project": _str("Project ref (e.g. 'P-1'), slug, name or ID.")}),
    },
    {
        "name": "upsert_project",
        "description": (
            "Create or update a project. Matches an existing project by name (ignoring case) or, if that misses, "
            "by slug. A new project is given the next P-<n> ref and must include at least one category; listed "
            "categories are created if that project does not already have them."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "name": _str("Project name. Required. Matched case-insensitively when updating."),
                "slug": _str("URL slug. Leave unset to keep or generate one from the name."),
                "description": _str("What the project is."),
                "categories": {
                    "type": "array",
                    "description": "Categories to ensure on the project. A new project needs at least one.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": _str("Category name."),
                            "slug": _str("Category slug. Leave unset to generate one from the name."),
                        },
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                },
            },
            required=["name"],
        ),
    },
    {
        "name": "upsert_category",
        "description": (
            "Create or update a category on an existing project. Matches by name within that project "
            "(ignoring case)."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "name": _str("Category name. Required. Matched case-insensitively when updating."),
                "slug": _str("Category slug. Leave unset to keep or generate one from the name."),
                "description": _str("What this category is for."),
            },
            required=["project", "name"],
        ),
    },
    {
        "name": "list_changes",
        "description": "List changelog entries, newest first, with optional filters.",
        "write": False,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "category": _str("Category slug, name or ID."),
                **HOST_GUEST_FILTERS,
                "service": _str("Service contains."),
                "q": _str("Full-text search over title, description, host, guest, service; a ref like 'C-145' also matches that change."),
                "prompt": _str("Only changes linked to this prompt or version, e.g. 'I-1' or 'I-1 v3'."),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "description": f"Default {DEFAULT_LIMIT}."},
            }
        ),
    },
    {
        "name": "get_change",
        "description": "Get one changelog entry by its ref (e.g. 'C-145') or ID.",
        "write": False,
        "inputSchema": _schema(
            {"ref": {"type": ["integer", "string"], "description": "Change ref as shown in the app, e.g. 'C-145', or the ID."}},
            required=["ref"],
        ),
    },
    {
        "name": "log_change",
        "description": "Record a change in the changelog.",
        "write": True,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "title": _str("One-line summary."),
                "description": _str("Markdown details: what changed and why."),
                "entry_date": _str("YYYY-MM-DD; defaults to today."),
                "category": _str("Category slug, name or ID within the project."),
                **HOST_GUEST_INPUT,
                "service": _str("Service or app affected; snapped to a known service's name when it matches (see list_services)."),
                "source": _str("Who logged it, e.g. 'DocBot'."),
                "rollback_path": _str("How to undo this change."),
                "brief_id": {"type": ["integer", "string"], "description": "Brief this change belongs to: ref like 'B-12', ID or slug."},
                "prompt_version": _str("Prompt version that produced this change, e.g. 'I-1 v3' or 'I-1.3'."),
            },
            required=["project", "title", "description"],
        ),
    },
    {
        "name": "update_change",
        "description": (
            "Edit a changelog entry. Only the fields you send change. entry_date, source and the C- ref stay as they are. "
            "Moving it to another project requires a category in that project. brief_id must be a brief on the "
            "change's project (after a move, the new one); null or \"\" unlinks it."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "change": {
                    "type": ["integer", "string"],
                    "description": "Change ref as shown in the app (e.g. 'C-145') or the ID. Changes have no slug; any other string is unknown.",
                },
                "project": _str("Move it to this project: ref (e.g. 'P-1'), slug, name or ID. Requires category."),
                "category": {
                    "type": ["integer", "string", "null"],
                    "description": "Category slug, name or ID in the change's project. Required when project changes.",
                },
                "brief_id": {
                    "type": ["integer", "string", "null"],
                    "description": "Brief ref (B-12), ID or slug on this change's project. null or \"\" unlinks.",
                },
                **HOST_GUEST_INPUT,
                "service": _str("Service or app; snapped to a known service's name when it matches. \"\" clears it."),
                "title": _str("New one-line summary."),
                "description": _str("Replace the markdown details."),
                "rollback_path": _str("How to undo this change. \"\" clears it."),
                "prompt_version": {
                    "type": ["string", "null"],
                    "description": "Prompt version ref such as 'I-1 v3' or 'I-1.3'. null or \"\" unlinks.",
                },
            },
            required=["change"],
        ),
    },
    {
        "name": "list_briefs",
        "description": "List work briefs (ideas, backlog, decisions) with optional filters.",
        "write": False,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "status": {"type": "string", "enum": STATUS_ENUM},
                "priority": {"type": "string", "enum": PRIORITY_ENUM},
                **HOST_GUEST_FILTERS,
                "q": _str("Search title, description, rationale, rejection reason and notes; a ref like 'B-12' also matches that brief."),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "description": f"Default {DEFAULT_LIMIT}."},
            }
        ),
    },
    {
        "name": "get_brief",
        "description": "Get one brief with all its timestamped progress notes and linked changes.",
        "write": False,
        "inputSchema": _schema(BRIEF_REF),
    },
    {
        "name": "create_brief",
        "description": "Create a work brief.",
        "write": True,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "title": _str("Short title."),
                "description": _str("Markdown: the idea and its context."),
                "rationale": _str("Why this brief matters (Markdown)."),
                "status": {"type": "string", "enum": STATUS_ENUM, "description": "Default 'idea'."},
                "priority": {"type": "string", "enum": PRIORITY_ENUM, "description": "Default 'medium'."},
                **HOST_GUEST_INPUT,
                "service": _str("Service; snapped to a known service's name when it matches."),
                "source": _str("Who raised it, e.g. 'ops-bot'."),
                "rejection_reason": _str("Required when status is 'rejected'."),
            },
            required=["project", "title", "description"],
        ),
    },
    {
        "name": "update_brief_status",
        "description": (
            "Move a brief to a new status, recording the change as a progress note. "
            "With status 'done' and log_change=true, also logs a linked changelog entry."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                **BRIEF_REF,
                "status": {"type": "string", "enum": STATUS_ENUM},
                "note": _str("Progress note (Markdown)."),
                "author": _str("Note author; default 'operator'."),
                "rejection_reason": _str("Required when status is 'rejected'."),
                "rationale": _str("Replace the brief's rationale (why it matters)."),
                "log_change": {"type": "boolean", "description": "When status is 'done', also log a change entry."},
                "change_category": _str("Category for the logged change."),
                **{key: {**schema, "description": schema["description"] + " Replaces the brief's list (and so the logged change's)."}
                   for key, schema in HOST_GUEST_INPUT.items()},
            },
            required=["status"],
        ),
    },
    {
        "name": "add_brief_note",
        "description": "Append a timestamped progress note to a brief.",
        "write": True,
        "inputSchema": _schema(
            {**BRIEF_REF, "body": _str("Note text (Markdown)."), "author": _str("Default 'operator'.")},
            required=["body"],
        ),
    },
    {
        "name": "list_milestones",
        "description": "List project milestones (dated, high-level achievements), newest first.",
        "write": False,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "q": _str("Search title, notes and source; a ref like 'M-12' also matches that milestone."),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "description": f"Default {DEFAULT_LIMIT}."},
            }
        ),
    },
    {
        "name": "get_milestone",
        "description": "Get one milestone by its ref (e.g. 'M-12') or ID.",
        "write": False,
        "inputSchema": _schema(MILESTONE_REF),
    },
    {
        "name": "create_milestone",
        "description": (
            "Record a milestone: a short, newsworthy achievement on a project (e.g. 'Created a solid MariaDB "
            "replica architecture with automated backup to PBS'). Use log_change for routine changes."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "title": _str("The headline statement (240 characters at most)."),
                "milestone_date": _str("YYYY-MM-DD; defaults to today."),
                "notes": _str("Optional brief context (Markdown)."),
                "source": _str("Who logged it, e.g. 'DocBot'."),
            },
            required=["project", "title"],
        ),
    },
    {
        "name": "update_milestone",
        "description": "Edit a milestone; only the fields you send change.",
        "write": True,
        "inputSchema": _schema(
            {
                **MILESTONE_REF,
                "project": _str("Move it to this project: ref (e.g. 'P-1'), slug, name or ID."),
                "title": _str("New headline statement."),
                "milestone_date": _str("YYYY-MM-DD."),
                "notes": _str("Replace the notes (Markdown)."),
            }
        ),
    },
    {
        "name": "delete_milestone",
        "description": "Delete a milestone.",
        "write": True,
        "inputSchema": _schema(MILESTONE_REF),
    },
    {
        "name": "list_log_spaces",
        "description": "List AppLogs log spaces (machine-log streams per project) with their slug, ref like 'L-3', entry count and open failure count.",
        "write": False,
        "inputSchema": _schema(
            {
                "project": _str("Project ref (e.g. 'P-1'), slug, name or ID."),
                "include_inactive": {"type": "boolean", "description": "Include disabled log spaces."},
            }
        ),
    },
    {
        "name": "read_logs",
        "description": (
            "Read a log space's machine-log entries, newest first, with optional filters. "
            f"Severities: {', '.join(LOG_SEVERITIES)}. The text output is one line per entry: "
            "`time severity appname function subfunction | message` (empty tags left out); "
            "structured output has the full entries."
        ),
        "write": False,
        "inputSchema": _schema(
            {
                **LOG_SPACE_REF,
                "severity": _str(f"One of {', '.join(LOG_SEVERITIES)}, or several comma-separated."),
                "appname": _str("Exact appname (case-insensitive)."),
                "function": _str("Exact function name (case-insensitive)."),
                "subfunction": _str("Exact subfunction name (case-insensitive)."),
                "q": _str("Search the message, appname, function and subfunction."),
                "date_from": _str("YYYY-MM-DD or ISO-8601 timestamp: entries dated at or after this."),
                "date_to": _str("YYYY-MM-DD (whole day) or ISO-8601 timestamp: entries dated up to this."),
                "unresolved": {"type": "boolean", "description": "Only unresolved failures, plus entries that are not open failures."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "description": f"Default {DEFAULT_LIMIT}."},
            },
            required=["space"],
        ),
    },
    {
        "name": "post_log",
        "description": (
            f"Append machine-log entries to an active log space. Severities: {', '.join(LOG_SEVERITIES)}. "
            "Pass `log` for one entry, or `entries` (a list, max 500) to append a batch in one write."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                **LOG_SPACE_REF,
                "log": _str("The log message. Required unless `entries` is set."),
                "entries": {
                    "type": "array",
                    "description": (
                        "Batch of entries to append instead of the single `log`. Each item is an object with `log` "
                        f"and optionally severity ({', '.join(LOG_SEVERITIES)}), date, appname, function, subfunction, key, resolves. "
                        "Max 500. Invalid items come back in `rejected` and the valid ones are stored in order."
                    ),
                    "items": {"type": "object"},
                },
                "severity": {
                    "type": "string", "enum": LOG_SEVERITIES,
                    "description": f"One of {', '.join(LOG_SEVERITIES)}; default 'info'. Use 'success' for a completed job.",
                },
                "date": _str("ISO-8601 timestamp, e.g. '2026-12-04T00:45:00Z'; defaults to now."),
                "appname": _str("Application or script name."),
                "function": _str("Function or step name."),
                "subfunction": _str("Sub-step name."),
                "key": _str("Recurring job or check, e.g. 'vzdump:pve1:830'. A later success with the same key resolves open failures."),
                "resolves": {"type": "boolean", "description": "true closes open failures for this key even when severity is not success; false never does, even on success."},
            },
            required=["space"],
        ),
    },
    {
        "name": "resolve_log",
        "description": "Mark one log entry resolved without deleting it. Write scope. Resolving an already-resolved entry changes nothing.",
        "write": True,
        "inputSchema": _schema(
            {**LOG_SPACE_REF, "entry": _str("Stream entry id, e.g. '1796497404661-0'.")},
            required=["space", "entry"],
        ),
    },
    {
        "name": "unresolve_log",
        "description": "Mark a resolved log entry open again. Write scope. Unresolving an entry that is not resolved changes nothing.",
        "write": True,
        "inputSchema": _schema(
            {**LOG_SPACE_REF, "entry": _str("Stream entry id, e.g. '1796497404661-0'.")},
            required=["space", "entry"],
        ),
    },
    {
        "name": "list_hosts",
        "description": "List the known hosts (the lookup list used for the host field on changes and briefs).",
        "write": False,
        "inputSchema": _schema(
            {
                "include_inactive": {"type": "boolean", "description": "Include retired hosts."},
                "q": _str("Search name, address and description."),
            }
        ),
    },
    {
        "name": "upsert_host",
        "description": (
            "Create or update a host. Matches an existing host by `host` (ID, slug or name) or else by `name`; "
            "creates it when nothing matches. Renaming updates the host on existing changes and briefs."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "host": {"type": ["integer", "string"], "description": "Existing host ID, slug or name to update."},
                "name": _str("Host name, e.g. 'node-1'. Required when creating; a new name when updating renames."),
                "address": _str("IP, Tailscale address or FQDN."),
                "description": _str("What runs on it."),
                "is_active": {"type": "boolean", "description": "False to retire the host from the form dropdowns."},
                "sort_order": {"type": "integer"},
            }
        ),
    },
    {
        "name": "delete_host",
        "description": "Delete a host from the lookup list. Changes and briefs keep the host name as text.",
        "write": True,
        "inputSchema": _schema(
            {"host": {"type": ["integer", "string"], "description": "Host ID, slug or name."}}, required=["host"]
        ),
    },
    {
        "name": "list_guests",
        "description": "List the known guests (VMs, LXCs, containers): the lookup list used for guests on changes and briefs.",
        "write": False,
        "inputSchema": _schema(
            {
                "active": {"type": "boolean", "description": "true for active only, false for retired only; omit for all."},
                "host": _str("Only guests whose default host is this host (ID, slug or name)."),
                "q": _str("Search name, VM/CT id and description."),
            }
        ),
    },
    {
        "name": "upsert_guest",
        "description": (
            "Create or update a guest. Matches an existing guest by `guest` (ID, slug or name) or else by `name`; "
            "creates it when nothing matches. Renaming updates the guest on existing changes and briefs."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "guest": {"type": ["integer", "string"], "description": "Existing guest ID, slug or name to update."},
                "name": _str("Guest name, e.g. 'ubuntu24-db'. Required when creating; a new name when updating renames."),
                "vmid": _str("Proxmox id, e.g. 'VM 108' or 'CT 800'."),
                "default_host": {"type": ["integer", "string", "null"], "description": "Host ID, slug or name it usually runs on; null to clear."},
                "description": _str("What it is."),
                "is_active": {"type": "boolean", "description": "False to retire the guest from the form lists."},
                "sort_order": {"type": "integer"},
            }
        ),
    },
    {
        "name": "delete_guest",
        "description": "Delete a guest from the lookup list. Changes and briefs keep the guest name as text.",
        "write": True,
        "inputSchema": _schema(
            {"guest": {"type": ["integer", "string"], "description": "Guest ID, slug or name."}}, required=["guest"]
        ),
    },
    {
        "name": "list_services",
        "description": "List the known services / apps (the lookup list used for the service field on changes and briefs).",
        "write": False,
        "inputSchema": _schema(
            {
                "active": {"type": "boolean", "description": "true for active only, false for retired only; omit for all."},
                "host": _str("Only services whose default host is this host (ID, slug or name)."),
                "q": _str("Search name and description."),
            }
        ),
    },
    {
        "name": "upsert_service",
        "description": (
            "Create or update a service / app. Matches an existing service by `service` (ID, slug or name) or else "
            "by `name`; creates it when nothing matches. Renaming updates the service on existing changes and briefs."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "service": {"type": ["integer", "string"], "description": "Existing service ID, slug or name to update."},
                "name": _str("Service name, e.g. 'lablog'. Required when creating; a new name when updating renames."),
                "default_host": {"type": ["integer", "string", "null"], "description": "Host ID, slug or name it usually runs on; null to clear."},
                "description": _str("What it is."),
                "is_active": {"type": "boolean", "description": "False to retire the service from the form dropdowns."},
                "sort_order": {"type": "integer"},
            }
        ),
    },
    {
        "name": "delete_service",
        "description": "Delete a service from the lookup list. Changes and briefs keep the service name as text.",
        "write": True,
        "inputSchema": _schema(
            {"service": {"type": ["integer", "string"], "description": "Service ID, slug or name."}}, required=["service"]
        ),
    },
    {
        "name": "create_prompt",
        "description": "Create a prompt on a brief, with version 1. The text is checked for secrets. Ref comes back as I-<n>.",
        "write": True,
        "inputSchema": _schema(
            {
                **BRIEF_REF,
                "title": _str("Short title."),
                "text": _str("The prompt text, stored exactly (newlines normalised). Required."),
                "target": _str("Free-text target, e.g. a repo or host."),
                "target_path": _str("Optional repo or path."),
                "change_summary": _str("What this first version is."),
                "author": _str("Default 'operator'."),
                "source": _str("Who created it."),
                "status": {"type": "string", "enum": PROMPT_STATUS_ENUM, "description": "Default 'draft'."},
            },
            required=["title", "text"],
        ),
    },
    {
        "name": "add_prompt_version",
        "description": "Append an immutable version to a prompt (I-1). Identical text to the latest version is rejected.",
        "write": True,
        "inputSchema": _schema(
            {
                "prompt": _str("Prompt ref, e.g. 'I-1'."),
                "text": _str("The new version's text."),
                "change_summary": _str("What changed since the previous version."),
                "author": _str("Default 'operator'."),
                "status": {"type": "string", "enum": PROMPT_STATUS_ENUM, "description": "Default 'draft'."},
            },
            required=["prompt", "text"],
        ),
    },
    {
        "name": "get_prompt",
        "description": "Fetch a prompt. I-1 is the latest version; I-1 v3 or I-1.3 picks one. The text content is the prompt text verbatim.",
        "write": False,
        "inputSchema": _schema(
            {
                "prompt": _str("Prompt or version ref: 'I-1', 'I-1 v3' or 'I-1.3'."),
                "version": {"type": ["integer", "string"], "description": "Version number or 'latest'. Default latest."},
                "include_text": {"type": "boolean", "description": "Default true. False omits the text."},
            },
            required=["prompt"],
        ),
    },
    {
        "name": "list_prompts",
        "description": "List prompts without their text. Filter by brief, project, latest status, applied, target or q (including an I- ref).",
        "write": False,
        "inputSchema": _schema(
            {
                "brief": _str("Brief ref (B-12), id or slug."),
                "project": _str("Project ref (P-1), slug, name or ID."),
                "status": {"type": "string", "enum": PROMPT_STATUS_ENUM, "description": "Latest version's status."},
                "applied": {"type": "boolean", "description": "True: has an applied version. False: none."},
                "target": _str("Target or target path contains."),
                "q": _str("Title, target, target path, or a ref like I-1."),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "description": f"Default {DEFAULT_LIMIT}."},
            }
        ),
    },
    {
        "name": "update_prompt_status",
        "description": (
            "Set a version's status or paste Cursor's result. A prompt ref means the latest version; "
            "I-1 v3 picks one. Applied records applied_at and applied_by, links changes, and supersedes older "
            "draft or sent versions. Applied versions keep their status. Secrets in the result are rejected."
        ),
        "write": True,
        "inputSchema": _schema(
            {
                "prompt": _str("Prompt or version ref: 'I-1', 'I-1 v3' or 'I-1.3'."),
                "version": {"type": ["integer", "string"], "description": "Version number or 'latest', if prompt is only I-1."},
                "status": {"type": "string", "enum": PROMPT_STATUS_ENUM},
                "result_summary": _str("Cursor's result, markdown. \"\" clears it."),
                "applied_by": _str("Who applied it. Defaults to author, then operator."),
                "applied_at": _str("ISO-8601 timestamp. Default now. Not in the future."),
                "changes": {"type": "array", "items": {"type": "string"}, "description": "Change refs to link, e.g. ['C-12']."},
                "author": _str("Used as applied_by when that is omitted. Default 'operator'."),
            },
            required=["prompt"],
        ),
    },
]
TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


# -- tools ----------------------------------------------------------------------------


def _limit(args):
    try:
        value = int(args.get("limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError) as exc:
        raise ToolError("limit must be an integer.") from exc
    return max(1, min(MAX_LIMIT, value))


def _brief_from(args):
    ref = next((args.get(key) for key in ("ref", "id", "slug") if args.get(key) not in (None, "")), None)
    try:
        return resolve_brief(ref)
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc


def _project_from(value):
    try:
        return resolve_project(value)
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc


def _brief_payload(brief):
    brief = Brief.objects.select_related("project").get(pk=brief.pk)
    return BriefDetailSerializer(brief).data


def tool_list_projects(args):
    qs = Project.objects.all()
    if not args.get("include_archived"):
        qs = qs.filter(is_archived=False)
    return {"projects": ProjectSerializer(qs, many=True).data}


def tool_list_categories(args):
    qs = Category.objects.select_related("project")
    if project := args.get("project"):
        _project_from(project)
        qs = qs.filter(project_filter_q(project))
    return {"categories": CategorySerializer(qs, many=True).data}


def _serializer_save(serializer_class, instance, data):
    serializer = serializer_class(instance, data=data, partial=instance is not None)
    if not serializer.is_valid():
        raise ToolError(json.dumps(serializer.errors))
    return serializer.save()


def _category_specs(raw):
    if not isinstance(raw, list):
        raise ToolError("categories must be a list of {name, slug} objects.")
    specs = []
    for item in raw:
        if not isinstance(item, dict):
            raise ToolError("Each category must be an object with a name.")
        name = (item.get("name") or "").strip()
        if not name:
            raise ToolError("Each category needs a name.")
        specs.append((name, (item.get("slug") or "").strip()))
    return specs


def _upsert_category_row(project, name, slug="", description=None):
    """Create or update the category named `name` on `project`. Returns (row, created)."""
    instance = project.categories.filter(name__iexact=name).first()
    data = {"project": project.pk, "name": name}
    if slug:
        data["slug"] = slug
    if description is not None:
        data["description"] = description
    return _serializer_save(CategorySerializer, instance, data), instance is None


@transaction.atomic
def tool_upsert_project(args):
    name = (args.get("name") or "").strip()
    if not name:
        raise ToolError("name is required.")
    slug = (args.get("slug") or "").strip()
    specs = _category_specs(args["categories"]) if "categories" in args and args.get("categories") is not None else []
    by_name = Project.objects.filter(name__iexact=name).first()
    by_slug = Project.objects.filter(slug=slug).first() if slug else None
    if by_name and by_slug and by_name.pk != by_slug.pk:
        raise ToolError(f"Name '{name}' is {by_name.ref} but slug '{slug}' is {by_slug.ref}.")
    instance = by_name or by_slug
    if instance is None and not specs:
        raise ToolError("A new project needs at least one category.")
    data = {"name": name}
    if slug:
        data["slug"] = slug
    if "description" in args and args.get("description") is not None:
        data["description"] = args["description"]
    clash = Project.objects.filter(name__iexact=name)
    if instance is not None:
        clash = clash.exclude(pk=instance.pk)
    if clash.exists():
        raise ToolError(f"A project named '{name}' already exists.")
    project = _serializer_save(ProjectSerializer, instance, data)
    for category_name, category_slug in specs:
        _upsert_category_row(project, category_name, category_slug)
    if instance is None and not project.categories.exists():
        raise ToolError("A new project needs at least one category.")
    return {"project": ProjectSerializer(project).data, "created": instance is None}


@transaction.atomic
def tool_upsert_category(args):
    project = _project_from(args.get("project"))
    name = (args.get("name") or "").strip()
    if not name:
        raise ToolError("name is required.")
    description = args["description"] if "description" in args else None
    row, created = _upsert_category_row(project, name, (args.get("slug") or "").strip(), description)
    return {"category": CategorySerializer(row).data, "created": created}


def tool_list_changes(args):
    qs = filter_changes(args)
    limit = _limit(args)
    return {"count": qs.count(), "changes": ChangeEntrySerializer(qs[:limit], many=True).data}


def tool_get_change(args):
    try:
        entry = resolve_change(args.get("ref"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    return {"change": ChangeEntrySerializer(entry).data}


def _category_in_project(value, project):
    try:
        return resolve_category(value, project)
    except LookupFailed:
        pass
    try:
        other = resolve_category(value)
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    raise ToolError(f"Category '{other.name}' belongs to {other.project.name}, not {project.name}.")


@transaction.atomic
def tool_update_change(args):
    if args.get("change") in (None, ""):
        raise ToolError("change is required (ref like C-145, or the ID).")
    try:
        entry = resolve_change(args.get("change"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    project = entry.project
    if args.get("project") not in (None, ""):
        project = _project_from(args["project"])
    moving = project.pk != entry.project_id
    data = {}
    if moving:
        data["project"] = project.pk
        if "category" not in args or args.get("category") in (None, ""):
            raise ToolError(f"Moving a change to {project.name} needs a category in that project.")
    if "category" in args:
        raw = args.get("category")
        if raw in (None, ""):
            data["category"] = None
        else:
            data["category"] = _category_in_project(raw, project).pk
    if "brief_id" in args:
        raw = args.get("brief_id")
        if raw in (None, ""):
            data["brief"] = None
        else:
            try:
                brief = resolve_brief(raw)
            except LookupFailed as exc:
                raise ToolError(str(exc)) from exc
            if brief.project_id != project.pk:
                raise ToolError(f"Brief '{brief.ref}' belongs to {brief.project.name}, not {project.name}.")
            data["brief"] = brief.pk
    elif moving and entry.brief_id and entry.brief.project_id != project.pk:
        raise ToolError(
            f"Brief '{entry.brief.ref}' belongs to {entry.brief.project.name}, not {project.name}. "
            "Pass brief_id for a brief in the new project, or null to unlink."
        )
    for key in ("title", "description", "rollback_path", "service"):
        if key in args and args[key] is not None:
            data[key] = args[key]
    for key in ("host", "hosts", "guest", "guests"):
        if key in args:
            data[key] = args[key]
    if "prompt_version" in args:
        raw = args.get("prompt_version")
        if raw in (None, ""):
            data["prompt_version"] = ""
        else:
            try:
                linked = resolve_prompt_version(raw)
            except LookupFailed as exc:
                raise ToolError(str(exc)) from exc
            prompt_brief = linked.prompt.brief
            brief_id = data.get("brief", entry.brief_id)
            if brief_id and brief_id != prompt_brief.pk:
                raise ToolError("that prompt belongs to a different brief")
            if prompt_brief.project_id != project.pk:
                raise ToolError(
                    f"Brief '{prompt_brief.ref}' belongs to {prompt_brief.project.name}, not {project.name}. "
                    "Clear the prompt version or link a prompt on a brief in the new project."
                )
            data["prompt_version"] = linked.ref
    elif moving and entry.prompt_version_id and entry.prompt_version.prompt.brief.project_id != project.pk:
        prompt_brief = entry.prompt_version.prompt.brief
        raise ToolError(
            f"Brief '{prompt_brief.ref}' belongs to {prompt_brief.project.name}, not {project.name}. "
            "Clear the prompt version or link a prompt on a brief in the new project."
        )
    if data:
        _serializer_save(ChangeEntrySerializer, entry, data)
        entry = ChangeEntry.objects.select_related("project", "category", "brief").get(pk=entry.pk)
    return {"change": ChangeEntrySerializer(entry).data}


def tool_log_change(args):
    brief = None
    if args.get("brief_id") not in (None, ""):
        try:
            brief = resolve_brief(args["brief_id"])
        except LookupFailed as exc:
            raise ToolError(str(exc)) from exc
    try:
        entry = workflow.create_change(
            project=args.get("project"),
            title=args.get("title") or "",
            description=args.get("description") or "",
            entry_date=args.get("entry_date"),
            category=args.get("category"),
            brief=brief,
            prompt_version=args.get("prompt_version") or None,
            **{key: args.get(key) for key in workflow.CHANGE_INPUT_FIELDS},
        )
    except workflow.WorkflowError as exc:
        raise ToolError(str(exc)) from exc
    return {"change": ChangeEntrySerializer(entry).data}


def tool_list_briefs(args):
    qs = filter_briefs(args)
    limit = _limit(args)
    return {"count": qs.count(), "briefs": BriefSerializer(qs[:limit], many=True).data}


def tool_get_brief(args):
    return {"brief": _brief_payload(_brief_from(args))}


def tool_create_brief(args):
    project = _project_from(args.get("project"))
    data = {key: args[key] for key in ("title", "description", "rationale", "status", "priority", "guest", "host", "guests", "hosts", "service", "source", "rejection_reason") if args.get(key) is not None}
    data["project"] = project.pk
    serializer = BriefSerializer(data=data)
    if not serializer.is_valid():
        raise ToolError(json.dumps(serializer.errors))
    brief = serializer.save()
    return {"brief": _brief_payload(brief)}


@transaction.atomic
def tool_update_brief_status(args):
    brief = _brief_from(args)
    try:
        changed = workflow.apply_names(brief, args)
        if args.get("rationale") is not None:
            brief.rationale = str(args["rationale"]).strip()
            changed.append("rationale")
        if changed:
            brief.save(update_fields=[*changed, "updated_at"])
        note, entry = workflow.update_status(
            brief,
            args.get("status") or "",
            note=args.get("note") or "",
            author=args.get("author") or "operator",
            rejection_reason=args.get("rejection_reason") or "",
            log_change=bool(args.get("log_change")),
            change_category=args.get("change_category") or None,
        )
    except workflow.WorkflowError as exc:
        transaction.set_rollback(True)
        raise ToolError(str(exc)) from exc
    return {
        "brief": _brief_payload(brief),
        "note": BriefNoteSerializer(note).data,
        "change": ChangeEntrySerializer(entry).data if entry else None,
    }


def tool_add_brief_note(args):
    brief = _brief_from(args)
    if not (args.get("body") or "").strip():
        raise ToolError("body is required.")
    try:
        note = workflow.add_note(brief, args["body"], author=args.get("author") or "operator")
    except workflow.WorkflowError as exc:
        raise ToolError(str(exc)) from exc
    return {
        "note": BriefNoteSerializer(note).data,
        "brief": {"id": brief.id, "ref": brief.ref, "slug": brief.slug, "status": brief.status},
    }


def _milestone_from(args):
    ref = next((args.get(key) for key in ("ref", "id") if args.get(key) not in (None, "")), None)
    try:
        return resolve_milestone(ref)
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc


def _save_milestone(instance, args, fields):
    data = {key: args[key] for key in fields if args.get(key) is not None}
    if "project" in data:
        data["project"] = _project_from(data["project"]).pk
    serializer = MilestoneSerializer(instance, data=data, partial=instance is not None)
    if not serializer.is_valid():
        raise ToolError(json.dumps(serializer.errors))
    return {"milestone": MilestoneSerializer(serializer.save()).data}


def tool_list_milestones(args):
    params = {key: args[key] for key in ("project", "q") if args.get(key) not in (None, "")}
    if "project" in params:
        _project_from(params["project"])
    qs = filter_milestones(params)
    limit = _limit(args)
    return {"count": qs.count(), "milestones": MilestoneSerializer(qs[:limit], many=True).data}


def tool_get_milestone(args):
    return {"milestone": MilestoneSerializer(_milestone_from(args)).data}


def tool_create_milestone(args):
    return _save_milestone(None, args, ("project", "title", "milestone_date", "notes", "source"))


def tool_update_milestone(args):
    return _save_milestone(_milestone_from(args), args, ("project", "title", "milestone_date", "notes"))


def tool_delete_milestone(args):
    milestone = _milestone_from(args)
    ref, title = milestone.ref, milestone.title
    milestone.delete()
    return {"deleted": ref, "title": title}


def _log_space_from(args):
    try:
        return resolve_log_space(args.get("space"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc


def tool_list_log_spaces(args):
    qs = LogSpace.objects.visible().select_related("project")
    if project := args.get("project"):
        qs = qs.filter(project=_project_from(project))
    if not args.get("include_inactive"):
        qs = qs.filter(is_active=True)
    spaces = list(qs)
    try:
        counts = logs.stream_lengths(space.slug for space in spaces)
        opens = logs.open_failure_counts(space.slug for space in spaces)
    except logs.LogError:
        counts, opens = {}, {}
    return {"log_spaces": LogSpaceSerializer(spaces, many=True, context={"entry_counts": counts, "open_failures": opens}).data}


def tool_read_logs(args):
    space = _log_space_from(args)
    filters = {key: args[key] for key in ("severity", "appname", "function", "subfunction", "q", "date_from", "date_to")
               if args.get(key) not in (None, "")}
    if args.get("unresolved"):
        filters["unresolved"] = "1"
    try:
        result = logs.read_logs(space.slug, limit=_limit(args), **filters)
    except logs.LogError as exc:
        raise ToolError(str(exc)) from exc
    data = {
        "log_space": space.slug,
        "count": result["total"],
        "returned": len(result["entries"]),
        "complete": result["complete"],
        "entries": result["entries"],
    }
    summary = f"Log space {space.slug}: {data['returned']} of {data['count']} entries, newest first"
    if not data["complete"]:
        summary += " (stopped scanning early; narrow the filters to look further back)"
    lines = [logs.format_entry_line(entry) for entry in result["entries"]]
    return TextResult(data, "\n".join([summary + ".", *lines]))


def _tool_resolution(args, *, resolve):
    space = _log_space_from(args)
    try:
        entry = logs.resolve_entry(space.slug, args.get("entry")) if resolve else logs.unresolve_entry(space.slug, args.get("entry"))
    except logs.LogError as exc:
        raise ToolError(str(exc)) from exc
    if entry is None:
        raise ToolError("No log entry with that id.")
    return {"log_space": space.slug, "entry": entry}


def tool_resolve_log(args):
    return _tool_resolution(args, resolve=True)


def tool_unresolve_log(args):
    return _tool_resolution(args, resolve=False)


def tool_post_log(args):
    space = _log_space_from(args)
    if not space.is_active:
        raise ToolError(f"Log space '{space.slug}' is disabled.")
    if args.get("entries") is not None:
        try:
            result = logs.accept_entries(space, args["entries"])
        except logs.LogError as exc:
            raise ToolError(str(exc)) from exc
        if not result["accepted"]:
            detail = "; ".join(item["detail"] for item in result["rejected"]) or "Send at least one entry."
            raise ToolError(f"Every entry was invalid. {detail}")
        return {"log_space": space.slug, **result}
    if not args.get("log"):
        raise ToolError("`log` is required (or pass `entries`).")
    data = {key: args.get(key) for key in logs.ENTRY_FIELDS}
    if args.get("key"):
        data["key"] = args["key"]
    if "resolves" in args and args["resolves"] is not None:
        data["resolves"] = args["resolves"]
    try:
        entry = logs.append_log(space, data)
    except logs.LogError as exc:
        raise ToolError(str(exc)) from exc
    return {"log_space": space.slug, "entry": entry}


def _host_from(value):
    try:
        return resolve_host(value)
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc


def tool_list_hosts(args):
    qs = Host.objects.all()
    if not args.get("include_inactive"):
        qs = qs.filter(is_active=True)
    if q := (args.get("q") or "").strip():
        qs = qs.filter(name__icontains=q) | qs.filter(address__icontains=q) | qs.filter(description__icontains=q)
    return {"hosts": HostSerializer(qs.distinct(), many=True).data}


def _upsert_lookup(args, *, ref_key, model, resolve, serializer_class, fields, nullable=()):
    """Shared by upsert_host / upsert_service: match by `ref_key` (ID/slug/name) or `name`, else create."""
    if args.get(ref_key) not in (None, ""):
        try:
            instance = resolve(args[ref_key])
        except LookupFailed as exc:
            raise ToolError(str(exc)) from exc
    elif (args.get("name") or "").strip():
        instance = model.objects.filter(name__iexact=args["name"].strip()).first()
    else:
        raise ToolError(f"Give `{ref_key}` to update an existing {ref_key}, or `name` to create one.")
    data = {key: args[key] for key in fields if args.get(key) is not None or (key in nullable and key in args)}
    serializer = serializer_class(instance, data=data, partial=instance is not None)
    if not serializer.is_valid():
        raise ToolError(json.dumps(serializer.errors))
    row = serializer.save()
    return {ref_key: serializer_class(row).data, "created": instance is None}


def tool_upsert_host(args):
    return _upsert_lookup(
        args, ref_key="host", model=Host, resolve=resolve_host, serializer_class=HostSerializer,
        fields=("name", "address", "description", "is_active", "sort_order"),
    )


def tool_delete_host(args):
    host = _host_from(args.get("host"))
    name = host.name
    host.delete()
    return {"deleted": name}


def tool_list_guests(args):
    params = {key: args[key] for key in ("active", "host", "q") if args.get(key) not in (None, "")}
    return {"guests": GuestSerializer(filter_guests(params), many=True).data}


def tool_upsert_guest(args):
    return _upsert_lookup(
        args, ref_key="guest", model=Guest, resolve=resolve_guest, serializer_class=GuestSerializer,
        fields=("name", "vmid", "default_host", "description", "is_active", "sort_order"), nullable=("default_host",),
    )


def tool_delete_guest(args):
    try:
        guest = resolve_guest(args.get("guest"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    name = guest.name
    guest.delete()
    return {"deleted": name}


def tool_list_services(args):
    params = {key: args[key] for key in ("active", "host", "q") if args.get(key) not in (None, "")}
    return {"services": ServiceSerializer(filter_services(params), many=True).data}


def tool_upsert_service(args):
    return _upsert_lookup(
        args, ref_key="service", model=Service, resolve=resolve_service, serializer_class=ServiceSerializer,
        fields=("name", "default_host", "description", "is_active", "sort_order"), nullable=("default_host",),
    )


def _prompt_summary(prompt):
    row = prompt if "latest_version" in prompt.__dict__ else filter_prompts({}, Prompt.objects.filter(pk=prompt.pk)).get()
    applied_at = row.applied_at
    return {
        "ref": row.ref,
        "title": row.title,
        "brief_ref": row.brief.ref,
        "project": row.brief.project.ref,
        "target": row.target,
        "target_path": row.target_path,
        "latest_version": row.latest_version,
        "status": row.status,
        "applied_version": row.applied_version,
        "applied_at": applied_at.isoformat() if applied_at else None,
        "version_count": row.version_count,
        "url": reverse("prompt_detail", args=[row.ref]),
        "raw_url": reverse("prompt_raw", args=[row.ref]),
    }


def tool_create_prompt(args):
    if not (args.get("text") or "").strip() and not args.get("text"):
        raise ToolError("text is required.")
    brief = _brief_from(args)
    try:
        prompt = create_prompt(
            brief,
            title=args.get("title") or "",
            text=args.get("text") or "",
            target=args.get("target") or "",
            target_path=args.get("target_path") or "",
            change_summary=args.get("change_summary") or "",
            author=args.get("author") or "operator",
            source=args.get("source") or "",
            status=args.get("status") or "draft",
        )
    except (PromptError, SecretDetected) as exc:
        raise ToolError(str(exc)) from exc
    version = prompt.versions.select_related("prompt").get()
    return {"prompt": _prompt_summary(prompt), "version": version_public(version)}


def tool_add_prompt_version(args):
    try:
        version = resolve_prompt_version(args.get("prompt"), "latest")
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    try:
        created = add_version(
            version.prompt,
            text=args.get("text") or "",
            change_summary=args.get("change_summary") or "",
            author=args.get("author") or "operator",
            status=args.get("status") or "draft",
        )
    except (PromptError, SecretDetected) as exc:
        raise ToolError(str(exc)) from exc
    return {"version": version_public(created)}


def tool_get_prompt(args):
    try:
        version = resolve_prompt_version(args.get("prompt"), args.get("version"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    include = args.get("include_text", True)
    data = {"prompt": _prompt_summary(version.prompt), "version": version_public(version, include_text=bool(include))}
    if include is False:
        return data
    return TextResult(data, version.text)


def tool_list_prompts(args):
    params = {key: args.get(key) for key in ("brief", "project", "status", "target", "q") if args.get(key) not in (None, "")}
    if "applied" in args:
        params["applied"] = "true" if args.get("applied") else "false"
    qs = filter_prompts(params)
    limit = _limit(args)
    return {"count": qs.count(), "prompts": [_prompt_summary(prompt) for prompt in qs[:limit]]}


def tool_update_prompt_status(args):
    if not any(key in args for key in ("status", "result_summary", "changes")):
        raise ToolError("Pass status, result_summary or changes.")
    try:
        version = resolve_prompt_version(args.get("prompt"), args.get("version"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    try:
        updated = set_status(
            version,
            args.get("status"),
            result_summary=args["result_summary"] if "result_summary" in args else None,
            applied_by=args.get("applied_by") or "",
            applied_at=args.get("applied_at") or None,
            changes=args.get("changes") or (),
            author=args.get("author") or "operator",
        )
    except (PromptError, SecretDetected) as exc:
        raise ToolError(str(exc)) from exc
    linked = [entry.ref for entry in updated.changes.all()] if args.get("changes") else []
    return {"version": version_public(updated), "superseded": list(updated.auto_superseded), "changes": linked}


def tool_delete_service(args):
    try:
        service = resolve_service(args.get("service"))
    except LookupFailed as exc:
        raise ToolError(str(exc)) from exc
    name = service.name
    service.delete()
    return {"deleted": name}


HANDLERS = {
    "list_projects": tool_list_projects,
    "list_categories": tool_list_categories,
    "upsert_project": tool_upsert_project,
    "upsert_category": tool_upsert_category,
    "list_changes": tool_list_changes,
    "get_change": tool_get_change,
    "log_change": tool_log_change,
    "update_change": tool_update_change,
    "list_briefs": tool_list_briefs,
    "get_brief": tool_get_brief,
    "create_brief": tool_create_brief,
    "update_brief_status": tool_update_brief_status,
    "add_brief_note": tool_add_brief_note,
    "list_milestones": tool_list_milestones,
    "get_milestone": tool_get_milestone,
    "create_milestone": tool_create_milestone,
    "update_milestone": tool_update_milestone,
    "delete_milestone": tool_delete_milestone,
    "list_log_spaces": tool_list_log_spaces,
    "read_logs": tool_read_logs,
    "post_log": tool_post_log,
    "resolve_log": tool_resolve_log,
    "unresolve_log": tool_unresolve_log,
    "list_hosts": tool_list_hosts,
    "upsert_host": tool_upsert_host,
    "delete_host": tool_delete_host,
    "list_guests": tool_list_guests,
    "upsert_guest": tool_upsert_guest,
    "delete_guest": tool_delete_guest,
    "list_services": tool_list_services,
    "upsert_service": tool_upsert_service,
    "delete_service": tool_delete_service,
    "create_prompt": tool_create_prompt,
    "add_prompt_version": tool_add_prompt_version,
    "get_prompt": tool_get_prompt,
    "list_prompts": tool_list_prompts,
    "update_prompt_status": tool_update_prompt_status,
}


# -- JSON-RPC -------------------------------------------------------------------------


class RpcError(Exception):
    def __init__(self, code, message, http_status=200):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class TextResult:
    """A tool result whose text content is a readable rendering of its structured data."""

    def __init__(self, data, text):
        self.data = data
        self.text = text


def _tool_result(data, is_error=False):
    if isinstance(data, TextResult):
        text, data = data.text, data.data
    else:
        text = data if isinstance(data, str) else json.dumps(data, cls=DjangoJSONEncoder, indent=2)
    result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if not is_error:
        result["structuredContent"] = json.loads(json.dumps(data, cls=DjangoJSONEncoder))
    return result


def _call_tool(token, params):
    name = params.get("name")
    args = params.get("arguments") or {}
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool '{name}'.")
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "arguments must be an object.")
    if tool["write"] and not token.can_write:
        raise RpcError(FORBIDDEN, f"Tool '{name}' needs a token with the write scope.", http_status=403)
    if not tool["write"] and not token.can_read:
        raise RpcError(FORBIDDEN, f"Tool '{name}' needs a token with the read scope.", http_status=403)
    try:
        return _tool_result(HANDLERS[name](args))
    except ToolError as exc:
        return _tool_result(str(exc), is_error=True)


def _initialize(params):
    requested = (params or {}).get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "title": "LabLog", "version": SERVER_VERSION},
        "instructions": (
            "LabLog is a self-hosted changelog and work-brief tracker. "
            "Use log_change to record what changed; use briefs for ideas, backlog and decisions, "
            "adding progress notes as work happens; use create_milestone for the rare, newsworthy achievements. "
            "Every brief has a short ref like 'B-12', every change one like 'C-145' and every milestone one like "
            "'M-12' (projects: 'P-1'): pass a brief ref as `ref` to the brief tools, a "
            "milestone ref as `ref` to the milestone tools and a change ref to get_change. Machine logs from scripts "
            "live in AppLogs log spaces: list_log_spaces, then read_logs / post_log with the space's slug. Changes and briefs can name several hosts "
            "and guests: send `hosts` / `guests` lists (or a single `host` / `guest`). Use list_hosts / list_guests / "
            "list_services for known names and upsert_host / upsert_guest / upsert_service to add or update them. "
            "Use upsert_project to add a project (it needs at least one category; it gets the next P-<n> ref) and "
            "upsert_category for a category on an existing project. Use update_change to edit a change without "
            "changing its date, source or C- ref; pass a category when moving it to another project. "
            "Prompts are versioned instructions on a brief, ref I-<n> (a version is I-1 v3). "
            "create_prompt stores version 1; get_prompt returns the exact text to pass on; "
            "update_prompt_status records what Cursor reported, including applied. "
            "Text that looks like a secret is rejected and the value is not repeated. "
            "To import a prompt from a file, run manage.py add_prompt --brief B-114 --title \"...\" --file path.md, "
            "or call create_prompt with that file's text."
        ),
    }


def _dispatch(token, message):
    """Returns (response dict or None for notifications, http status)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST, "Invalid Request"), 200
    msg_id = message.get("id")
    is_notification = "id" not in message
    method = message["method"]
    params = message.get("params") or {}
    try:
        if method == "initialize":
            result = _initialize(params)
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{key: tool[key] for key in ("name", "description", "inputSchema")} for tool in TOOLS]}
        elif method == "tools/call":
            result = _call_tool(token, params)
        elif method.startswith("notifications/"):
            return None, 202
        else:
            raise RpcError(METHOD_NOT_FOUND, f"Method '{method}' not found.")
    except RpcError as exc:
        return (None if is_notification else _error(msg_id, exc.code, exc.message)), exc.http_status
    except Exception as exc:  # noqa: BLE001 - surface as a JSON-RPC error instead of an HTML 500
        return (None if is_notification else _error(msg_id, INTERNAL_ERROR, f"Internal error: {exc}")), 500
    if is_notification:
        return None, 202
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}, 200


def _error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _json(payload, status=200):
    response = JsonResponse(payload, status=status, safe=False, encoder=DjangoJSONEncoder)
    if status == 401:
        response["WWW-Authenticate"] = 'Bearer realm="lablog-mcp"'
    return response


@csrf_exempt
def mcp_endpoint(request):
    token = authenticate_request(request)
    if token is None:
        return _json(_error(None, UNAUTHORIZED, "Missing, invalid or revoked API token."), status=401)
    if not token.allow_mcp:
        return _json(_error(None, UNAUTHORIZED, "This token is not allowed to use MCP."), status=401)
    if request.method != "POST":
        response = _json(_error(None, METHOD_NOT_FOUND, "Use POST with a JSON-RPC 2.0 body."), status=405)
        response["Allow"] = "POST"
        return response
    try:
        payload = json.loads(request.body or b"")
    except (ValueError, UnicodeDecodeError):
        return _json(_error(None, PARSE_ERROR, "Parse error"), status=400)

    if isinstance(payload, list):
        if not payload:
            return _json(_error(None, INVALID_REQUEST, "Empty batch"), status=400)
        responses = [resp for resp, _status in (_dispatch(token, m) for m in payload) if resp is not None]
        return _json(responses) if responses else HttpResponse(status=202)

    response, status = _dispatch(token, payload)
    if response is None:
        return HttpResponse(status=status)
    return _json(response, status=status)
