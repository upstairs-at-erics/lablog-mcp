"""
Hosts and guests are stored as canonical name lists in one text column: `node-1, node-2`. Names never contain
commas (the lookup tables refuse them), so splitting is unambiguous and `names_q` can match one name
exactly without `node-1` also matching `node-10`.
"""

from django.db.models import Q

SEPARATOR = ", "


def split_names(value):
    """A clean list of names from a comma-separated string or an iterable of strings (deduped, ignoring case)."""
    if value is None:
        return []
    items = value.split(",") if isinstance(value, str) else [part for item in value for part in str(item or "").split(",")]
    names, seen = [], set()
    for item in items:
        name = item.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def join_names(value):
    return SEPARATOR.join(split_names(value))


def names_q(field, name):
    """Rows whose `field` list includes `name` (case-insensitive, whole names only)."""
    name = (name or "").strip()
    return (
        Q(**{f"{field}__iexact": name})
        | Q(**{f"{field}__istartswith": f"{name}{SEPARATOR}"})
        | Q(**{f"{field}__iendswith": f"{SEPARATOR}{name}"})
        | Q(**{f"{field}__icontains": f"{SEPARATOR}{name}{SEPARATOR}"})
    )


def names_input(data, field):
    """What a caller gave for `field`: the list key (`hosts`) wins over the single one (`host`); None if neither."""
    plural = data.get(f"{field}s")
    return plural if plural is not None else data.get(field)


def replace_name(value, old, new):
    """`value`'s list with `old` (any case) swapped for `new`, keeping order."""
    return join_names(new if name.lower() == old.lower() else name for name in split_names(value))
