"""
Reject prompt text that looks like a credential before it is stored.

An all-lowercase letters-only password with no digits can pass the assignment rule: without a digit
or a mix of character classes it looks like an ordinary word. Tune the allow-list and the patterns
at the top of this module when a real false positive shows up. There is no bypass flag.

Findings name a line and a kind. They never include the matched text, and nothing here logs the input.
"""

import math
import re
from dataclasses import dataclass


PLACEHOLDER_WORDS = {
    "redacted", "changeme", "change-me", "example", "examples", "placeholder", "secret", "password",
    "token", "none", "null", "nil", "true", "false", "yes", "no", "required", "optional", "empty",
    "string", "value", "xxxx", "dummy", "fake", "test-fake-value", "hunter2",
}
KEYWORDS = (
    r"(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|apikey|auth[_-]?key|access[_-]?key|"
    r"private[_-]?key|client[_-]?secret|credentials?)"
)
ASSIGN = re.compile(
    r"(?i)(?P<key>[A-Za-z0-9_.-]*" + KEYWORDS + r"[A-Za-z0-9_.-]*)[\"']?\s*(?::|=|:=)\s*"
    r"(?P<q>[\"']?)(?P<val>[^\s\"'`,;)\]}<>]+)"
)
FLAG = re.compile(r"(?i)--(?:password|passwd|token|secret|api-key)[= ]\s*(?P<q>[\"']?)(?P<val>[^\s\"'`]+)")
URLCRED = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@<>]*:(?P<val>[^\s/@<>]+)@")
BEARER = re.compile(r"(?i)\bbearer\s+(?P<val>[A-Za-z0-9._~+/=-]{20,})")
TOKEN_FORMATS = [
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("github token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b")),
    ("aws access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("stripe key", re.compile(r"\b[sr]k_(?:live|test)_[0-9A-Za-z]{16,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("lablog api token", re.compile(r"\bllg_[A-Za-z0-9_-]{20,}")),
    ("portainer api key", re.compile(r"\bptr_[A-Za-z0-9+/=]{20,}")),
]
PEM_HEAD = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
B64LINE = re.compile(r"^[A-Za-z0-9+/=]{40,}$")
LONG = re.compile(r"(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_=-]{32,}(?![A-Za-z0-9+/_=-])")
MAX_LISTED = 5


class SecretDetected(ValueError):
    """Raised by ensure_clean. The message names fields and lines, never the secret itself."""

    def __init__(self, message, findings=None):
        super().__init__(message)
        self.findings = findings or []


@dataclass(frozen=True)
class Finding:
    line: int
    kind: str


def is_placeholder(value):
    text = value.strip().strip("\"'`")
    low = text.lower()
    if not text:
        return True
    if text[0] in "<$%*{[(…" or text.startswith(("...", "${", "{{")):
        return True
    if re.fullmatch(r"[x*#.\-_•]{3,}", low):
        return True
    if low in PLACEHOLDER_WORDS or "test-fake-value" in low or "redacted" in low:
        return True
    if low.startswith(("your-", "your_", "my-", "my_", "<")):
        return True
    if re.fullmatch(r"[A-Z][A-Z0-9_]*", text):
        return True
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+", text):
        return True
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\(.*\)?", text):
        return True
    if text.startswith(("/", "./", "../", "~/")) or text.count("/") >= 2:
        return True
    if re.fullmatch(r"[A-Za-z]+(?:[_.-][A-Za-z]+)+", text):
        return True
    return False


def entropy(text):
    return -sum(count / len(text) * math.log2(count / len(text)) for count in (text.count(ch) for ch in set(text)))


def looks_literal_secret(value):
    if len(value) < 8 or is_placeholder(value):
        return False
    classes = sum(bool(re.search(pattern, value)) for pattern in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    has_digit_letter = len(re.findall(r"\d", value)) >= 2 and len(re.findall(r"[A-Za-z]", value)) >= 2
    if has_digit_letter:
        return True
    if classes >= 3 and len(value) >= 12:
        return True
    if len(value) >= 16 and entropy(value) >= 3.5 and classes >= 2:
        return True
    return False


def _long_hit(value):
    if re.fullmatch(r"[0-9a-fA-F]+", value) or is_placeholder(value):
        return False
    if "/" in value and value.count("/") >= 2:
        return False
    if all(re.fullmatch(r"[A-Za-z]+|\d+", seg) for seg in re.split(r"[_.\-/]", value) if seg):
        return False
    mixed = (
        re.search(r"\d", value) and re.search(r"[A-Za-z]", value) and entropy(value) >= 4.2
        and not re.fullmatch(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)+", value)
    )
    long_mixed_case = (
        len(value) >= 40 and entropy(value) >= 4.5
        and re.search(r"\d", value) and re.search(r"[a-z]", value) and re.search(r"[A-Z]", value)
    )
    return bool(mixed or long_mixed_case)


def find_secrets(text):
    """Findings for `text`, first hit per line. Each finding is a line number and a kind, never the value."""
    if not text:
        return []
    lines = str(text).splitlines()
    found = []
    for index, line in enumerate(lines, 1):
        hit = None
        for kind, pattern in TOKEN_FORMATS:
            if pattern.search(line):
                hit = kind
                break
        if not hit and PEM_HEAD.search(line) and any(B64LINE.match(body.strip()) for body in lines[index:index + 3]):
            hit = "private key block"
        if not hit:
            for match in ASSIGN.finditer(line):
                if looks_literal_secret(match.group("val")):
                    hit = "secret assignment with a literal value"
                    break
        if not hit:
            match = FLAG.search(line)
            if match and looks_literal_secret(match.group("val")):
                hit = "secret passed as a command-line flag"
        if not hit:
            match = URLCRED.search(line)
            if match and looks_literal_secret(match.group("val")):
                hit = "password inside a URL"
        if not hit:
            match = BEARER.search(line)
            if match and not is_placeholder(match.group("val")):
                hit = "bearer token"
        if not hit:
            for match in LONG.finditer(line):
                if _long_hit(match.group(0)):
                    hit = "long high-entropy string"
                    break
        if hit:
            found.append(Finding(index, hit))
    return found


def ensure_clean(**fields):
    """Raise SecretDetected when any field looks like it contains a credential. The value is not in the error."""
    found = []
    for name, value in fields.items():
        if value in (None, ""):
            continue
        found.extend((name, finding) for finding in find_secrets(value))
    if not found:
        return
    shown = found[:MAX_LISTED]
    parts = [f"Line {finding.line} of {name} looks like a secret ({finding.kind})." for name, finding in shown]
    extra = len(found) - len(shown)
    if extra:
        parts.append(f"and {extra} more.")
    parts.append("The value is not shown. Replace it with <redacted> or an environment variable name and save again.")
    raise SecretDetected(
        " ".join(parts),
        [{"field": name, "line": finding.line, "kind": finding.kind} for name, finding in found],
    )
