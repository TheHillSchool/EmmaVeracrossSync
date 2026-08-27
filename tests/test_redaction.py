"""Tests for the log redaction filter.

This one is worth having: it is the control that keeps API keys and bearer
tokens out of log files that persist on the server long after a run.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from logging_setup import REDACTED, RedactingFilter  # noqa: E402


def _record(msg, *args):
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, None)


class RedactingFilterTests(unittest.TestCase):
    SECRET = "2fda029892305d0ffa3aa0769bbe0c7f"

    def setUp(self):
        self.filter = RedactingFilter((self.SECRET,))

    def _render(self, msg, *args):
        record = _record(msg, *args)
        self.filter.filter(record)
        return record.getMessage()

    def test_masks_configured_secret_in_message(self):
        out = self._render(f"posting with client_secret {self.SECRET} now")
        self.assertNotIn(self.SECRET, out)
        self.assertIn(REDACTED, out)

    def test_masks_configured_secret_in_args(self):
        out = self._render("secret=%s", self.SECRET)
        self.assertNotIn(self.SECRET, out)

    def test_masks_bearer_token_never_registered(self):
        out = self._render("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6")
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6", out)

    def test_masks_basic_auth_header(self):
        out = self._render("Authorization: Basic ZGVtbzpwYXNzd29yZA==")
        self.assertNotIn("ZGVtbzpwYXNzd29yZA==", out)

    def test_masks_token_in_json_body(self):
        out = self._render('{"access_token": "abc123def456ghi", "expires_in": 1800}')
        self.assertNotIn("abc123def456ghi", out)
        self.assertIn("expires_in", out, "non-secret fields should survive")

    def test_leaves_ordinary_messages_alone(self):
        msg = "Veracross students: 842 record(s) across 1 page(s)"
        self.assertEqual(self._render(msg), msg)

    def test_ignores_short_values_to_avoid_false_positives(self):
        # A 3-character secret would otherwise mangle unrelated log text.
        filt = RedactingFilter(("abc",))
        record = _record("abc appears in abcdefg")
        filt.filter(record)
        self.assertEqual(record.getMessage(), "abc appears in abcdefg")


if __name__ == "__main__":
    unittest.main()
