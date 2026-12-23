"""Resolve a single Emma-facing role from a Veracross record.

Veracross returns roles as a list, and a person can hold several at once: an
employee who is also a parent comes back with both, and the Emma Role field
holds exactly one value. Which one wins is a configured priority order, highest
first, so the choice is a data decision rather than something buried in code.

The same mechanism also filters. A record holding none of the configured roles
is not part of that population for our purposes -- that is how parents of
alumni, who carry a different role, are excluded from the parent push without a
separate query.

Matching is deliberately forgiving about spelling. "Staff-Anc", "Staff - Anc"
and "staff_anc" are the same role, and a tenant that renames one of them in
Veracross should not silently drop everyone who holds it -- which is why an
unmatched record is counted and reported rather than quietly skipped.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Sequence

__all__ = ["normalize", "role_labels", "resolve_role", "is_excluded"]


def normalize(value: Any) -> str:
    """Reduce a role name to a comparable key.

    Case, spaces, hyphens and underscores are all discarded, so the comparison
    survives the usual spelling drift between a config file and an SIS.
    """
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _label(value: Any, value_lists: Dict[str, Any] | None, field: str) -> str:
    """Return a role's text label, resolving a coded integer if needed.

    Veracross returns some fields as bare integers whose meaning lives in the
    response's value_lists block. Roles usually come back as strings, but a
    tenant configured the other way would otherwise produce digits where a role
    name belongs.
    """
    if isinstance(value, str):
        return value.strip()

    if isinstance(value, dict):
        # Some endpoints nest the role as an object rather than a bare value.
        for key in ("description", "name", "label", "role"):
            if value.get(key):
                return str(value[key]).strip()
        return ""

    if value_lists:
        entries = value_lists.get(field) or value_lists.get("roles") or []
        if isinstance(entries, dict):
            # Shape: {"1": "Faculty", ...}
            hit = entries.get(str(value))
            if hit:
                return str(hit).strip()
        elif isinstance(entries, list):
            # Shape: [{"id": 1, "description": "Faculty"}, ...]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("id")) == str(value):
                    for key in ("description", "name", "label"):
                        if entry.get(key):
                            return str(entry[key]).strip()
    return str(value).strip() if value is not None else ""


# Veracross returns this tenant's roles as one delimited string
# ("Faculty, Coach") rather than a JSON list, so a label has to be split before
# it can be matched. Splitting a genuine single role is harmless -- none of the
# role names contain these characters.
_SPLIT_PATTERN = re.compile(r"[,;|]")


def role_labels(
    record: Dict[str, Any],
    role_field: str,
    value_lists: Dict[str, Any] | None = None,
) -> List[str]:
    """Return every role label on a record, as text.

    Handles both shapes Veracross uses: a JSON list of roles, and a single
    delimited string holding several. Treating "Faculty, Coach" as one opaque
    label silently drops everyone who holds more than one role, which is the
    majority of employees.
    """
    raw = record.get(role_field)
    if raw is None:
        return []
    values: Iterable[Any] = raw if isinstance(raw, (list, tuple)) else [raw]

    labels: List[str] = []
    for value in values:
        label = _label(value, value_lists, role_field)
        if not label:
            continue
        # Only split text; a resolved code list entry is already one role.
        for part in _SPLIT_PATTERN.split(label):
            part = part.strip()
            if part:
                labels.append(part)
    return labels


def resolve_role(
    record: Dict[str, Any],
    role_field: str,
    priority: Sequence[str],
    value_lists: Dict[str, Any] | None = None,
    aliases: Dict[str, Sequence[str]] | None = None,
) -> str | None:
    """Return the highest-priority role the record holds, or None.

    The value returned is the spelling from ``priority``, not from the record,
    so Emma receives one canonical set of role names however Veracross happens
    to punctuate them.

    ``aliases`` maps a canonical name to the other spellings that mean it.
    normalize() absorbs case and punctuation but not abbreviation: this tenant
    writes "Staff-Oth" where the role is called "Staff-Other", and nothing but
    an explicit alias can connect the two without also making "Staff" match
    "Staff-Other" by prefix.
    """
    if not priority:
        return None
    held = {normalize(label) for label in role_labels(record, role_field, value_lists)}
    if not held:
        return None
    for candidate in priority:
        accepted = {normalize(candidate)}
        if aliases:
            accepted.update(normalize(a) for a in aliases.get(candidate, ()))
        if accepted & held:
            return candidate
    return None


def is_excluded(
    record: Dict[str, Any],
    role_field: str,
    patterns: Sequence[str],
    value_lists: Dict[str, Any] | None = None,
) -> bool:
    """True when any role on the record matches an exclusion pattern.

    Matching is by substring on the normalized form, so "Prnt of" catches
    "Prnt of Alum", "Prnt of Past Student" and the rest of that family without
    each variant having to be listed.

    Exclusion beats inclusion. Veracross gives a parent of an alumnus the plain
    "Parent" role alongside the qualifier, so filtering on "Parent" alone lets
    every past family through -- the qualifier is the only thing separating
    them. Note the consequence: a current parent who also has a graduated child
    carries both roles and is excluded too.
    """
    if not patterns:
        return False
    normalized_patterns = [normalize(p) for p in patterns if str(p).strip()]
    if not normalized_patterns:
        return False
    for label in role_labels(record, role_field, value_lists):
        held = normalize(label)
        if any(pattern in held for pattern in normalized_patterns):
            return True
    return False
