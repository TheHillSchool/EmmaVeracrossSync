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
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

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
    role: Optional[str] = None
    """The resolved Role, for reporting. Already inside `fields` when the
    Emma role field is configured."""

    def to_json(self) -> Dict[str, Any]:
        return {"email": self.email, "fields": dict(self.fields)}


@dataclass
class MappingReport:
    """What mapping produced, and everything it had to leave behind."""

    population: str = ""
    members: List[MemberPayload] = field(default_factory=list)
    no_email: List[Any] = field(default_factory=list)
    invalid_email: List[Tuple[Any, str]] = field(default_factory=list)
    duplicate_emails: List[Tuple[Any, str]] = field(default_factory=list)
    """(veracross id, population that already claimed this person). Matched on
    person id or email address."""
    no_role: List[Any] = field(default_factory=list)
    """Records holding none of the configured roles -- filtered out, not
    failures. Parents of alumni land here on the parent pull."""
    roles_seen: Dict[str, int] = field(default_factory=dict)
    labels_seen: Dict[str, int] = field(default_factory=dict)
    """Every raw role label encountered, with counts. Makes a filter that
    matches nothing -- or everything -- visible instead of silent."""
    missing_fields: Dict[str, int] = field(default_factory=dict)
    """Mapped Veracross fields that were absent or empty, and how often."""
    overridden: bool = False
    total_records: int = 0

    def never_populated(self) -> List[str]:
        """Mapped fields that were empty on every single member.

        Sparse data looks like "empty on 70%"; a field_map pointing at a name
        this endpoint does not use looks like "empty on all of them". The
        second is a configuration error and is worth stopping for, because the
        members still import -- just with nothing in them.
        """
        if not self.members:
            return []
        return sorted(
            name
            for name, count in self.missing_fields.items()
            if count >= len(self.members)
        )

    @property
    def skipped(self) -> int:
        return (
            len(self.no_email)
            + len(self.invalid_email)
            + len(self.duplicate_emails)
            + len(self.no_role)
        )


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
    role_for: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
    labels_for: Optional[Callable[[Dict[str, Any]], List[str]]] = None,
    role_field_name: str = "",
    seen: Optional[Dict[str, str]] = None,
    population: str = "",
) -> MappingReport:
    """Map Veracross records onto Emma member payloads.

    Args:
        records: Raw Veracross records.
        field_map: Veracross field name -> Emma field shortcut_name.
        email_field: Veracross field supplying the member email.
        id_field: Veracross field used to label skipped records.
        email_override: Optional rewrite pattern; see apply_override.
        role_for: Returns a record's Role, or None to exclude it. Omit to
            accept every record without assigning a role.
        role_field_name: Emma field shortcut_name receiving the Role.
        seen: Shared ledger of claimed people, key -> population that claimed
            it. Pass the same dict across populations so one person appearing
            in two endpoints becomes one Emma member, won by whichever
            population ran first. Callers rely on that ordering: employees are
            pulled before parents, so a faculty member who is also a parent
            keeps the employee role and their parent row is dropped.

            Claims are recorded under both the Veracross person id and the
            email address. The id catches the case email alone would miss --
            the same person carrying a work address on the employee record and
            a personal one on the parent record, which would otherwise become
            two Emma members.
        population: Label for this population, used in the ledger and report.
    """
    report = MappingReport(population=population, overridden=bool(email_override))
    if seen is None:
        seen = {}

    for record in records:
        report.total_records += 1
        source_id = record.get(id_field, record.get("id"))

        if labels_for is not None:
            for label in labels_for(record):
                report.labels_seen[label] = report.labels_seen.get(label, 0) + 1

        role = None
        if role_for is not None:
            role = role_for(record)
            if role is None:
                report.no_role.append(source_id)
                continue

        # Identity check first: a person already claimed by an earlier
        # population is a duplicate even if this record has no usable email,
        # and reporting them as "duplicate" rather than "no email" is the
        # truthful reason.
        id_key = "id:{0}".format(source_id) if source_id is not None else None
        if id_key is not None and id_key in seen:
            report.duplicate_emails.append((source_id, seen[id_key]))
            continue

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

        email_key = "email:{0}".format(email.lower())
        if email_key in seen:
            report.duplicate_emails.append((source_id, seen[email_key]))
            continue
        seen[email_key] = population
        if id_key is not None:
            seen[id_key] = population

        fields: Dict[str, Any] = {}
        for vc_field, emma_field in field_map.items():
            value = record.get(vc_field)
            if value is None or (isinstance(value, str) and not value.strip()):
                report.missing_fields[vc_field] = (
                    report.missing_fields.get(vc_field, 0) + 1
                )
                continue
            fields[emma_field] = value

        if role:
            # Counted here, not at match time, so the tally matches the number
            # of members actually produced rather than records inspected.
            report.roles_seen[role] = report.roles_seen.get(role, 0) + 1
            if role_field_name:
                fields[role_field_name] = role

        report.members.append(
            MemberPayload(email=email, fields=fields, source_id=source_id, role=role)
        )

    return report


