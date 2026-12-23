"""Configuration loading and validation.

A single YAML file holds both credentials and settings, matching the pattern in
ZoomStudentSync and MedicatExportV2. Anything not present falls back to the
defaults below, so the file only needs to carry what differs.

Paths resolve against this file's directory rather than the current working
directory, because Windows Task Scheduler launches jobs with an arbitrary CWD.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


class ConfigError(Exception):
    """The config file is missing, malformed, or incomplete."""


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PopulationConfig:
    """One Veracross collection this integration reads."""

    name: str
    endpoint: str
    scope: str
    params: Dict[str, Any] = field(default_factory=dict)
    page_size: int = 100
    max_pages: int = 500
    enabled: bool = True
    # --- push settings. A population is pushed to Emma only if it carries a
    # --- role rule: either a literal emma_role, or a role_priority list.
    emma_role: str = ""
    """Literal Role value for every record, when the endpoint needs no filter."""
    role_field: str = "roles"
    """Record field holding the role list."""
    role_exclude: Tuple[str, ...] = ()
    """Roles that disqualify a record outright, matched as substrings. Beats
    role_priority: a parent of an alumnus carries the plain Parent role
    alongside the qualifier, so the qualifier is the only discriminator."""
    role_priority: Tuple[str, ...] = ()
    """Roles to accept, highest precedence first. A record holding none of
    these is not pushed -- this is what excludes parents of alumni, who carry a
    different role, from the parent push."""
    role_aliases: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    """Other Veracross spellings that mean a role_priority entry. Veracross
    abbreviates some role names ("Staff-Oth" for Staff-Other), and an
    abbreviation cannot be matched by normalizing punctuation alone."""
    field_map: Dict[str, str] = field(default_factory=dict)
    """Overrides emma.field_map for this population only. Empty = use the
    shared map."""

    @property
    def is_push_target(self) -> bool:
        """True when this population has a role rule and so can be pushed."""
        return bool(self.emma_role or self.role_priority)

    def role_for(self, record: Dict[str, Any], value_lists: Dict[str, Any] | None = None):
        """Return this record's Emma Role, or None if it does not qualify."""
        from roles import is_excluded, resolve_role

        if self.role_exclude and is_excluded(
            record, self.role_field, self.role_exclude, value_lists
        ):
            return None
        if self.role_priority:
            return resolve_role(
                record, self.role_field, self.role_priority, value_lists,
                aliases=self.role_aliases,
            )
        return self.emma_role or None

    def labels_for(self, record: Dict[str, Any], value_lists: Dict[str, Any] | None = None):
        """Every role label on a record, for diagnostics."""
        from roles import role_labels

        return role_labels(record, self.role_field, value_lists)


@dataclass(frozen=True)
class VeracrossConfig:
    school_route: str
    client_id: str
    client_secret: str
    populations: Tuple[PopulationConfig, ...]
    token_url: str = "https://accounts.veracross.com"
    api_base: str = "https://api.veracross.com"
    api_version: str = "v3"
    page_size: int = 100
    max_pages: int = 500
    extra_scopes: Tuple[str, ...] = ()

    @property
    def token_endpoint(self) -> str:
        return "{0}/{1}/oauth/token".format(
            self.token_url.rstrip("/"), self.school_route
        )

    @property
    def data_base(self) -> str:
        return "{0}/{1}/{2}".format(
            self.api_base.rstrip("/"), self.school_route, self.api_version
        )

    @property
    def enabled_populations(self) -> Tuple[PopulationConfig, ...]:
        return tuple(p for p in self.populations if p.enabled)

    @property
    def scopes(self) -> Tuple[str, ...]:
        """Scopes to request: derived from enabled populations, plus extras.

        Deriving rather than listing separately means the scope request and the
        endpoints actually called cannot drift apart.
        """
        derived = [p.scope for p in self.enabled_populations if p.scope]
        seen: List[str] = []
        for scope in derived + list(self.extra_scopes):
            if scope not in seen:
                seen.append(scope)
        return tuple(seen)

    def population(self, name: str) -> PopulationConfig:
        for pop in self.populations:
            if pop.name == name:
                return pop
        known = ", ".join(p.name for p in self.populations)
        raise ConfigError(
            "No population named '{0}'. Configured: {1}".format(name, known)
        )


