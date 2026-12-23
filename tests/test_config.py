"""Tests for YAML config loading and validation.

The validation here is the main defense against a config that looks fine but
behaves wrongly against the live API -- a stale key that is silently ignored, a
query parameter Veracross rejects with a 400, or an example placeholder left in
place producing a confusing vendor 404.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import ConfigError, load_config  # noqa: E402

BASE = """
veracross:
  school_route: thehill
  client_id: abc123
  client_secret: secret123
  populations:
    students:
      endpoint: students
      scope: students:list
      params: {role: 1}
    parents:
      endpoint: parents
      scope: parents:list
      enabled: false
emma:
  account_id: "1234567"
  public_key: pub123
  private_key: priv123
"""


def write(text: str) -> str:
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".yaml", delete=False, encoding="utf-8"
    )
    handle.write(text)
    handle.close()
    return handle.name


class LoadTests(unittest.TestCase):
    def test_loads_a_valid_file(self):
        cfg = load_config(write(BASE))
        self.assertEqual(cfg.veracross.school_route, "thehill")
        self.assertEqual(cfg.emma.account_id, "1234567")

    def test_builds_urls_from_school_route(self):
        cfg = load_config(write(BASE))
        self.assertEqual(
            cfg.veracross.token_endpoint,
            "https://accounts.veracross.com/thehill/oauth/token",
        )
        self.assertEqual(
            cfg.veracross.data_base, "https://api.veracross.com/thehill/v3"
        )

    def test_missing_file_is_an_error(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config("/nonexistent/config.yaml")
        self.assertIn("not found", str(ctx.exception))

    def test_missing_required_value_is_reported(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(BASE.replace("client_secret: secret123", "")))
        self.assertIn("client_secret", str(ctx.exception))


class ScopeTests(unittest.TestCase):
    def test_scopes_derive_from_enabled_populations_only(self):
        cfg = load_config(write(BASE))
        # parents is disabled, so its scope must not be requested.
        self.assertEqual(cfg.veracross.scopes, ("students:list",))

    def test_extra_scopes_are_appended(self):
        text = BASE.replace(
            "  client_id: abc123", "  extra_scopes: [students:update]\n  client_id: abc123"
        )
        cfg = load_config(write(text))
        self.assertIn("students:update", cfg.veracross.scopes)

    def test_all_populations_disabled_is_an_error(self):
        text = BASE.replace(
            "      params: {role: 1}", "      params: {role: 1}\n      enabled: false"
        )
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(text))
        self.assertIn("disabled", str(ctx.exception))


class RejectionTests(unittest.TestCase):
    """Config mistakes that would otherwise surface as confusing API errors."""

    def test_rejects_page_size_as_a_query_parameter(self):
        # Veracross paginates via headers and 400s on unknown query params.
        text = BASE.replace("params: {role: 1}", "params: {page_size: 100}")
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(text))
        self.assertIn("X-Page-Number", str(ctx.exception))

    def test_corrects_roles_to_role(self):
        text = BASE.replace("params: {role: 1}", "params: {roles: 1}")
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(text))
        self.assertIn("'role'", str(ctx.exception))

    def test_rejects_unknown_key(self):
        text = BASE.replace(
            "  school_route: thehill", "  school_route: thehill\n  scopes: [x:list]"
        )
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(text))
        self.assertIn("scopes", str(ctx.exception))

    def test_rejects_example_placeholder(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(BASE.replace("thehill", "your_school")))
        self.assertIn("placeholder", str(ctx.exception))

    def test_rejects_population_without_scope(self):
        text = BASE.replace("      scope: students:list\n", "")
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(text))
        self.assertIn("scope", str(ctx.exception))

    def test_rejects_unknown_top_level_section(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(BASE + "\nzoom:\n  account_id: x\n"))
        self.assertIn("zoom", str(ctx.exception))

    def test_rejects_bad_log_level(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(write(BASE + "\noptions:\n  log_level: LOUD\n"))
        self.assertIn("log_level", str(ctx.exception))


class DefaultTests(unittest.TestCase):
    def test_population_inherits_default_page_size(self):
        cfg = load_config(write(BASE.replace("  client_id:", "  page_size: 250\n  client_id:")))
        self.assertEqual(cfg.veracross.population("students").page_size, 250)

    def test_population_overrides_page_size(self):
        text = BASE.replace(
            "      params: {role: 1}", "      params: {role: 1}\n      page_size: 25"
        )
        self.assertEqual(load_config(write(text)).veracross.population("students").page_size, 25)

    def test_dry_run_defaults_on(self):
        self.assertTrue(load_config(write(BASE)).options.dry_run)

    def test_relative_paths_resolve_against_project_root(self):
        cfg = load_config(write(BASE))
        self.assertTrue(cfg.paths.log_dir.is_absolute())
        self.assertEqual(cfg.paths.log_dir.name, "logs")

    def test_secret_values_collects_credentials_for_redaction(self):
        secrets = load_config(write(BASE)).secret_values
        self.assertIn("secret123", secrets)
        self.assertIn("priv123", secrets)


if __name__ == "__main__":
    unittest.main()


ALIAS_CONFIG = """
veracross:
  school_route: thehill
  client_id: abc123
  client_secret: secret123
  populations:
    staff_faculty:
      endpoint: staff_faculty
      scope: staff_faculty:list
      role_field: roles
      role_priority: [Faculty, Staff, Staff-Other]
      role_aliases:
        Staff-Other: [Staff-Oth]
emma:
  account_id: "1234567"
  public_key: pub123
  private_key: priv123
"""


class RoleAliasConfigTests(unittest.TestCase):
    def population(self, text: str):
        cfg = load_config(write(text))
        return cfg.veracross.populations[0]

    def test_aliases_are_parsed_and_applied(self):
        pop = self.population(ALIAS_CONFIG)
        self.assertEqual(pop.role_aliases, {"Staff-Other": ("Staff-Oth",)})
        self.assertEqual(pop.role_for({"roles": "Staff-Oth"}), "Staff-Other")

    def test_alias_for_an_unlisted_role_is_rejected(self):
        # A typo here would silently match nobody -- the exact failure aliases
        # exist to prevent -- so it has to be an error at load time.
        text = ALIAS_CONFIG.replace("Staff-Other: [Staff-Oth]", "Staf-Other: [Staff-Oth]")
        with self.assertRaises(ConfigError) as caught:
            self.population(text)
        self.assertIn("role_priority", str(caught.exception))

    def test_empty_alias_list_is_rejected(self):
        text = ALIAS_CONFIG.replace("Staff-Other: [Staff-Oth]", "Staff-Other: []")
        with self.assertRaises(ConfigError):
            self.population(text)

    def test_alias_must_be_a_mapping(self):
        text = ALIAS_CONFIG.replace(
            "      role_aliases:\n        Staff-Other: [Staff-Oth]\n",
            "      role_aliases: [Staff-Oth]\n",
        )
        with self.assertRaises(ConfigError):
            self.population(text)
