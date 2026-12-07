"""
Prompts attached to a brief: create one, add an immutable version, and move a version's status.

Web, API and MCP all go through here so the secret check and the applied rules stay in one place.
"""

import hashlib
from datetime import datetime

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from changelog.models import Brief, Prompt, PromptVersion
from changelog.services.lookups import LookupFailed, resolve_change
from changelog.services.secret_check import ensure_clean


RESULT_MAX = 20000
SUMMARY_MAX = 500


class PromptError(ValueError):
    """A prompt workflow problem; the message is fit to show the caller."""


def normalise_text(text):
    """Newlines become `\\n`. Empty, whitespace-only, NUL and over-long text are rejected. Nothing else is rewritten."""
    if text is None:
        text = ""
    if not isinstance(text, str):
        raise PromptError("Prompt text must be a string.")
    if "\x00" in text:
        raise PromptError("Prompt text cannot contain NUL bytes.")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise PromptError("Prompt text is required.")
    limit = settings.LABLOG_PROMPT_MAX_CHARS
    if len(text) > limit:
        raise PromptError(f"Prompt text is too long ({limit} characters at most).")
    return text


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _limit(value, maximum, label):
    value = value or ""
    if len(value) > maximum:
        raise PromptError(f"{label} is too long ({maximum} characters at most).")
    return value


def _check_fields(**fields):
    ensure_clean(**fields)


def _touch(prompt):
    now = timezone.now()
    Prompt.objects.filter(pk=prompt.pk).update(updated_at=now)
    Brief.objects.filter(pk=prompt.brief_id).update(updated_at=now)


def create_prompt(brief, *, title, text, target="", target_path="", change_summary="", author="operator", source="", status="draft"):
    """Create a prompt and its first version in one transaction."""
    title = (title or "").strip()
    if not title:
        raise PromptError("Title is required.")
    title = _limit(title, 200, "Title")
    target = _limit(target or "", 200, "Target")
    target_path = _limit(target_path or "", 300, "Target path")
    change_summary = _limit(change_summary or "", SUMMARY_MAX, "Change summary")
    author = author or "operator"
    if status not in PromptVersion.Status.values:
        raise PromptError(f"Unknown status '{status}'.")
    body = normalise_text(text)
    _check_fields(title=title, text=body, target=target, target_path=target_path, change_summary=change_summary)
    now = timezone.now()
    with transaction.atomic():
        prompt = Prompt.objects.create(
            brief=brief, title=title, target=target, target_path=target_path, source=source or ""
        )
        version = PromptVersion(
            prompt=prompt,
            text=body,
            text_sha256=_sha(body),
            change_summary=change_summary,
            author=author,
            status=status,
            status_updated_at=now,
        )
        if status == PromptVersion.Status.SENT:
            version.sent_at = now
        if status == PromptVersion.Status.APPLIED:
            version.applied_at = now
            version.applied_by = author
        version.save()
        _touch(prompt)
    return prompt


def add_version(prompt, *, text, change_summary="", author="operator", status="draft"):
    """Append the next immutable version. Identical text to the latest version is rejected."""
    if status not in PromptVersion.Status.values:
        raise PromptError(f"Unknown status '{status}'.")
    change_summary = _limit(change_summary or "", SUMMARY_MAX, "Change summary")
    author = author or "operator"
    body = normalise_text(text)
    _check_fields(text=body, change_summary=change_summary)
    digest = _sha(body)
    latest = prompt.versions.order_by("-number").only("text_sha256", "number").first()
    if latest and latest.text_sha256 == digest:
        raise PromptError("identical to the latest version")
    now = timezone.now()
    with transaction.atomic():
        version = PromptVersion(
            prompt=prompt,
            text=body,
            text_sha256=digest,
            change_summary=change_summary,
            author=author,
            status=PromptVersion.Status.DRAFT,
            status_updated_at=now,
        )
        version.save()
        if status != PromptVersion.Status.DRAFT:
            version = set_status(version, status, author=author)
        else:
            _touch(prompt)
    return version


