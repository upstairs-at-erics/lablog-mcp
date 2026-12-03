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

from changelog.defaults import default_author
from changelog.api.serializers import (
    BriefDetailSerializer,
    BriefNoteSerializer,
    BriefSerializer,
    CategorySerializer,
    ChangeEntrySerializer,
    GuestSerializer,
    HostSerializer,
    ProjectSerializer,
    ServiceSerializer,
)
from changelog.models import Brief, Category, Guest, Host, Project, Service
from changelog.services import briefs as workflow
from changelog.services.filters import filter_briefs, filter_changes, filter_guests, filter_services
from changelog.services.lookups import (
    LookupFailed,
    project_filter_q,
    resolve_brief,
    resolve_change,
    resolve_guest,
    resolve_host,
    resolve_project,
    resolve_service,
)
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

STATUS_ENUM = [key for key, _ in Brief.Status.choices]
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
    "hosts": {"type": "array", "items": {"type": "string"}, "description": "Hosts as a list, e.g. ['node-1', 'node-2']; wins over `host`."},
    "guest": _names("Guest VM / LXC name, comma-separated names or a list; each snapped to a known guest (see list_guests)."),
    "guests": {"type": "array", "items": {"type": "string"}, "description": "Guests as a list, e.g. ['docker-1', 'db-1']; wins over `guest`."},
}
HOST_GUEST_FILTERS = {
    "host": _str("Entries tagged with this host (exact name or slug; entries may have several hosts)."),
    "guest": _str("Entries tagged with this guest (exact name or slug; entries may have several guests)."),
}


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


BRIEF_REF = {
    "ref": _str("Brief ref as used in conversation, e.g. 'B-12' (preferred)."),
    "id": {"type": ["integer", "string"], "description": "Brief ID, ref or slug (alternative to ref)."},
    "slug": _str("Brief slug (alternative to ref)."),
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
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "description": f"Default {DEFAULT_LIMIT}."},
            }
        ),
    },
    {
        "name": "get_change",
        "description": "Get one changelog entry by its ref (e.g. 'C-145') or ID.",
        "write": False,
        "inputSchema": _schema(
            {"ref": {"type": ["integer", "string"], "description": "Change ref as used in conversation, e.g. 'C-145', or the ID."}},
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
                "source": _str("Who logged it, e.g. 'ops-bot'."),
                "rollback_path": _str("How to undo this change."),
                "brief_id": {"type": ["integer", "string"], "description": "Brief this change belongs to: ref like 'B-12', ID or slug."},
            },
            required=["project", "title", "description"],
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
                "author": _str("Note author; defaults to LABLOG_DEFAULT_AUTHOR."),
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
            {**BRIEF_REF, "body": _str("Note text (Markdown)."), "author": _str("Defaults to LABLOG_DEFAULT_AUTHOR.")},
            required=["body"],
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
                "name": _str("Guest name, e.g. 'docker-1'. Required when creating; a new name when updating renames."),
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
                "name": _str("Service name, e.g. 'traefik'. Required when creating; a new name when updating renames."),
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
            author=args.get("author") or default_author(),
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
        note = workflow.add_note(brief, args["body"], author=args.get("author") or default_author())
    except workflow.WorkflowError as exc:
        raise ToolError(str(exc)) from exc
    return {
        "note": BriefNoteSerializer(note).data,
        "brief": {"id": brief.id, "ref": brief.ref, "slug": brief.slug, "status": brief.status},
    }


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
    "list_changes": tool_list_changes,
    "get_change": tool_get_change,
    "log_change": tool_log_change,
    "list_briefs": tool_list_briefs,
    "get_brief": tool_get_brief,
    "create_brief": tool_create_brief,
    "update_brief_status": tool_update_brief_status,
    "add_brief_note": tool_add_brief_note,
    "list_hosts": tool_list_hosts,
    "upsert_host": tool_upsert_host,
    "delete_host": tool_delete_host,
    "list_guests": tool_list_guests,
    "upsert_guest": tool_upsert_guest,
    "delete_guest": tool_delete_guest,
    "list_services": tool_list_services,
    "upsert_service": tool_upsert_service,
    "delete_service": tool_delete_service,
}


# -- JSON-RPC -------------------------------------------------------------------------


class RpcError(Exception):
    def __init__(self, code, message, http_status=200):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _tool_result(data, is_error=False):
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
            "LabLog is a homelab and project changelog and work-brief tracker. "
            "Use log_change to record what changed; use briefs for ideas, backlog and decisions, "
            "adding progress notes as work happens. Every brief has a short ref like 'B-12' and every change one "
            "like 'C-145' (projects: 'P-1'): use them in conversation, pass a brief ref as `ref` to the brief tools and a "
            "change ref to get_change. Changes and briefs can name several hosts "
            "and guests: send `hosts` / `guests` lists (or a single `host` / `guest`). Use list_hosts / list_guests / "
            "list_services for known names and upsert_host / upsert_guest / upsert_service to add or update them."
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
