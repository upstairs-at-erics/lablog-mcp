"""
Idempotent import of legacy data into LabLog:

* Shipnote SQLite (`projects`, `categories`, `posts`) → Project / Category / ChangeEntry, `external_ref="shipnote:<post id>"`.
* Lab Master Change Sheet CSV → ChangeEntry, `external_ref="changes-csv:<hash>"`.
* Lab Briefs / Selfhost App Briefs CSV → Brief, `external_ref="briefs-csv:<id or hash>"`.

Column names are matched loosely (case, spaces and punctuation ignored, common synonyms) because the
source sheets have drifted over time. Re-running is safe: existing rows are updated only when a field
actually changed, otherwise skipped.
"""

import csv
import hashlib
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone

from django.utils import timezone
from django.utils.text import slugify

from changelog.models import Brief, Category, ChangeEntry, Project, unique_slug

CHANGE_COLUMNS = {
    "date": ["date", "entrydate", "changedate", "when", "day", "timestamp", "created", "createdat"],
    "project_category": ["projectcategory", "projectcat", "area"],
    "project": ["project", "app", "application", "system"],
    "category": ["category", "cat", "type", "kind", "tag"],
    "title": ["title", "summary", "change", "subject", "headline", "name"],
    "description": ["description", "details", "detail", "notes", "body", "content", "what", "changedescription"],
    "guest": ["guest", "vm", "lxc", "container", "ct", "guestvm"],
    "host": ["host", "hostname", "node", "server", "machine"],
    "service": ["service", "services", "component"],
    "source": ["source", "by", "author", "who", "loggedby"],
    "rollback_path": ["rollback", "rollbackpath", "undo", "revert", "backout"],
    "id": ["id", "ref", "reference", "changeid"],
}

BRIEF_COLUMNS = {
    "id": ["id", "ref", "reference", "briefid", "key"],
    "title": ["title", "brief", "idea", "name", "summary", "subject", "task"],
    "project": ["project", "app", "application", "system", "projectapp"],
    "status": ["status", "state", "stage"],
    "priority": ["priority", "prio", "importance", "urgency"],
    "description": ["description", "details", "detail", "notes", "body", "content", "context"],
    "rationale": ["rationale", "why", "whyitmatters", "justification"],
    "rejection_reason": ["rejectionreason", "rejectedreason", "reason", "whyrejected", "rejection", "decision"],
    "guest": ["guest", "vm", "lxc", "container"],
    "host": ["host", "hostname", "node", "server"],
    "service": ["service", "services", "component"],
    "source": ["source", "sourcebot", "bot", "by", "author", "who", "raisedby", "requestedby"],
    "date": ["dateadded", "date", "created", "createdat", "raised", "added"],
    "completed": ["datedone", "donedate", "completed", "completedat", "datecompleted", "finished"],
}

STATUS_SYNONYMS = {
    "idea": "idea", "ideas": "idea", "proposed": "idea", "proposal": "idea", "new": "idea", "suggestion": "idea",
    "later": "idea", "someday": "idea",
    "queued": "queued", "queue": "queued", "todo": "queued", "to do": "queued", "backlog": "queued",
    "planned": "queued", "next": "queued", "ready": "queued", "approved": "queued", "pending": "queued",
    "in progress": "in_progress", "in_progress": "in_progress", "inprogress": "in_progress", "wip": "in_progress",
    "doing": "in_progress", "started": "in_progress", "active": "in_progress", "working": "in_progress",
    "blocked": "blocked", "on hold": "blocked", "waiting": "blocked", "paused": "blocked", "stalled": "blocked",
    "done": "done", "complete": "done", "completed": "done", "shipped": "done", "closed": "done",
    "finished": "done", "deployed": "done", "implemented": "done", "resolved": "done",
    "rejected": "rejected", "won't do": "rejected", "wont do": "rejected", "wontfix": "rejected",
    "won't fix": "rejected", "declined": "rejected", "cancelled": "rejected", "canceled": "rejected",
    "dropped": "rejected", "abandoned": "rejected",
}
PRIORITY_SYNONYMS = {
    "low": "low", "p3": "low", "minor": "low", "nice to have": "low", "someday": "low",
    "medium": "medium", "med": "medium", "normal": "medium", "p2": "medium", "moderate": "medium",
    "high": "high", "p1": "high", "important": "high", "major": "high",
    "urgent": "urgent", "critical": "urgent", "p0": "urgent", "asap": "urgent", "blocker": "urgent",
}

