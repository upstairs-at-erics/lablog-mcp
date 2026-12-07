"""Prompt pages. Reads are open; creating, editing, deleting and status changes need a login."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Q
from django.db.models.functions import Length
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from changelog.focus import get_focused_project
from changelog.forms import PromptCreateForm, PromptForm, PromptStatusForm, PromptVersionForm
from changelog.models import Prompt, PromptVersion
from changelog.services.filters import filter_prompts
from changelog.services.lookups import parse_prompt_ref
from changelog.services.markdown_render import render_markdown
from changelog.services.prompt_diff import too_large, unified_diff
from changelog.services.prompts import PromptError, add_version, create_prompt, set_status, update_prompt
from changelog.services.secret_check import SecretDetected
from changelog.views import _query_without, _scoped_params, restore_or_remember


PROMPTS_PER_PAGE = 50
PROMPT_LIST_KEYS = ["q", "status", "applied", "brief", "target"]
RENDER_CACHE = "prompt-render:{sha}"


def prompts_for_brief(brief):
    """Prompts on a brief, with version facts and the latest version's text for the copy box."""
    prompts = list(brief.prompts.with_version_state())
    clauses = [
        Q(prompt_id=prompt.pk, number=prompt.latest_version) for prompt in prompts if prompt.latest_version
    ]
    versions = []
    if clauses:
        wanted = clauses[0]
        for clause in clauses[1:]:
            wanted |= clause
        versions = PromptVersion.objects.filter(wanted)
    by_prompt = {version.prompt_id: version for version in versions}
    for prompt in prompts:
        prompt.latest = by_prompt.get(prompt.pk)
    return prompts


def _prompt_from_ref(ref):
    parsed = parse_prompt_ref(ref)
    if not parsed:
        raise Http404("No prompt with that ref.")
    prompt = get_object_or_404(Prompt.objects.select_related("brief__project"), pk=parsed[0])
    return prompt, parsed[1]


def _version(prompt, number):
    version = prompt.versions.filter(number=number).first()
    if version is None:
        raise Http404(f"{prompt.ref} has no version {number}.")
    return version


def _service_error(form, exc, field="text"):
    if isinstance(exc, SecretDetected):
        form.add_error(field if field in form.fields else None, str(exc))
    else:
        form.add_error(None, str(exc))


def prompt_list(request):
    if restored := restore_or_remember(request, "prompts", PROMPT_LIST_KEYS):
        return restored
    project = get_focused_project(request)
    params = _scoped_params(request, project)
    page = Paginator(filter_prompts(params), PROMPTS_PER_PAGE).get_page(request.GET.get("page"))
    filters = {key: request.GET.get(key, "") for key in PROMPT_LIST_KEYS}
    return render(
        request,
        "changelog/prompt_list.html",
        {
            "project": project,
            "page": page,
            "filters": filters,
            "statuses": PromptVersion.Status.choices,
            "filtered": any(filters.values()),
            "page_query": _query_without(request, "page"),
        },
    )


@login_required
def prompt_create(request):
    brief = None
    if slug := request.GET.get("brief") or request.POST.get("brief"):
        from changelog.models import Brief

        brief = Brief.objects.select_related("project").filter(slug=slug).first()
    form = PromptCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if brief is None:
            form.add_error(None, "Choose a brief to attach this prompt to.")
        else:
            data = form.cleaned_data
            try:
                prompt = create_prompt(
                    brief,
                    title=data["title"],
                    text=data["text"],
                    target=data["target"],
                    target_path=data["target_path"],
                    change_summary=data["change_summary"],
                    author=data["author"],
                    source=data["source"],
                    status=data["status"],
                )
            except (PromptError, SecretDetected) as exc:
                _service_error(form, exc)
            else:
                messages.success(request, f"Prompt {prompt.ref} saved.")
                return redirect("prompt_detail", prompt.ref)
    return render(request, "changelog/prompt_form.html", {"form": form, "brief": brief, "creating": True})


