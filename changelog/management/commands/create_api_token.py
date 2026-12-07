from django.core.management.base import BaseCommand

from changelog.services.tokens import create_token


class Command(BaseCommand):
    help = "Create an API & MCP bearer token and print it once (only its SHA-256 hash is stored)."

    def add_arguments(self, parser):
        parser.add_argument("name", help="Who the token is for, e.g. DocBot, ops-bot, Cursor.")
        parser.add_argument("--read-only", action="store_true", help="No write scope.")
        parser.add_argument("--no-mcp", action="store_true", help="Not allowed to use /mcp.")

    def handle(self, *args, name, read_only, no_mcp, **options):
        token, raw = create_token(name, can_read=True, can_write=not read_only, allow_mcp=not no_mcp)
        self.stderr.write(f"Created token '{token.name}' ({', '.join(token.scopes)}). It will not be shown again:")
        self.stdout.write(raw)
