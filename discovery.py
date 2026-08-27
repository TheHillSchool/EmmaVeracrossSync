"""Profile raw Veracross records into a field map.

Before any mapping to Emma can be designed, we need to know what Veracross
actually returns for this tenant: which fields exist, how often they are
populated, and which coded integers need a value_lists lookup.

Everything here is PII-aware by default. Field names, types and fill rates are
always safe to print. Actual values are only shown for low-cardinality fields
(enums and codes such as grade_level or enrollment_status); anything that looks
like free text or a direct identifier is described, never quoted, unless
--show-samples is passed, and even then it is masked.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Tuple

# A field with no more than this many distinct values across the whole
# population is a code list, not free text, so its values are safe to print.
ENUM_MAX_DISTINCT = 12
ENUM_MAX_VALUE_LENGTH = 40

# Fields whose values are never printed regardless of cardinality. A tiny
# population could otherwise make a genuine identifier look enum-shaped.
SENSITIVE_NAME_PATTERN = re.compile(
    r"(email|phone|mobile|address|street|ssn|birth|dob|name|zip|postal|"
    r"license|passport|medical|allerg|guardian|username|login)",
    re.I,
)

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

MAX_DEPTH = 2


@dataclass
class FieldProfile:
    """What one field looks like across a population."""

    path: str
    present: int = 0
    """Records where the key exists at all."""
    populated: int = 0
    """Records where the value is neither null nor an empty string/list."""
    types: Counter = field(default_factory=Counter)
    distinct: set = field(default_factory=set)
    distinct_overflowed: bool = False
    example: Any = None

    @property
    def type_summary(self) -> str:
        if not self.types:
            return "empty"
        return "/".join(name for name, _ in self.types.most_common(3))

    def fill_rate(self, total: int) -> float:
        return (self.populated / total * 100.0) if total else 0.0

    @property
    def is_enum(self) -> bool:
        """True when the values form a short code list rather than free text."""
        if self.distinct_overflowed or not self.distinct:
            return False
        if SENSITIVE_NAME_PATTERN.search(self.path):
            return False
        if len(self.distinct) > ENUM_MAX_DISTINCT:
            return False
        return all(
            isinstance(v, (int, float, bool))
            or (isinstance(v, str) and len(v) <= ENUM_MAX_VALUE_LENGTH)
            for v in self.distinct
        )


@dataclass
class PopulationProfile:
    name: str
    endpoint: str
    total: int
    fields: Dict[str, FieldProfile]
    value_lists: Dict[str, Any] = field(default_factory=dict)
    truncated: bool = False


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "email" if EMAIL_PATTERN.match(value) else "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _is_populated(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() != ""
    if isinstance(value, (list, dict)):
        return len(value) > 0
    return True


def _walk(record: Dict[str, Any], prefix: str = "", depth: int = 0):
    """Yield (dotted_path, value) pairs, descending into nested objects."""
    for key, value in record.items():
        path = "{0}.{1}".format(prefix, key) if prefix else str(key)
        yield path, value
        if isinstance(value, dict) and depth < MAX_DEPTH:
            for sub in _walk(value, path, depth + 1):
                yield sub


def profile_records(
    name: str,
    endpoint: str,
    records: Iterable[Dict[str, Any]],
    value_lists: Dict[str, Any] | None = None,
    truncated: bool = False,
) -> PopulationProfile:
    """Build a field map from a population's records."""
    fields: Dict[str, FieldProfile] = {}
    total = 0

    for record in records:
        total += 1
        for path, value in _walk(record):
            profile = fields.get(path)
            if profile is None:
                profile = FieldProfile(path=path)
                fields[path] = profile

            profile.present += 1
            profile.types[_type_name(value)] += 1

            if _is_populated(value):
                profile.populated += 1
                if profile.example is None:
                    profile.example = value
                if not profile.distinct_overflowed:
                    if isinstance(value, (str, int, float, bool)):
                        profile.distinct.add(value)
                        # Stop accumulating once it is clearly not a code list;
                        # otherwise a 40k-row pull holds every distinct email.
                        if len(profile.distinct) > ENUM_MAX_DISTINCT:
                            profile.distinct_overflowed = True
                            profile.distinct.clear()
                    else:
                        profile.distinct_overflowed = True

    return PopulationProfile(
        name=name,
        endpoint=endpoint,
        total=total,
        fields=fields,
        value_lists=value_lists or {},
        truncated=truncated,
    )


def mask(value: Any) -> str:
    """Render a value without disclosing it."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        if EMAIL_PATTERN.match(value):
            local, _, domain = value.partition("@")
            tld = domain.rpartition(".")[2]
            return "{0}***@***.{1}".format(local[:1], tld)
        if len(value) <= 2:
            return "*" * len(value)
        return "{0}***  (len {1})".format(value[:1], len(value))
    if isinstance(value, list):
        return "[{0} item(s)]".format(len(value))
    if isinstance(value, dict):
        return "{{{0} key(s)}}".format(len(value))
    return type(value).__name__


def _sorted_fields(profile: PopulationProfile) -> List[Tuple[str, FieldProfile]]:
    # Best-populated first: those are the candidates for a sync mapping.
    return sorted(
        profile.fields.items(),
        key=lambda kv: (-kv[1].populated, kv[0]),
    )


def render_profile(profile: PopulationProfile, show_samples: bool = False) -> str:
    """Render a population's field map as a readable table."""
    lines: List[str] = []
    header = "{0}  (/{1})".format(profile.name, profile.endpoint)
    lines.append(header)
    lines.append("-" * max(len(header), 72))

    if profile.total == 0:
        lines.append("  No records returned.")
        return "\n".join(lines)

    lines.append(
        "  {0} record(s), {1} distinct field(s)".format(
            profile.total, len(profile.fields)
        )
    )
    if profile.truncated:
        lines.append(
            "  WARNING: this pull hit its max_pages ceiling and is incomplete."
        )
    lines.append("")
    lines.append(
        "  {0:<38} {1:>7} {2:<12} {3}".format("FIELD", "FILL%", "TYPE", "VALUES")
    )

    for path, fp in _sorted_fields(profile):
        if fp.is_enum:
            values = sorted(fp.distinct, key=lambda v: (str(type(v)), str(v)))
            detail = ", ".join(str(v) for v in values)
            if len(detail) > 60:
                detail = detail[:57] + "..."
        elif show_samples and fp.example is not None:
            detail = "e.g. " + mask(fp.example)
        else:
            detail = ""

        lines.append(
            "  {0:<38} {1:>6.1f}% {2:<12} {3}".format(
                path[:38], fp.fill_rate(profile.total), fp.type_summary[:12], detail
            )
        )

    if profile.value_lists:
        lines.append("")
        lines.append("  VALUE LISTS (code -> label maps returned with this endpoint):")
        for key, entries in sorted(profile.value_lists.items()):
            size = len(entries) if isinstance(entries, (list, dict)) else 1
            lines.append("    {0:<36} {1} entry/entries".format(key[:36], size))

    return "\n".join(lines)