DATE_FORMATS = [
    "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y",
    "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%d %b %y",
]


@dataclass
class ImportStats:
    created: Counter = field(default_factory=Counter)
    updated: Counter = field(default_factory=Counter)
    skipped: Counter = field(default_factory=Counter)
    warnings: list = field(default_factory=list)

    def summary_rows(self):
        kinds = sorted(set(self.created) | set(self.updated) | set(self.skipped))
        return [(kind, self.created[kind], self.updated[kind], self.skipped[kind]) for kind in kinds]


def _norm(header):
    return re.sub(r"[^a-z0-9]", "", (header or "").lower())


def map_columns(headers, spec):
    """{canonical name: actual header} for the headers present, first synonym match wins."""
    normalised = {_norm(h): h for h in headers if h}
    found = {}
    for canonical, synonyms in spec.items():
        for synonym in synonyms:
            if synonym in normalised and normalised[synonym] not in found.values():
                found[canonical] = normalised[synonym]
                break
    return found


def parse_date(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and re.fullmatch(r"\d{9,13}(\.\d+)?", value.strip())):
        seconds = float(value)
        if seconds > 1e11:
            seconds /= 1000
        return timezone.localtime(datetime.fromtimestamp(seconds, tz=dt_timezone.utc)).date()
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if timezone.is_aware(parsed):
            return timezone.localtime(parsed).date()
        return parsed.date()
    except ValueError:
        pass
    head = text.split("T")[0].split(" ")[0] if re.match(r"^\d{4}-\d{2}-\d{2}", text) else text
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(head, fmt).date()
        except ValueError:
            continue
    return None


def map_status(value):
    text = (value or "").strip().lower().replace("’", "'")
    if not text:
        return "idea"
    return STATUS_SYNONYMS.get(text) or STATUS_SYNONYMS.get(text.replace("_", " ")) or STATUS_SYNONYMS.get(text.replace("-", " "))


def map_priority(value):
    text = (value or "").strip().lower()
    if not text:
        return "medium"
    return PRIORITY_SYNONYMS.get(text)


def _hash(*parts):
    joined = "\x1f".join(re.sub(r"\s+", " ", str(p or "")).strip().lower() for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:20]


TITLE_LIMIT = 120


def _sheet_datetime(value):
    """A sheet date (YYYY-MM-DD or UK) as an aware local-midnight datetime, or None."""
    parsed = parse_date(value)
    return timezone.make_aware(datetime.combine(parsed, datetime.min.time())) if parsed else None


def _title_from(description, limit=TITLE_LIMIT):
    first = next((line.strip() for line in (description or "").splitlines() if line.strip()), "")
    first = re.sub(r"^[#*\-\s]+", "", first)
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def _apply(obj, values):
    """Set changed attributes; returns True when anything differed."""
    changed = False
    for key, value in values.items():
        if getattr(obj, key) != value:
            setattr(obj, key, value)
            changed = True
    return changed


