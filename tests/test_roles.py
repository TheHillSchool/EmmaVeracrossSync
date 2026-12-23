"""Tests for role resolution and cross-population deduplication.

Two rules are pinned here because getting either wrong is invisible in the
output but wrong in Emma:

  * An employee who is also a parent is pushed once, under their employee
    role, never as a second Parent member.
  * A record holding none of the configured roles is filtered out -- this is
    what keeps parents of alumni off the parent push.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mapping  # noqa: E402
from roles import is_excluded, normalize, resolve_role, role_labels  # noqa: E402

EMPLOYEE_PRIORITY = ["Faculty", "Staff", "Coach", "Staff-Other", "Staff-Anc"]
FIELD_MAP = {"first_name": "first_name", "last_name": "last_name"}


def person(pk, roles, email="x@thehill.org", first="Ann", last="Lee"):
    return {
        "person_pk": pk,
        "first_name": first,
        "last_name": last,
        "email_1": email,
        "roles": roles,
    }


class NormalizeTests(unittest.TestCase):
    def test_ignores_case_spacing_and_punctuation(self):
        for variant in ("Staff-Anc", "staff anc", "STAFF_ANC", "Staff - Anc"):
            self.assertEqual(normalize(variant), "staffanc")

    def test_distinct_roles_stay_distinct(self):
        self.assertNotEqual(normalize("Staff-Other"), normalize("Staff-Anc"))
        self.assertNotEqual(normalize("Staff"), normalize("Staff-Other"))


class ResolveRoleTests(unittest.TestCase):
    def test_single_role(self):
        self.assertEqual(
            resolve_role(person(1, ["Coach"]), "roles", EMPLOYEE_PRIORITY), "Coach"
        )

    def test_priority_order_decides(self):
        record = person(1, ["Staff-Anc", "Coach", "Faculty", "Staff"])
        self.assertEqual(resolve_role(record, "roles", EMPLOYEE_PRIORITY), "Faculty")

    def test_full_priority_chain(self):
        # Each role beats everything below it.
        for index, winner in enumerate(EMPLOYEE_PRIORITY):
            held = EMPLOYEE_PRIORITY[index:]
            self.assertEqual(
                resolve_role(person(1, list(reversed(held))), "roles", EMPLOYEE_PRIORITY),
                winner,
            )

    def test_parent_is_ignored_for_employees(self):
        # Parent is not in the employee priority list, so it never wins.
        record = person(1, ["Parent", "Staff-Anc"])
        self.assertEqual(resolve_role(record, "roles", EMPLOYEE_PRIORITY), "Staff-Anc")

    def test_returns_canonical_spelling_not_the_records(self):
        record = person(1, ["staff - other"])
        self.assertEqual(
            resolve_role(record, "roles", EMPLOYEE_PRIORITY), "Staff-Other"
        )

    def test_no_matching_role_returns_none(self):
        # How parents of alumni are excluded from the parent push.
        self.assertIsNone(resolve_role(person(1, ["Alumni Parent"]), "roles", ["Parent"]))

    def test_missing_or_empty_role_field(self):
        self.assertIsNone(resolve_role({}, "roles", EMPLOYEE_PRIORITY))
        self.assertIsNone(resolve_role(person(1, []), "roles", EMPLOYEE_PRIORITY))

    def test_scalar_role_is_accepted(self):
        self.assertEqual(
            resolve_role({"roles": "Faculty"}, "roles", EMPLOYEE_PRIORITY), "Faculty"
        )

    def test_coded_role_resolved_through_value_lists(self):
        value_lists = {"roles": [{"id": 4, "description": "Staff-Other"}]}
        self.assertEqual(
            resolve_role({"roles": [4]}, "roles", EMPLOYEE_PRIORITY, value_lists),
            "Staff-Other",
        )

    def test_nested_role_objects(self):
        record = {"roles": [{"description": "Coach"}]}
        self.assertEqual(resolve_role(record, "roles", EMPLOYEE_PRIORITY), "Coach")

    def test_role_labels_lists_everything_held(self):
        self.assertEqual(
            role_labels(person(1, ["Parent", "Faculty"]), "roles"),
            ["Parent", "Faculty"],
        )


class DelimitedStringRolesTests(unittest.TestCase):
    """This tenant returns roles as one comma-separated string, not a list.
    Treating "Faculty, Coach" as a single opaque label silently dropped every
    employee holding more than one role."""

    def test_multi_role_string_is_split(self):
        self.assertEqual(
            role_labels({"roles": "Faculty, Coach"}, "roles"), ["Faculty", "Coach"]
        )

    def test_priority_applies_across_a_split_string(self):
        cases = {
            "Faculty, Coach": "Faculty",
            "Staff, Coach": "Staff",
            "Coach, Staff": "Staff",
            "Staff-Anc, Staff-Other": "Staff-Other",
            "Coach, Parent": "Coach",
        }
        for held, expected in cases.items():
            self.assertEqual(
                resolve_role({"roles": held}, "roles", EMPLOYEE_PRIORITY),
                expected,
                held,
            )

    def test_single_role_string_unaffected(self):
        self.assertEqual(
            resolve_role({"roles": "Faculty"}, "roles", EMPLOYEE_PRIORITY), "Faculty"
        )

    def test_list_shape_still_supported(self):
        self.assertEqual(
            role_labels({"roles": ["Faculty", "Coach"]}, "roles"), ["Faculty", "Coach"]
        )

    def test_whitespace_around_delimiters(self):
        self.assertEqual(
            role_labels({"roles": "Faculty ,Coach;Staff"}, "roles"),
            ["Faculty", "Coach", "Staff"],
        )

    def test_current_parent_with_an_alum_child_resolves(self):
        # A family with one child enrolled and one graduated carries both
        # labels. The plain Parent role is what qualifies them.
        self.assertEqual(
            resolve_role({"roles": "Parent, Prnt of Alum"}, "roles", ["Parent"]),
            "Parent",
        )

    def test_unlisted_role_string_still_filtered(self):
        self.assertIsNone(
            resolve_role({"roles": "Bus Driver"}, "roles", EMPLOYEE_PRIORITY)
        )


class ExclusionTests(unittest.TestCase):
    """role_exclude as a mechanism: a veto that beats role_priority.

    No population uses it at present. The parents push deliberately does not --
    see CurrentParentTests for why -- but a role that must disqualify a record
    whatever else it holds has no other expression, so the behavior is pinned
    here rather than left to drift.
    """

    PATTERNS = ["Prnt of", "Parent of"]

    def _excluded(self, roles_held):
        return is_excluded({"roles": roles_held}, "roles", self.PATTERNS)

    def test_plain_parent_is_kept(self):
        self.assertFalse(self._excluded(["Parent"]))

    def test_qualifier_alongside_parent_is_excluded(self):
        # Why parents does not use this: it also drops current families who
        # happen to have a graduated child.
        self.assertTrue(self._excluded(["Parent", "Prnt of Alum"]))

    def test_substring_covers_the_whole_family_of_qualifiers(self):
        for qualifier in (
            "Prnt of Alum",
            "Prnt of Past Student",
            "Parent of Alumni",
            "Parent of Past Student",
        ):
            self.assertTrue(self._excluded(["Parent", qualifier]), qualifier)

    def test_matching_ignores_punctuation_and_case(self):
        for qualifier in ("prnt of alum", "PRNT-OF-ALUM", "Prnt  of  Alum"):
            self.assertTrue(self._excluded([qualifier]), qualifier)

    def test_employee_roles_are_untouched(self):
        self.assertFalse(self._excluded(["Faculty", "Parent"]))

    def test_no_patterns_excludes_nothing(self):
        self.assertFalse(is_excluded({"roles": ["Prnt of Alum"]}, "roles", []))

    def test_exclusion_beats_an_otherwise_matching_role(self):
        record = {"roles": ["Parent", "Prnt of Alum"]}
        # Parent alone would match...
        self.assertEqual(resolve_role(record, "roles", ["Parent"]), "Parent")
        # ...but the qualifier disqualifies the record.
        self.assertTrue(self._excluded(record["roles"]))


class CrossPopulationTests(unittest.TestCase):
    """Employees are pulled first, so they win any collision with parents."""

    def _run(self, employees, parents):
        seen = {}
        emp = mapping.build_members(
            employees,
            FIELD_MAP,
            role_for=lambda r: resolve_role(r, "roles", EMPLOYEE_PRIORITY),
            role_field_name="role",
            seen=seen,
            population="staff_faculty",
        )
        par = mapping.build_members(
            parents,
            FIELD_MAP,
            role_for=lambda r: resolve_role(r, "roles", ["Parent"]),
            role_field_name="role",
            seen=seen,
            population="parents",
        )
        return emp, par

    def test_employee_parent_appears_once_as_employee(self):
        emp, par = self._run(
            [person(77, ["Faculty", "Parent"], "a@thehill.org")],
            [person(77, ["Parent"], "a@thehill.org")],
        )
        self.assertEqual(len(emp.members), 1)
        self.assertEqual(emp.members[0].role, "Faculty")
        self.assertEqual(par.members, [])
        self.assertEqual(par.duplicate_emails, [(77, "staff_faculty")])

    def test_dedupe_holds_when_the_two_records_use_different_emails(self):
        # Matched on person id, which email alone would miss.
        emp, par = self._run(
            [person(77, ["Staff"], "work@thehill.org")],
            [person(77, ["Parent"], "personal@gmail.com")],
        )
        self.assertEqual(len(emp.members), 1)
        self.assertEqual(par.members, [])

    def test_unrelated_parent_still_pushed(self):
        emp, par = self._run(
            [person(77, ["Faculty"], "a@thehill.org")],
            [person(88, ["Parent"], "b@thehill.org")],
        )
        self.assertEqual(len(par.members), 1)
        self.assertEqual(par.members[0].role, "Parent")

    def test_alumni_parent_filtered_not_counted_as_member(self):
        _emp, par = self._run([], [person(99, ["Alumni Parent"], "c@thehill.org")])
        self.assertEqual(par.members, [])
        self.assertEqual(par.no_role, [99])

    def test_role_is_written_into_the_emma_fields(self):
        emp, _par = self._run([person(1, ["Coach"], "c@thehill.org")], [])
        self.assertEqual(emp.members[0].fields["role"], "Coach")

    def test_role_omitted_when_no_emma_field_configured(self):
        seen = {}
        report = mapping.build_members(
            [person(1, ["Coach"], "c@thehill.org")],
            FIELD_MAP,
            role_for=lambda r: resolve_role(r, "roles", EMPLOYEE_PRIORITY),
            role_field_name="",
            seen=seen,
            population="staff_faculty",
        )
        self.assertNotIn("role", report.members[0].fields)
        self.assertEqual(report.members[0].role, "Coach")

    def test_preferred_name_left_empty_when_missing(self):
        seen = {}
        record = person(1, ["Faculty"], "a@thehill.org")
        record["preferred_name"] = None
        report = mapping.build_members(
            [record],
            {"first_name": "first_name", "preferred_name": "preferred_name"},
            role_for=lambda r: resolve_role(r, "roles", EMPLOYEE_PRIORITY),
            seen=seen,
            population="staff_faculty",
        )
        self.assertNotIn("preferred_name", report.members[0].fields)
        self.assertEqual(report.missing_fields["preferred_name"], 1)


if __name__ == "__main__":
    unittest.main()


class RoleAliasTests(unittest.TestCase):
    """Veracross abbreviates some role names; normalize() cannot bridge that.

    'Staff-Oth' and 'Staff-Other' differ by three characters, not punctuation,
    so stripping case and hyphens still leaves them unequal. Matching by prefix
    instead would be worse: 'Staff' is a prefix of 'Staff-Other', so every
    plain Staff member would match it.
    """

    PRIORITY = ("Faculty", "Staff", "Coach", "Staff-Other", "Staff-Anc")
    ALIASES = {"Staff-Other": ("Staff-Oth",)}

    def resolve(self, roles, aliases=None):
        return resolve_role(
            {"roles": roles}, "roles", self.PRIORITY, aliases=aliases
        )

    def test_abbreviation_misses_without_an_alias(self):
        self.assertIsNone(self.resolve("Staff-Oth"))

    def test_abbreviation_matches_with_an_alias(self):
        self.assertEqual(self.resolve("Staff-Oth", self.ALIASES), "Staff-Other")

    def test_emma_receives_the_canonical_spelling(self):
        # The alias is how we match; the priority entry is what Emma stores.
        self.assertEqual(self.resolve("staff oth", self.ALIASES), "Staff-Other")

    def test_alias_does_not_outrank_a_higher_role(self):
        self.assertEqual(self.resolve("Staff-Oth, Faculty", self.ALIASES), "Faculty")
        self.assertEqual(self.resolve("Staff-Oth, Staff", self.ALIASES), "Staff")

    def test_alias_beats_a_lower_role(self):
        self.assertEqual(
            self.resolve("Staff-Anc, Staff-Oth", self.ALIASES), "Staff-Other"
        )

    def test_plain_staff_is_not_swallowed_by_the_alias(self):
        self.assertEqual(self.resolve("Staff", self.ALIASES), "Staff")

    def test_canonical_spelling_still_matches_alongside_the_alias(self):
        self.assertEqual(self.resolve("Staff-Other", self.ALIASES), "Staff-Other")

    def test_unrelated_roles_still_filtered(self):
        self.assertIsNone(self.resolve("Bus Driver", self.ALIASES))


class CurrentParentTests(unittest.TestCase):
    """The parents endpoint is filtered by requiring the plain Parent role.

    Veracross returns three labels on this endpoint: "Parent" for a current
    family, and "Prnt of Alum" / "Prnt of Frmr Stud" for families whose
    children have left. role_priority matches a role exactly once case and
    punctuation are normalized, so a qualifier on its own never matches
    ["Parent"] and those records are dropped without any exclusion rule.

    role_exclude was used here originally and was wrong: it beats
    role_priority, so a family with one child enrolled and one graduated --
    carrying BOTH labels -- was dropped along with the genuinely past ones.
    Holding a qualifier is not disqualifying; holding Parent is what qualifies.
    """

    PRIORITY = ["Parent"]

    def resolve(self, roles):
        return resolve_role({"roles": roles}, "roles", self.PRIORITY)

    def test_current_family(self):
        self.assertEqual(self.resolve("Parent"), "Parent")

    def test_current_family_that_also_has_an_alum(self):
        self.assertEqual(self.resolve("Parent, Prnt of Alum"), "Parent")

    def test_current_family_that_also_has_a_former_student(self):
        self.assertEqual(self.resolve("Parent, Prnt of Frmr Stud"), "Parent")

    def test_current_family_with_both_qualifiers(self):
        self.assertEqual(
            self.resolve("Prnt of Alum, Parent, Prnt of Frmr Stud"), "Parent"
        )

    def test_alumni_parent_only_is_dropped(self):
        self.assertIsNone(self.resolve("Prnt of Alum"))

    def test_former_student_parent_only_is_dropped(self):
        self.assertIsNone(self.resolve("Prnt of Frmr Stud"))

    def test_both_qualifiers_without_parent_is_dropped(self):
        self.assertIsNone(self.resolve("Prnt of Alum, Prnt of Frmr Stud"))

    def test_qualifier_is_not_matched_by_prefix(self):
        # "Parent" must not match "Prnt of Alum" or "Parent of Alumni" through
        # any loosening of the comparison -- that would readmit every past
        # family, which is the bug this filter exists to prevent.
        for label in ("Prnt of Alum", "Parent of Alumni", "Parent of Past Student"):
            self.assertIsNone(self.resolve(label), label)