@dataclass(frozen=True)
class EmmaConfig:
    account_id: str
    public_key: str
    private_key: str
    api_base: str = "https://api.e2ma.net"
    page_size: int = 500
    # Group that `push` adds members to, if any. Emma calls this
    # member_group_id. 0 means no group: members are added to the account and
    # segmented on the Role field instead.
    group_id: int = 0
    # Emma field shortcut_name that receives the computed Role. Empty means
    # Role is not written.
    role_field: str = ""
    # Members per import request. Emma accepts large imports, but splitting
    # keeps one oversized request from failing a whole run.
    import_batch_size: int = 1000
    # Veracross field supplying the Emma member email. Emma keys members on
    # email, so a record without one cannot become a member at all.
    email_field: str = "email_1"
    # Veracross field -> Emma field shortcut_name.
    field_map: Dict[str, str] = field(default_factory=dict)
    # Safety valve for testing against a live account. When set, every address
    # is rewritten through this pattern before it reaches Emma, so no real
    # student can be added or mailed. Supports {local}, {domain} and {id}.
    email_override: str = ""
    # When true an import updates nothing that already exists in Emma.
    add_only: bool = False

    @property
    def account_base(self) -> str:
        return "{0}/{1}".format(self.api_base.rstrip("/"), self.account_id)


@dataclass(frozen=True)
class PathsConfig:
    log_dir: Path
    data_dir: Path


@dataclass(frozen=True)
class OptionsConfig:
    dry_run: bool = True
    log_level: str = "INFO"
    environment: str = "development"
    request_timeout: float = 30.0
    max_attempts: int = 5
    backoff_base_seconds: float = 1.0


@dataclass(frozen=True)
class Config:
    veracross: VeracrossConfig
    emma: EmmaConfig
    paths: PathsConfig
    options: OptionsConfig
    source_path: str = ""

    @property
    def secret_values(self) -> Tuple[str, ...]:
        """Every secret literal, for the log redaction filter to scrub."""
        return tuple(
            s
            for s in (
                self.veracross.client_secret,
                self.veracross.client_id,
                self.emma.private_key,
                self.emma.public_key,
            )
            if s
        )


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #

# Values shipped in config.example.yaml. Left in place they produce confusing
# 404s from the vendor rather than an obvious local error.
PLACEHOLDERS = ("your_school", "your_client_id", "your_client_secret")

# Keys each section understands. An unrecognised key is an error rather than
# something silently ignored: a stale key left over from an older example file
# is otherwise invisible, and some of them change behaviour when dropped.
KNOWN_KEYS = {
    "veracross": (
        "school_route", "client_id", "client_secret", "token_url", "api_base",
        "api_version", "page_size", "max_pages", "extra_scopes", "populations",
    ),
    "population": (
        "endpoint", "scope", "params", "page_size", "max_pages", "enabled",
        "emma_role", "role_field", "role_priority", "role_exclude",
        "role_aliases", "field_map",
    ),
    "emma": (
        "account_id", "public_key", "private_key", "api_base", "page_size",
        "group_id", "email_field", "field_map", "email_override", "add_only",
        "role_field", "import_batch_size",
    ),
    "paths": ("log_dir", "data_dir"),
    "options": (
        "dry_run", "log_level", "environment", "request_timeout", "max_attempts",
        "backoff_base_seconds",
    ),
}

# Query parameter names that look right but are not. Veracross paginates via
# request headers and rejects these outright with a 400.
PARAM_CORRECTIONS = {"roles": "role", "page": None, "page_size": None, "per_page": None}

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _section(raw: Dict[str, Any], name: str) -> Dict[str, Any]:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError("Config section '{0}' must be a mapping.".format(name))
    return value


def _reject_unknown_keys(section: Dict[str, Any], where: str, known_as: str = "") -> None:
    known = KNOWN_KEYS.get(known_as or where, ())
    unknown = [key for key in section if key not in known]
    if unknown:
        raise ConfigError(
            "Config section '{0}' has unrecognised key(s): {1}. Recognised "
            "keys: {2}.".format(where, ", ".join(sorted(unknown)), ", ".join(known))
        )