class LegacyImporter:
    def __init__(self, *, default_project="homelab"):
        self.stats = ImportStats()
        self.default_project_ref = default_project
        self._projects = {}
        self._categories = {}

    # -- shared lookups ---------------------------------------------------------------

    def project(self, name, *, color=None, description="", slug=None):
        name = (name or "").strip()
        if not name:
            return self.default_project()
        key = name.lower()
        if key in self._projects:
            return self._projects[key]
        match = (
            Project.objects.filter(name__iexact=name).first()
            or Project.objects.filter(slug=slug or slugify(name)).first()
        )
        if match is None:
            match = Project(name=name, slug=unique_slug(Project, slug or name, max_length=120), description=description or "")
            if color and re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                match.color = color
            match.sort_order = (Project.objects.order_by("-sort_order").values_list("sort_order", flat=True).first() or 0) + 10
            match.save()
            self.stats.created["project"] += 1
        self._projects[key] = match
        return match

    def default_project(self):
        ref = self.default_project_ref
        found = Project.objects.filter(slug=ref).first() or Project.objects.filter(name__iexact=ref).first()
        if found is None:
            found = self.project(ref)
        return found

    def category(self, project, name, *, color=None):
        name = (name or "").strip()
        if not name:
            return None
        key = (project.pk, name.lower())
        if key in self._categories:
            return self._categories[key]
        match = (
            Category.objects.filter(project=project, name__iexact=name).first()
            or Category.objects.filter(project=project, slug=slugify(name)).first()
        )
        if match is None:
            match = Category(project=project, name=name)
            if color and re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                match.color = color
            match.sort_order = (project.categories.order_by("-sort_order").values_list("sort_order", flat=True).first() or 0) + 10
            match.save()
            self.stats.created["category"] += 1
        self._categories[key] = match
        return match

    def _upsert_change(self, external_ref, values):
        existing = ChangeEntry.objects.filter(external_ref=external_ref).first()
        if existing is None:
            ChangeEntry.objects.create(external_ref=external_ref, **values)
            self.stats.created["change"] += 1
        elif _apply(existing, values):
            existing.save()
            self.stats.updated["change"] += 1
        else:
            self.stats.skipped["change"] += 1

    # -- Shipnote ---------------------------------------------------------------------

    def import_shipnote(self, path):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = {"projects", "posts"} - tables
            if missing:
                raise ValueError(f"{path} is missing table(s): {', '.join(sorted(missing))}")
            projects = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM projects")}
            categories = {}
            if "categories" in tables:
                categories = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM categories")}
            posts = [dict(row) for row in conn.execute("SELECT * FROM posts ORDER BY id")]
        finally:
            conn.close()

        project_map = {}
        for pid, row in projects.items():
            name = row.get("name") or row.get("title") or f"Shipnote project {pid}"
            project_map[pid] = self.project(
                name, color=row.get("color") or row.get("colour"), description=row.get("description") or "", slug=row.get("slug")
            )

        for post in posts:
            project = project_map.get(post.get("project_id")) or self.default_project()
            category = None
            cat_row = categories.get(post.get("category_id"))
            if cat_row:
                cat_project = project_map.get(cat_row.get("project_id"), project)
                if cat_project.pk != project.pk:
                    cat_project = project
                category = self.category(cat_project, cat_row.get("name") or cat_row.get("title"), color=cat_row.get("color"))
            body = post.get("content") or post.get("body") or post.get("description") or post.get("text") or ""
            title = (post.get("title") or "").strip() or _title_from(body) or f"Shipnote post {post['id']}"
            entry_date = None
            for key in ("published_at", "date", "entry_date", "created_at", "created", "updated_at"):
                entry_date = parse_date(post.get(key))
                if entry_date:
                    break
            if entry_date is None:
                self.stats.warnings.append(f"shipnote post {post['id']}: no usable date, using today")
                entry_date = timezone.localdate()
            self._upsert_change(
                f"shipnote:{post['id']}",
                {
                    "project": project,
                    "category": category,
                    "entry_date": entry_date,
                    "title": title[:200],
                    "description": body.strip(),
                    "source": (post.get("author") or post.get("source") or "Shipnote").strip()[:120],
                },
            )

    # -- CSVs -------------------------------------------------------------------------

    @staticmethod
    def _read_csv(path):
        # Not csv.Sniffer: it misreads RFC 4180 escaped quotes (`"2.5"" SATA bay"`) and shifts columns.
        with open(path, newline="", encoding="utf-8-sig") as handle:
            header = handle.readline()
            handle.seek(0)
            delimiter = max(",;\t", key=header.count) if header.count(",") == 0 else ","
            reader = csv.DictReader(handle, dialect="excel", delimiter=delimiter)
            rows = [row for row in reader if any((v or "").strip() for v in row.values() if isinstance(v, str))]
            return reader.fieldnames or [], rows

    def _split_project_category(self, value):
        """'Homelab / Networking', 'Homelab - Networking', 'Homelab: Networking' or just 'Homelab'."""
        parts = re.split(r"\s*(?:/|>|:|\|| - | – )\s*", (value or "").strip(), maxsplit=1)
        return (parts[0], parts[1] if len(parts) > 1 else "")

    def import_changes_csv(self, path):
        headers, rows = self._read_csv(path)
        cols = map_columns(headers, CHANGE_COLUMNS)
        if "description" not in cols and "title" not in cols:
            raise ValueError(f"{path}: needs a Description or Title column (found: {', '.join(headers)})")
        get = lambda row, key: (row.get(cols[key]) or "").strip() if key in cols else ""  # noqa: E731

        for number, row in enumerate(rows, start=2):
            project_name, category_name = get(row, "project"), get(row, "category")
            if "project_category" in cols:
                combined_project, combined_category = self._split_project_category(get(row, "project_category"))
                project_name = project_name or combined_project
                category_name = category_name or combined_category
            project = self.project(project_name) if project_name else self.default_project()
            category = self.category(project, category_name) if category_name else None
            description = get(row, "description")
            title = get(row, "title") or _title_from(description) or f"Change (row {number})"
            if len(title) > TITLE_LIMIT and "\n" not in title and not description:
                description = title
                title = _title_from(title)
            entry_date = parse_date(get(row, "date"))
            if entry_date is None:
                self.stats.warnings.append(f"{path} row {number}: no usable date, using today")
                entry_date = timezone.localdate()
            if source_id := get(row, "id"):
                ref = f"changes-csv:id:{source_id}"
            else:
                raw_date = get(row, "date")
                ref = "changes-csv:" + _hash(raw_date, project.name, title, description, get(row, "host"), get(row, "guest"), get(row, "service"))
            self._upsert_change(
                ref,
                {
                    "project": project,
                    "category": category,
                    "entry_date": entry_date,
                    "title": title[:200],
                    "description": "" if description == title else description,
                    "guest": get(row, "guest")[:120],
                    "host": get(row, "host")[:120],
                    "service": get(row, "service")[:120],
                    "source": get(row, "source")[:120],
                    "rollback_path": get(row, "rollback_path")[:500],
                },
            )

    def import_briefs_csv(self, path):
        headers, rows = self._read_csv(path)
        cols = map_columns(headers, BRIEF_COLUMNS)
        if "title" not in cols:
            raise ValueError(f"{path}: needs a Title/Brief/Idea column (found: {', '.join(headers)})")
        get = lambda row, key: (row.get(cols[key]) or "").strip() if key in cols else ""  # noqa: E731

        for number, row in enumerate(rows, start=2):
            title = get(row, "title")
            if not title:
                self.stats.skipped["brief (no title)"] += 1
                continue
            project = self.project(get(row, "project")) if get(row, "project") else self.default_project()
            status = map_status(get(row, "status"))
            if status is None:
                self.stats.warnings.append(f"{path} row {number}: unknown status '{get(row, 'status')}', using idea")
                status = "idea"
            priority = map_priority(get(row, "priority"))
            if priority is None:
                self.stats.warnings.append(f"{path} row {number}: unknown priority '{get(row, 'priority')}', using medium")
                priority = "medium"
            reason = get(row, "rejection_reason")
            if status == "rejected" and not reason:
                reason = "Rejected (no reason recorded in the source sheet)."
            source_id = get(row, "id")
            ref = f"briefs-csv:id:{source_id}" if source_id else "briefs-csv:" + _hash(project.name, title)
            values = {
                "project": project,
                "title": title[:200],
                "status": status,
                "priority": priority,
                "description": get(row, "description"),
                "rationale": get(row, "rationale"),
                "rejection_reason": reason,
                "guest": get(row, "guest")[:120],
                "host": get(row, "host")[:120],
                "service": get(row, "service")[:120],
                "source": get(row, "source")[:120],
            }
            # Sheet dates win over the automatic stamps; written with update() so save() can't overwrite them.
            dates = {}
            if added := _sheet_datetime(get(row, "date")):
                dates["created_at"] = added
            if status == "done" and (done := _sheet_datetime(get(row, "completed"))):
                dates["completed_at"] = done
            existing = Brief.objects.filter(external_ref=ref).first()
            if existing is None:
                brief = Brief.objects.create(external_ref=ref, **values)
                if dates:
                    Brief.objects.filter(pk=brief.pk).update(**dates)
                self.stats.created["brief"] += 1
                continue
            changed = _apply(existing, values)
            if changed:
                existing.save()
            stale_dates = {key: value for key, value in dates.items() if getattr(existing, key) != value}
            if stale_dates:
                Brief.objects.filter(pk=existing.pk).update(**stale_dates)
            if changed or stale_dates:
                self.stats.updated["brief"] += 1
            else:
                self.stats.skipped["brief"] += 1

