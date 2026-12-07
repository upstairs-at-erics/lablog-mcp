"""Import a prompt, or a new version of one, from a markdown file."""

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse

from changelog.services.lookups import LookupFailed, resolve_brief, resolve_prompt
from changelog.services.prompts import PromptError, add_version, create_prompt
from changelog.services.secret_check import SecretDetected


class Command(BaseCommand):
    help = (
        "Create a prompt from a markdown file, or add a version to an existing prompt. "
        "Same checks as create_prompt: secrets are rejected and the value is not printed. "
        "Example: manage.py add_prompt --brief B-114 --title \"WebUI\" --file prompt.md"
    )

    def add_arguments(self, parser):
        parser.add_argument("--brief", help="Brief ref, id or slug. Required when creating a prompt.")
        parser.add_argument("--prompt", help="Existing prompt ref, e.g. I-1. Adds a version instead of a new prompt.")
        parser.add_argument("--title", default="", help="Prompt title. Required when creating.")
        parser.add_argument("--target", default="")
        parser.add_argument("--target-path", default="")
        parser.add_argument("--change-summary", default="")
        parser.add_argument("--author", default="operator")
        parser.add_argument("--status", default="draft")
        parser.add_argument("--file", required=True, help="Markdown file to store as the version text.")

    def handle(self, *args, **options):
        path = Path(options["file"])
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CommandError(f"Could not read {path}: {exc}") from exc
        try:
            if options["prompt"]:
                prompt = resolve_prompt(options["prompt"])
                version = add_version(
                    prompt,
                    text=text,
                    change_summary=options["change_summary"],
                    author=options["author"],
                    status=options["status"],
                )
            else:
                if not options["brief"]:
                    raise CommandError("Pass --brief when creating a prompt, or --prompt to add a version.")
                brief = resolve_brief(options["brief"])
                prompt = create_prompt(
                    brief,
                    title=options["title"],
                    text=text,
                    target=options["target"],
                    target_path=options["target_path"],
                    change_summary=options["change_summary"],
                    author=options["author"],
                    status=options["status"],
                )
                version = prompt.versions.get()
        except LookupFailed as exc:
            raise CommandError(str(exc)) from exc
        except (PromptError, SecretDetected) as exc:
            raise CommandError(str(exc)) from exc
        url = reverse("prompt_version_detail", args=[version.prompt.ref, version.number])
        self.stdout.write(f"{version.ref} {url}")