def _reject_placeholders(section: Dict[str, Any], where: str) -> None:
    for key, value in section.items():
        if isinstance(value, str) and value.strip().lower() in PLACEHOLDERS:
            raise ConfigError(
                "Config value '{0}.{1}' is still the example placeholder "
                "({2!r}). Set it to the real value.".format(where, key, value)
            )


def _require(section: Dict[str, Any], keys: List[str], where: str) -> None:
    missing = [k for k in keys if not str(section.get(k) or "").strip()]
    if missing:
        raise ConfigError(
            "Config section '{0}' is missing required value(s): {1}".format(
                where, ", ".join(missing)
            )
        )


def _check_params(params: Dict[str, Any], where: str) -> None:
    """Catch query parameters Veracross would reject with a 400."""
    for key in params:
        if key not in PARAM_CORRECTIONS:
            continue
        correction = PARAM_CORRECTIONS[key]
        if correction:
            raise ConfigError(
                "Config value '{0}' uses the query parameter '{1}', which "
                "Veracross rejects. Use '{2}' instead.".format(where, key, correction)
            )
        raise ConfigError(
            "Config value '{0}' sets the query parameter '{1}'. Veracross "
            "paginates through the X-Page-Number / X-Page-Size request headers "
            "and rejects '{1}' as a query parameter - remove it.".format(where, key)
        )


def _as_field_map(value: Any, where: str) -> Dict[str, str]:
    """Parse a Veracross-field -> Emma-shortcut_name mapping."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(
            "Config value '{0}' must be a mapping of Veracross field to Emma "
            "field shortcut_name.".format(where)
        )
    parsed: Dict[str, str] = {}
    for vc_field, emma_field in value.items():
        if not str(emma_field or "").strip():
            raise ConfigError(
                "Config value '{0}.{1}' has no Emma field name.".format(where, vc_field)
            )
        parsed[str(vc_field)] = str(emma_field).strip()
    return parsed


def _as_alias_map(
    value: Any, where: str, priority: Tuple[str, ...]
) -> Dict[str, Tuple[str, ...]]:
    """Parse canonical-role -> other-spellings-that-mean-it.

    An alias whose key is not in role_priority is rejected rather than ignored.
    A typo there would otherwise do nothing visible, and the symptom -- a role
    silently matching nobody -- is exactly what aliases exist to prevent.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(
            "Config value '{0}' must be a mapping of a role_priority entry to "
            "the other Veracross spellings that mean it, for example\n"
            "  role_aliases:\n    Staff-Other: [Staff-Oth]".format(where)
        )
    known = {str(r).strip() for r in priority}
    parsed: Dict[str, Tuple[str, ...]] = {}
    for canonical, spellings in value.items():
        name = str(canonical).strip()
        if name not in known:
            raise ConfigError(
                "Config value '{0}.{1}' is not one of the role_priority "
                "entries ({2}). An alias renames a role you already accept; it "
                "cannot add one.".format(where, canonical, ", ".join(sorted(known)) or "none")
            )
        others = tuple(
            str(a).strip()
            for a in _as_list(spellings, "{0}.{1}".format(where, canonical))
            if str(a).strip()
        )
        if not others:
            raise ConfigError(
                "Config value '{0}.{1}' lists no alternative spellings.".format(
                    where, canonical
                )
            )
        parsed[name] = others
    return parsed


def _as_list(value: Any, where: str) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    raise ConfigError("Config value '{0}' must be a string or list.".format(where))