def render_report(report: MappingReport, limit: int = 10) -> str:
    """Summarise a mapping for the console."""
    label = report.population or "records"
    lines = [
        "  {0:<16} {1} record(s) -> {2} member(s), {3} skipped".format(
            label, report.total_records, len(report.members), report.skipped
        )
    ]
    if report.roles_seen:
        lines.append(
            "    roles: {0}".format(
                ", ".join(
                    "{0}={1}".format(r, n)
                    for r, n in sorted(
                        report.roles_seen.items(), key=lambda kv: (-kv[1], kv[0])
                    )
                )
            )
        )
    if report.labels_seen:
        top = sorted(report.labels_seen.items(), key=lambda kv: (-kv[1], kv[0]))
        shown = ", ".join("{0}={1}".format(label, n) for label, n in top[:12])
        if len(top) > 12:
            shown += ", ... {0} more".format(len(top) - 12)
        lines.append("    roles present in Veracross: {0}".format(shown))
    if report.no_role:
        lines.append(
            "    {0} filtered out: excluded role, or none of the configured "
            "roles".format(len(report.no_role))
        )
    if report.overridden:
        lines.append(
            "    EMAIL OVERRIDE ACTIVE: addresses rewritten, no real recipient "
            "can be reached."
        )
    if report.no_email:
        lines.append(
            "    {0} skipped: no email address (cannot be an Emma member). "
            "Veracross ids: {1}".format(
                len(report.no_email),
                ", ".join(str(i) for i in report.no_email[:limit])
                + (" ..." if len(report.no_email) > limit else ""),
            )
        )
    if report.invalid_email:
        lines.append(
            "    {0} skipped: malformed email. Veracross ids: {1}".format(
                len(report.invalid_email),
                ", ".join(str(i) for i, _ in report.invalid_email[:limit]),
            )
        )
    if report.duplicate_emails:
        owners: Dict[str, int] = {}
        for _sid, owner in report.duplicate_emails:
            owners[owner or "earlier record"] = owners.get(owner or "earlier record", 0) + 1
        lines.append(
            "    {0} skipped: same person or address already claimed by {1}".format(
                len(report.duplicate_emails),
                ", ".join(
                    "{0} ({1})".format(owner, n)
                    for owner, n in sorted(owners.items(), key=lambda kv: -kv[1])
                ),
            )
        )
    never = set(report.never_populated())
    for vc_field, count in sorted(report.missing_fields.items()):
        if vc_field in never:
            lines.append(
                "    field '{0}' EMPTY ON EVERY MEMBER ({1}) -- this endpoint "
                "probably does not have a field by that name".format(vc_field, count)
            )
        else:
            lines.append(
                "    field '{0}' empty on {1} member(s)".format(vc_field, count)
            )
    return "\n".join(lines)
