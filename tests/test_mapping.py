"""Tests for Veracross -> Emma member mapping.

This decides who is sent to Emma and who is silently left out, so the skip
paths matter as much as the happy path.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mapping import apply_override, build_members  # noqa: E402

FIELD_MAP = {"first_name": "first_name", "last_name": "last_name"}


def student(pk, first="Ada", last="Lovelace", email="ada@thehill.org"):
    return {
        "person_pk": pk,
        "first_name": first,
        "last_name": last,
        "email_1": email,
    }


class HappyPathTests(unittest.TestCase):
    def test_maps_fields_to_emma_shortcut_names(self):
        report = build_members([student(1)], FIELD_MAP)
        self.assertEqual(len(report.members), 1)
        member = report.members[0]
        self.assertEqual(member.email, "ada@thehill.org")
        self.assertEqual(member.fields, {"first_name": "Ada", "last_name": "Lovelace"})

    def test_to_json_shape_matches_emma_import(self):
        report = build_members([student(1)], FIELD_MAP)
        self.assertEqual(
            report.members[0].to_json(),
            {
                "email": "ada@thehill.org",
                "fields": {"first_name": "Ada", "last_name": "Lovelace"},
            },
        )

    def test_renames_fields_when_shortcut_differs(self):
        report = build_members([student(1)], {"first_name": "fname"})
        self.assertEqual(report.members[0].fields, {"fname": "Ada"})

    def test_counts_total_records(self):
        report = build_members([student(1), student(2, email="b@thehill.org")], FIELD_MAP)
        self.assertEqual(report.total_records, 2)


class EmailRequirementTests(unittest.TestCase):
    """Emma keys members on email, so a record without one cannot be sent."""

    def test_skips_record_with_no_email(self):
        report = build_members([student(1, email=None)], FIELD_MAP)
        self.assertEqual(report.members, [])
        self.assertEqual(report.no_email, [1])

    def test_skips_record_with_blank_email(self):
        report = build_members([student(1, email="   ")], FIELD_MAP)
        self.assertEqual(report.no_email, [1])

    def test_skips_malformed_email(self):
        report = build_members([student(1, email="not-an-address")], FIELD_MAP)
        self.assertEqual(report.members, [])
        self.assertEqual(report.invalid_email[0][0], 1)

    def test_skipped_records_do_not_reduce_the_others(self):
        records = [student(1), student(2, email=None), student(3, email="c@thehill.org")]
        report = build_members(records, FIELD_MAP)
        self.assertEqual(len(report.members), 2)
        self.assertEqual(report.skipped, 1)


class DeduplicationTests(unittest.TestCase):
    def test_collapses_shared_address_keeping_first(self):
        records = [student(1, first="Ada"), student(2, first="Grace")]
        report = build_members(records, FIELD_MAP)
        self.assertEqual(len(report.members), 1)
        self.assertEqual(report.members[0].fields["first_name"], "Ada")
        self.assertEqual(report.duplicate_emails, [2])

    def test_dedupe_is_case_insensitive(self):
        records = [student(1, email="Ada@THEHILL.org"), student(2, email="ada@thehill.org")]
        report = build_members(records, FIELD_MAP)
        self.assertEqual(len(report.members), 1)


class MissingFieldTests(unittest.TestCase):
    def test_omits_empty_field_rather_than_sending_blank(self):
        report = build_members([student(1, last="")], FIELD_MAP)
        self.assertNotIn("last_name", report.members[0].fields)
        self.assertEqual(report.missing_fields["last_name"], 1)

    def test_member_still_sent_when_a_field_is_missing(self):
        report = build_members([student(1, last=None)], FIELD_MAP)
        self.assertEqual(len(report.members), 1)


class OverrideTests(unittest.TestCase):
    """The safety valve that keeps a live test away from real students."""

    def test_plus_addressing_pattern(self):
        self.assertEqual(
            apply_override("ada@thehill.org", "me+vc{id}@thehill.org", 42),
            "me+vc42@thehill.org",
        )

    def test_local_and_domain_substitution(self):
        self.assertEqual(
            apply_override("ada@thehill.org", "{local}@example.test", 1),
            "ada@example.test",
        )

    def test_no_real_address_survives_an_override(self):
        records = [student(1), student(2, email="bob@thehill.org")]
        report = build_members(
            records, FIELD_MAP, email_override="me+vc{id}@thehill.org"
        )
        self.assertTrue(report.overridden)
        for member in report.members:
            self.assertTrue(member.email.startswith("me+vc"))
        self.assertEqual(
            {m.email for m in report.members},
            {"me+vc1@thehill.org", "me+vc2@thehill.org"},
        )

    def test_override_keeps_records_distinct(self):
        # {id} must vary, or dedupe would collapse everyone into one member.
        records = [student(i, email="s{0}@thehill.org".format(i)) for i in range(1, 6)]
        report = build_members(
            records, FIELD_MAP, email_override="me+vc{id}@thehill.org"
        )
        self.assertEqual(len(report.members), 5)

    def test_override_without_id_collapses_to_one(self):
        # Documents the trap: a pattern with no {id} dedupes to a single member.
        records = [student(i, email="s{0}@thehill.org".format(i)) for i in range(1, 6)]
        report = build_members(records, FIELD_MAP, email_override="me@thehill.org")
        self.assertEqual(len(report.members), 1)


if __name__ == "__main__":
    unittest.main()
