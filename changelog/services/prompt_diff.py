"""Unified diffs between two immutable prompt versions. Templates escape every line."""

import difflib


DIFF_LINE_LIMIT = 6000


def unified_diff(a_text, b_text, a_label, b_label):
    """Rows of `{kind, text}` plus `{added, removed}`. `kind` is add, del, hunk or ctx."""
    rows = []
    added = removed = 0
    for line in difflib.unified_diff(
        (a_text or "").splitlines(),
        (b_text or "").splitlines(),
        fromfile=a_label,
        tofile=b_label,
        n=3,
        lineterm="",
    ):
        if line.startswith(("@@", "---", "+++")):
            kind = "hunk"
        elif line.startswith("+"):
            kind = "add"
            added += 1
        elif line.startswith("-"):
            kind = "del"
            removed += 1
        else:
            kind = "ctx"
        rows.append({"kind": kind, "text": line})
    return rows, {"added": added, "removed": removed}


def too_large(a_text, b_text):
    return len((a_text or "").splitlines()) > DIFF_LINE_LIMIT or len((b_text or "").splitlines()) > DIFF_LINE_LIMIT