def prompt_detail(request, ref):
    prompt, number = _prompt_from_ref(ref)
    if number:
        return redirect("prompt_version_detail", prompt.ref, number)
    if ref != prompt.ref:
        return redirect("prompt_detail", prompt.ref)
    prompt = Prompt.objects.with_version_state().select_related("brief__project").get(pk=prompt.pk)
    versions = list(prompt.versions.defer("text").annotate(text_chars=Length("text")))
    latest = versions[-1] if versions else None
    if latest:
        latest = prompt.versions.get(pk=latest.pk)
    return render(
        request,
        "changelog/prompt_detail.html",
        {"prompt": prompt, "versions": versions, "latest": latest, "version_form": _version_form(latest)},
    )


def _version_form(latest):
    initial = {"text": latest.text, "author": latest.author} if latest else {"author": "operator"}
    return PromptVersionForm(initial=initial)


@login_required
def prompt_edit(request, ref):
    prompt, number = _prompt_from_ref(ref)
    if number or ref != prompt.ref:
        return redirect("prompt_edit", prompt.ref)
    form = PromptForm(request.POST or None, initial={"title": prompt.title, "target": prompt.target, "target_path": prompt.target_path})
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            update_prompt(prompt, title=data["title"], target=data["target"], target_path=data["target_path"])
        except (PromptError, SecretDetected) as exc:
            _service_error(form, exc, "title")
        else:
            messages.success(request, "Prompt saved.")
            return redirect("prompt_detail", prompt.ref)
    return render(request, "changelog/prompt_form.html", {"form": form, "prompt": prompt, "brief": prompt.brief, "creating": False})


@login_required
@require_POST
def prompt_delete(request, ref):
    prompt, _number = _prompt_from_ref(ref)
    title = prompt.title
    prompt.delete()
    messages.success(request, f"Deleted prompt “{title}” and all of its versions.")
    return redirect("prompt_list")


@login_required
def prompt_version_add(request, ref):
    prompt, number = _prompt_from_ref(ref)
    if number:
        return redirect("prompt_version_add", prompt.ref)
    latest = prompt.versions.order_by("-number").first()
    form = PromptVersionForm(request.POST or None, initial={"text": latest.text if latest else "", "author": "operator"})
    modal = request.headers.get("X-Prompt-Modal") == "1"
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            version = add_version(
                prompt,
                text=data["text"],
                change_summary=data["change_summary"],
                author=data["author"],
                status=data["status"],
            )
        except (PromptError, SecretDetected) as exc:
            _service_error(form, exc)
        else:
            if modal:
                return JsonResponse({"ok": True, "url": reverse("prompt_version_detail", args=[prompt.ref, version.number])})
            messages.success(request, f"{version.ref} saved.")
            return redirect("prompt_version_detail", prompt.ref, version.number)
    if modal and request.method == "POST":
        return JsonResponse({"ok": False, "error": " ".join(str(item) for items in form.errors.values() for item in items)}, status=400)
    return render(request, "changelog/prompt_version_form.html", {"form": form, "prompt": prompt})


def prompt_version_detail(request, ref, number):
    prompt, ref_number = _prompt_from_ref(ref)
    if ref != prompt.ref or ref_number not in (None, number):
        return redirect("prompt_version_detail", prompt.ref, number)
    version = _version(prompt, number)
    previous = prompt.versions.filter(number__lt=number).order_by("-number").only("number").first()
    changes = version.changes.select_related("project", "category").order_by("-entry_date", "-id")
    form = None
    if request.user.is_authenticated:
        form = PromptStatusForm(initial={
            "status": version.status,
            "result_summary": version.result_summary,
            "applied_by": version.applied_by,
        })
    return render(
        request,
        "changelog/prompt_version_detail.html",
        {"prompt": prompt, "version": version, "previous": previous, "changes": changes, "form": form},
    )


def _raw_response(version, request):
    response = HttpResponse(version.text, content_type="text/plain; charset=utf-8")
    filename = f"{version.prompt.ref}-v{version.number}.md"
    disposition = "attachment" if request.GET.get("download") else "inline"
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Prompt-Ref"] = version.prompt.ref
    response["X-Prompt-Version"] = str(version.number)
    response["X-Prompt-Sha256"] = version.text_sha256
    response["ETag"] = f'"{version.text_sha256}"'
    response["Cache-Control"] = "no-cache"
    return response