def _as_bool(value: Any, default: bool, where: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on"):
        return True
    if text in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(
        "Config value '{0}' must be true or false, got {1!r}.".format(where, value)
    )


def _as_int(value: Any, default: int, where: str, minimum: int = 1) -> int:
    # An empty value in YAML (`group_id: ''`) means "unset", not "invalid".
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(
            "Config value '{0}' must be a whole number, got {1!r}.".format(where, value)
        )
    if number < minimum:
        raise ConfigError(
            "Config value '{0}' must be >= {1}, got {2}.".format(where, minimum, number)
        )
    return number


def _as_float(value: Any, default: float, where: str) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ConfigError(
            "Config value '{0}' must be a number, got {1!r}.".format(where, value)
        )


def _resolve_dir(value: Any, default: str) -> Path:
    path = Path(str(value or default).strip() or default)
    return path if path.is_absolute() else (PROJECT_ROOT / path)


# --------------------------------------------------------------------------- #
# Loader
# --------------------------------------------------------------------------- #


def _load_populations(
    raw: Any, default_page_size: int, default_max_pages: int
) -> Tuple[PopulationConfig, ...]:
    if raw is None:
        raise ConfigError(
            "Config section 'veracross.populations' is required - it defines "
            "which collections to read and which scopes to request."
        )
    if not isinstance(raw, dict):
        raise ConfigError("Config section 'veracross.populations' must be a mapping.")
    if not raw:
        raise ConfigError("Config section 'veracross.populations' is empty.")

    populations: List[PopulationConfig] = []
    for name, body in raw.items():
        where = "veracross.populations.{0}".format(name)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise ConfigError("Config section '{0}' must be a mapping.".format(where))
        _reject_unknown_keys(body, where, known_as="population")

        endpoint = str(body.get("endpoint") or "").strip()
        scope = str(body.get("scope") or "").strip()
        if not endpoint:
            raise ConfigError("Config value '{0}.endpoint' is required.".format(where))
        if not scope:
            raise ConfigError(
                "Config value '{0}.scope' is required - it is both requested at "
                "token time and checked against what Veracross grants.".format(where)
            )

        params = body.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ConfigError("Config value '{0}.params' must be a mapping.".format(where))
        _check_params(params, "{0}.params".format(where))

        emma_role = str(body.get("emma_role") or "").strip()
        role_priority = tuple(
            r for r in _as_list(body.get("role_priority"), "{0}.role_priority".format(where))
            if str(r).strip()
        )
        if emma_role and role_priority:
            raise ConfigError(
                "Config section '{0}' sets both 'emma_role' and 'role_priority'. "
                "Use emma_role for a fixed label, or role_priority to pick one "
                "role per record and filter out the rest -- not both.".format(where)
            )

        populations.append(
            PopulationConfig(
                name=str(name),
                endpoint=endpoint,
                scope=scope,
                emma_role=emma_role,
                role_field=str(body.get("role_field") or "roles").strip(),
                role_priority=role_priority,
                role_exclude=tuple(
                    r for r in _as_list(
                        body.get("role_exclude"), "{0}.role_exclude".format(where)
                    ) if str(r).strip()
                ),
                role_aliases=_as_alias_map(
                    body.get("role_aliases"), "{0}.role_aliases".format(where),
                    role_priority,
                ),
                field_map=_as_field_map(
                    body.get("field_map"), "{0}.field_map".format(where)
                ),
                params={str(k): v for k, v in params.items()},
                page_size=_as_int(
                    body.get("page_size"), default_page_size,
                    "{0}.page_size".format(where),
                ),
                max_pages=_as_int(
                    body.get("max_pages"), default_max_pages,
                    "{0}.max_pages".format(where),
                ),
                enabled=_as_bool(
                    body.get("enabled"), True, "{0}.enabled".format(where)
                ),
            )
        )

    if not any(p.enabled for p in populations):
        raise ConfigError(
            "Every population in 'veracross.populations' is disabled - there is "
            "nothing to read."
        )
    return tuple(populations)


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Read and validate the YAML config at ``path``."""
    config_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        raise ConfigError(
            "Config file not found: {0}\n"
            "Copy config.example.yaml to config.yaml and fill it in.".format(config_path)
        )

    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except yaml.YAMLError as exc:
        raise ConfigError("Config file is not valid YAML: {0}".format(exc))
    except OSError as exc:
        raise ConfigError("Could not read config file: {0}".format(exc))

    if not isinstance(raw, dict):
        raise ConfigError("Config file must contain a top-level mapping.")

    vc_raw = _section(raw, "veracross")
    em_raw = _section(raw, "emma")
    pa_raw = _section(raw, "paths")
    op_raw = _section(raw, "options")

    unknown_sections = [
        k for k in raw if k not in ("veracross", "emma", "paths", "options")
    ]
    if unknown_sections:
        raise ConfigError(
            "Config has unrecognised top-level section(s): {0}. Recognised: "
            "veracross, emma, paths, options.".format(", ".join(sorted(unknown_sections)))
        )

    _require(vc_raw, ["school_route", "client_id", "client_secret"], "veracross")
    _require(em_raw, ["account_id", "public_key", "private_key"], "emma")
    _reject_placeholders(vc_raw, "veracross")
    _reject_placeholders(em_raw, "emma")
    _reject_unknown_keys(vc_raw, "veracross")
    _reject_unknown_keys(em_raw, "emma")
    _reject_unknown_keys(pa_raw, "paths")
    _reject_unknown_keys(op_raw, "options")

    vc_page_size = _as_int(vc_raw.get("page_size"), 100, "veracross.page_size")
    vc_max_pages = _as_int(vc_raw.get("max_pages"), 500, "veracross.max_pages")

    veracross = VeracrossConfig(
        school_route=str(vc_raw["school_route"]).strip(),
        client_id=str(vc_raw["client_id"]).strip(),
        client_secret=str(vc_raw["client_secret"]).strip(),
        populations=_load_populations(
            vc_raw.get("populations"), vc_page_size, vc_max_pages
        ),
        token_url=str(vc_raw.get("token_url") or VeracrossConfig.token_url),
        api_base=str(vc_raw.get("api_base") or VeracrossConfig.api_base),
        api_version=str(vc_raw.get("api_version") or VeracrossConfig.api_version),
        page_size=vc_page_size,
        max_pages=vc_max_pages,
        extra_scopes=tuple(
            _as_list(vc_raw.get("extra_scopes"), "veracross.extra_scopes")
        ),
    )

    field_map = _as_field_map(em_raw.get("field_map"), "emma.field_map")

    emma = EmmaConfig(
        account_id=str(em_raw["account_id"]).strip(),
        public_key=str(em_raw["public_key"]).strip(),
        private_key=str(em_raw["private_key"]).strip(),
        api_base=str(em_raw.get("api_base") or EmmaConfig.api_base),
        page_size=_as_int(em_raw.get("page_size"), 500, "emma.page_size"),
        group_id=_as_int(em_raw.get("group_id"), 0, "emma.group_id", minimum=0),
        email_field=str(em_raw.get("email_field") or EmmaConfig.email_field).strip(),
        field_map=field_map,
        email_override=str(em_raw.get("email_override") or "").strip(),
        add_only=_as_bool(em_raw.get("add_only"), False, "emma.add_only"),
        role_field=str(em_raw.get("role_field") or "").strip(),
        import_batch_size=_as_int(
            em_raw.get("import_batch_size"), 1000, "emma.import_batch_size"
        ),
    )

    paths = PathsConfig(
        log_dir=_resolve_dir(pa_raw.get("log_dir"), "logs"),
        data_dir=_resolve_dir(pa_raw.get("data_dir"), "data"),
    )

    log_level = str(op_raw.get("log_level") or "INFO").strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ConfigError(
            "Config value 'options.log_level' must be one of {0}, got {1!r}.".format(
                ", ".join(VALID_LOG_LEVELS), log_level
            )
        )

    options = OptionsConfig(
        dry_run=_as_bool(op_raw.get("dry_run"), True, "options.dry_run"),
        log_level=log_level,
        environment=str(op_raw.get("environment") or "development").strip(),
        request_timeout=_as_float(
            op_raw.get("request_timeout"), 30.0, "options.request_timeout"
        ),
        max_attempts=_as_int(
            op_raw.get("max_attempts"), 5, "options.max_attempts", minimum=0
        ),
        backoff_base_seconds=_as_float(
            op_raw.get("backoff_base_seconds"), 1.0, "options.backoff_base_seconds"
        ),
    )

    return Config(
        veracross=veracross,
        emma=emma,
        paths=paths,
        options=options,
        source_path=str(config_path.resolve()),
    )