def _parse_applied_at(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = parse_datetime(str(value).strip().replace("Z", "+00:00"))
        if parsed is None:
            raise PromptError("applied_at must be an ISO-8601 timestamp.")
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    if parsed > timezone.now():
        raise PromptError("applied_at cannot be in the future.")
    return parsed


def _link_change(change, version):
    brief = version.prompt.brief
    if change.brief_id and change.brief_id != brief.pk:
        raise PromptError("that prompt belongs to a different brief")
    if change.project_id != brief.project_id:
        raise PromptError(
            f"Brief '{brief.ref}' belongs to {brief.project.name}, not {change.project.name}. "
            "Clear the prompt version or link a prompt on a brief in the new project."
        )
    if not change.brief_id:
        change.brief = brief
    change.prompt_version = version
    change.save()


def set_status(version, status=None, *, result_summary=None, applied_by="", applied_at=None, changes=(), author="operator"):
    """
    Move a version between draft, sent and superseded, or mark it applied.

    Applied is terminal. Applying supersedes older draft or sent versions, links the given changes, and
    does not move applied_at if this version is already applied.
    """
    version = PromptVersion.objects.select_related("prompt__brief__project").get(pk=version.pk)
    new_status = version.status if status in (None, "") else status
    if new_status not in PromptVersion.Status.values:
        raise PromptError(f"Unknown status '{new_status}'.")
    if version.status == PromptVersion.Status.APPLIED and new_status != PromptVersion.Status.APPLIED:
        raise PromptError(f"{version.ref} is applied; applied versions keep their status for history.")
    if result_summary is not None:
        result_summary = _limit(result_summary, RESULT_MAX, "Result summary")
        _check_fields(result_summary=result_summary)
    applied_moment = None
    if new_status == PromptVersion.Status.APPLIED and version.status != PromptVersion.Status.APPLIED:
        applied_moment = _parse_applied_at(applied_at) if applied_at else timezone.now()
    linked = []
    for ref in changes:
        try:
            linked.append(resolve_change(ref))
        except LookupFailed as exc:
            raise PromptError(str(exc)) from exc
    now = timezone.now()
    with transaction.atomic():
        for change in linked:
            _link_change(change, version)
        updates = {}
        if result_summary is not None:
            updates["result_summary"] = result_summary
        if new_status != version.status:
            updates["status"] = new_status
            updates["status_updated_at"] = now
        if new_status == PromptVersion.Status.SENT and not version.sent_at:
            updates["sent_at"] = version.sent_at or now
        superseded = []
        if new_status == PromptVersion.Status.APPLIED and version.status != PromptVersion.Status.APPLIED:
            updates["applied_at"] = applied_moment
            updates["applied_by"] = applied_by or author or "operator"
            superseded = list(
                PromptVersion.objects.filter(
                    prompt_id=version.prompt_id,
                    number__lt=version.number,
                    status__in=(PromptVersion.Status.DRAFT, PromptVersion.Status.SENT),
                ).values_list("number", flat=True)
            )
            PromptVersion.objects.filter(
                prompt_id=version.prompt_id, number__in=superseded
            ).update(status=PromptVersion.Status.SUPERSEDED, status_updated_at=now)
        if updates:
            PromptVersion.objects.filter(pk=version.pk).update(**updates)
        _touch(version.prompt)
    version.refresh_from_db()
    version.auto_superseded = superseded
    return version


def update_prompt(prompt, *, title, target="", target_path=""):
    """Edit the prompt's label and target. Version text is never changed here."""
    title = (title or "").strip()
    if not title:
        raise PromptError("Title is required.")
    title = _limit(title, 200, "Title")
    target = _limit(target or "", 200, "Target")
    target_path = _limit(target_path or "", 300, "Target path")
    _check_fields(title=title, target=target, target_path=target_path)
    prompt.title = title
    prompt.target = target
    prompt.target_path = target_path
    prompt.save()
    _touch(prompt)
    return prompt


def summary(prompt):
    """Facts for lists and the brief page. Does not load version text."""
    row = Prompt.objects.with_version_state().get(pk=prompt.pk)
    applied_at = row.applied_at
    return {
        "ref": row.ref,
        "title": row.title,
        "target": row.target,
        "target_path": row.target_path,
        "source": row.source,
        "latest_version": row.latest_version,
        "status": row.status,
        "applied_version": row.applied_version,
        "applied_at": applied_at.isoformat() if applied_at else None,
        "version_count": row.version_count,
    }


def version_public(version, *, include_text=False):
    """Version facts for the API and MCP. `text` is included only when asked."""
    chars = getattr(version, "text_chars", None)
    if chars is None:
        chars = len(version.text or "")
    applied_at = version.applied_at
    sent_at = version.sent_at
    data = {
        "ref": version.ref,
        "number": version.number,
        "status": version.status,
        "author": version.author,
        "change_summary": version.change_summary,
        "chars": chars,
        "sha256": version.text_sha256,
        "created_at": version.created_at.isoformat() if version.created_at else None,
        "sent_at": sent_at.isoformat() if sent_at else None,
        "applied_at": applied_at.isoformat() if applied_at else None,
        "applied_by": version.applied_by,
        "result_summary": version.result_summary,
        "raw_url": reverse("prompt_version_raw", args=[version.prompt.ref, version.number]),
    }
    if include_text:
        data["text"] = version.text
    return data