def prompt_version_raw(request, ref, number):
    prompt, _ref_number = _prompt_from_ref(ref)
    return _raw_response(_version(prompt, number), request)


def prompt_raw(request, ref):
    prompt, number = _prompt_from_ref(ref)
    if number:
        return redirect("prompt_version_raw", prompt.ref, number)
    latest = prompt.versions.order_by("-number").first()
    if latest is None:
        raise Http404(f"{prompt.ref} has no versions.")
    return _raw_response(latest, request)


def prompt_version_rendered(request, ref, number):
    prompt, _ref_number = _prompt_from_ref(ref)
    version = _version(prompt, number)
    key = RENDER_CACHE.format(sha=version.text_sha256)
    html = cache.get(key)
    if html is None:
        html = str(render_markdown(version.text))
        cache.set(key, html)
    return HttpResponse(html)


def _wants_json(request):
    return "application/json" in request.headers.get("Accept", "") or request.headers.get("X-Requested-With") == "fetch"


def _status_json(version):
    row = Prompt.objects.with_version_state().get(pk=version.prompt_id)
    applied_at = row.applied_at
    return {
        "ok": True,
        "status": version.status,
        "status_label": version.get_status_display(),
        "applied_version": row.applied_version,
        "applied_at": applied_at.isoformat() if applied_at else None,
    }


@login_required
@require_POST
def prompt_version_status(request, ref, number):
    prompt, _ref_number = _prompt_from_ref(ref)
    version = _version(prompt, number)
    form = PromptStatusForm(request.POST)
    wants_json = _wants_json(request)
    if form.is_valid():
        data = form.cleaned_data
        changes = [part.strip() for part in data["changes"].split(",") if part.strip()]
        try:
            version = set_status(
                version,
                data["status"],
                result_summary=data["result_summary"],
                applied_by=data["applied_by"],
                changes=changes,
                author=data["applied_by"] or "operator",
            )
        except (PromptError, SecretDetected) as exc:
            if wants_json:
                return JsonResponse({"ok": False, "error": str(exc)}, status=400)
            messages.error(request, str(exc))
        else:
            if wants_json:
                return JsonResponse(_status_json(version))
            messages.success(request, f"{version.ref} updated.")
    elif wants_json:
        error = " ".join(str(item) for items in form.errors.values() for item in items)
        return JsonResponse({"ok": False, "error": error or "Could not update that version."}, status=400)
    else:
        messages.error(request, "Could not update that version.")
    return redirect("prompt_version_detail", prompt.ref, number)


def prompt_diff(request, ref):
    prompt, _number = _prompt_from_ref(ref)
    numbers = list(prompt.versions.order_by("number").values_list("number", flat=True))
    if len(numbers) < 2:
        return render(request, "changelog/prompt_diff.html", {"prompt": prompt, "empty": True, "numbers": numbers})
    latest = numbers[-1]
    previous = numbers[-2]
    try:
        from_number = int(request.GET.get("from") or previous)
        to_number = int(request.GET.get("to") or latest)
    except ValueError as exc:
        raise Http404("Version numbers must be integers.") from exc
    left = _version(prompt, from_number)
    right = _version(prompt, to_number)
    if request.GET.get("format") == "text":
        rows, _stats = unified_diff(left.text, right.text, f"{prompt.ref} v{left.number}", f"{prompt.ref} v{right.number}")
        body = "\n".join(row["text"] for row in rows) + "\n"
        response = HttpResponse(body, content_type="text/plain; charset=utf-8")
        response["X-Content-Type-Options"] = "nosniff"
        return response
    large = too_large(left.text, right.text)
    rows, stats = ([], {"added": None, "removed": None}) if large else unified_diff(
        left.text, right.text, f"{prompt.ref} v{left.number}", f"{prompt.ref} v{right.number}"
    )
    return render(
        request,
        "changelog/prompt_diff.html",
        {
            "prompt": prompt,
            "left": left,
            "right": right,
            "rows": rows,
            "stats": stats,
            "large": large,
            "numbers": numbers,
            "empty": False,
        },
    )
