"""Turn Veracross records into Emma member payloads.

Emma keys members on email address -- it is the primary key of the member
record, not an attribute of it. A Veracross person with no email therefore
cannot become an Emma member at all, no matter which other fields are mapped.
Those records are skipped and counted rather than silently dropped.

Two Veracross people can also share one address (parents commonly do, and
siblings sometimes do), and Emma would treat a repeat as an update to the same
member. Duplicates are collapsed here, keeping the first occurrence, so the
count sent matches the count intended.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Tuple

# Deliberately permissive: Emma does its own validation on import, and a local
# regex that is too strict would silently drop deliverable addresses.
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


@dataclass
class MemberPayload:
    """One member as Emma's import endpoint expects it."""

    email: str
    fields: Dict[str, Any] = field(default_factory=dict)
    source_id: Any = None
    """The Veracross id this came from, for reporting only."""

    def to_json(self) -> Dict[str, Any]:
        return {"email": self.email, "fields": dict(self.fields)}


@dataclass
class MappingReport:
    """What mapping produced, and everything it had to leave behind."""

    members: List[MemberPayload] = field(default_factory=list)
    no_email: List[Any] = field(default_factory=list)
    invalid_email: List[Tuple[Any, str]] = field(default_factory=list)
    duplicate_emails: List[Any] = field(default_factory=list)
    missing_fields: Dict[str, int] = field(default_factory=dict)
    """Mapped Veracross fields that were absent or empty, and how often."""
    overridden: bool = False
    total_records: int = 0

    @property
    def skipped(self) -> int:
        return len(self.no_email) + len(self.invalid_email) + len(self.duplicate_emails)


def apply_override(email: str, pattern: str, source_id: Any) -> str:
    """Rewrite an address through the configured test pattern.

    Plus-addressing (``me+vc{id}@school.org``) keeps every test message in one
    real inbox, so a push against a live Emma account cannot reach a student.
    """
    local, _, domain = email.partition("@")
    return (
        pattern.replace("{local}", local)
        .replace("{domain}", domain)
        .replace("{id}", str(source_id if source_id is not None else "x"))
    )


def build_members(
    records: Iterable[Dict[str, Any]],
    field_map: Dict[str, str],
    email_field: str = "email_1",
    id_field: str = "person_pk",
    email_override: str = "",
) -> MappingReport:
    """Map Veracross records onto Emma member payloads.

    Args:
        records: Raw Veracross records.
        field_map: Veracross field name -> Emma field shortcut_name.
        email_field: Veracross field supplying the member email.
        id_field: Veracross field used to label skipped records.
        email_override: Optional rewrite pattern; see apply_override.
    """
    report = MappingReport(overridden=bool(email_override))
    seen: Dict[str, Any] = {}

    for record in records:
        report.total_records += 1
        source_id = record.get(id_field, record.get("id"))

        raw_email = record.get(email_field)
        email = str(raw_email).strip() if raw_email is not None else ""
        if not email:
            report.no_email.append(source_id)
            continue
        if not EMAIL_PATTERN.match(email):
            report.invalid_email.append((source_id, email))
            continue

        if email_override:
            email = apply_override(email, email_override, source_id)

        key = email.lower()
        if key in seen:
            report.duplicate_emails.append(source_id)
            continue
        seen[key] = source_id

        fields: Dict[str, Any] = {}
        for vc_field, emma_field in field_map.items():
            value = record.get(vc_field)
            if value is None or (isinstance(value, str) and not value.strip()):
                report.missing_fields[vc_field] = (
                    report.missing_fields.get(vc_field, 0) + 1
                )
                continue
            fields[emma_field] = value

        report.members.append(
            MemberPayload(email=email, fields=fields, source_id=source_id)
        )

    return report


def render_report(report: MappingReport, limit: int = 10) -> str:
    """Summarise a mapping for the console."""
    lines = [
        "  {0} Veracross record(s) -> {1} Emma member(s), {2} skipped".format(
            report.total_records, len(report.members), report.skipped
        )
    ]
    if report.overridden:
        lines.append(
            "  EMAIL OVERRIDE ACTIVE: addresses rewritten, no real recipient "
            "can be reached."
        )
    if report.no_email:
        lines.append(
            "  {0} record(s) skipped: no email address (cannot be an Emma "
            "member). Veracross ids: {1}".format(
                len(report.no_email),
                ", ".join(str(i) for i in report.no_email[:limit])
                + (" ..." if len(report.no_email) > limit else ""),
            )
        )
    if report.invalid_email:
        lines.append(
            "  {0} record(s) skipped: malformed email. Veracross ids: {1}".format(
                len(report.invalid_email),
                ", ".join(str(i) for i, _ in report.invalid_email[:limit]),
            )
        )
    if report.duplicate_emails:
        lines.append(
            "  {0} record(s) skipped: address already used by an earlier "
            "record.".format(len(report.duplicate_emails))
        )
    for vc_field, count in sorted(report.missing_fields.items()):
        lines.append(
            "  field '{0}' was empty on {1} mapped member(s)".format(vc_field, count)
        )
    return "\n".join(lines)
