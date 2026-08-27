"""Entry point for the Emma <-> Veracross sync.

Phase 1 (complete): configuration and connectivity.
Phase 2 (in progress): live reads from Veracross.

    python main.py check                 verify config and access to both platforms
    python main.py discover              pull each population and profile its fields
    python main.py fetch                 pull populations, optionally snapshot to disk
    python main.py push                  map a population into an Emma group

Exit codes are meaningful so Windows Task Scheduler can alert on failure:

    0   success
    1   a check or fetch failed
    2   configuration is missing or invalid
    130 interrupted
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import sys
from datetime import datetime
from pathlib import Path
from typing import List

import discovery
import mapping
from clients.base import ApiError, CheckResult
from clients.emma import EmmaClient
from clients.veracross import FetchResult, VeracrossClient
from config import Config, ConfigError, DEFAULT_CONFIG_PATH, load_config
from logging_setup import setup_logging

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG_ERROR = 2
EXIT_INTERRUPTED = 130

# ASCII only: the Windows console defaults to cp1252 and will not render box
# drawing characters cleanly under Task Scheduler.
RULE = "=" * 72


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py", description="Emma <-> Veracross integration."
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help="Path to config.yaml (default: alongside main.py).",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Log at DEBUG.")
    parser.add_argument(
        "--quiet", "-q", action="store_true", help="No console logging; file only."
    )

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("check", help="Verify configuration and API access.")

    for name, help_text in (
        ("discover", "Pull each population and profile its fields."),
        ("fetch", "Pull populations from Veracross."),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument(
            "--population",
            action="append",
            dest="populations",
            help="Limit to this population (repeatable). Default: all enabled.",
        )
        cmd.add_argument(
            "--limit-pages",
            type=int,
            default=None,
            help="Stop after this many pages per population. Use for a quick "
            "sample against live data.",
        )

    discover_cmd = sub.choices["discover"]
    discover_cmd.add_argument(
        "--show-samples",
        action="store_true",
        help="Include one masked example value per field. Off by default so "
        "the field map carries no personal data.",
    )

    push_cmd = sub.add_parser(
        "push", help="Map a Veracross population into an Emma group."
    )
    push_cmd.add_argument(
        "--population", default="students", help="Population to push (default: students)."
    )
    push_cmd.add_argument(
        "--group-id",
        type=int,
        default=None,
        help="Emma member_group_id to add members to. Overrides emma.group_id.",
    )
    push_cmd.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Use at most this many Veracross records. Strongly recommended "
        "for a first run against a live Emma account.",
    )
    push_cmd.add_argument(
        "--commit",
        action="store_true",
        help="Actually send to Emma. Without this the run previews only, "
        "regardless of options.dry_run.",
    )
    push_cmd.add_argument(
        "--mask",
        action="store_true",
        help="Mask addresses and values in the preview. Off by default -- the "
        "preview is the sanity check before sending, so it has to be legible. "
        "Use this when screen-sharing.",
    )
    push_cmd.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for the Emma import to finish (default: 300).",
    )

    fetch_cmd = sub.choices["fetch"]
    fetch_cmd.add_argument(
        "--snapshot",
        action="store_true",
        help="Write each population to paths.data_dir as JSON. This writes "
        "student and parent PII to disk.",
    )

    return parser.parse_args(argv)


def selected_populations(config: Config, names: List[str] | None):
    """Resolve --population selections against the configured populations."""
    enabled = config.veracross.enabled_populations
    if not names:
        return enabled

    chosen = []
    for name in names:
        pop = config.veracross.population(name)
        if not pop.enabled:
            raise ConfigError(
                "Population '{0}' is disabled in {1}.".format(name, config.source_path)
            )
        chosen.append(pop)
    return tuple(chosen)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_check(config: Config, args: argparse.Namespace) -> int:
    log = logging.getLogger("sync.check")
    results: List[CheckResult] = []

    for name, factory in (
        ("Veracross", lambda: VeracrossClient(config.veracross, config.options)),
        ("Emma", lambda: EmmaClient(config.emma, config.options)),
    ):
        log.info("Checking %s...", name)
        try:
            results.append(factory().check_connection())
        except Exception as exc:  # noqa: BLE001 - a check must never crash the run
            log.exception("%s check raised an unexpected error", name)
            results.append(CheckResult(name, False, "unexpected error: {0}".format(exc)))

    print()
    print(RULE)
    print("CONNECTION CHECK")
    print(RULE)
    for result in results:
        print(result.render())
        print()

    passed = sum(1 for r in results if r.ok)
    print(RULE)
    print("RESULT: {0}/{1} platform(s) verified".format(passed, len(results)))
    print(RULE)

    if passed == len(results):
        log.info("All %d platform check(s) passed", len(results))
        return EXIT_OK
    log.error("%d of %d platform check(s) failed", len(results) - passed, len(results))
    return EXIT_FAILED


def _pull(config: Config, args: argparse.Namespace):
    """Fetch the selected populations, honoring --limit-pages."""
    log = logging.getLogger("sync.fetch")
    client = VeracrossClient(config.veracross, config.options)
    populations = selected_populations(config, getattr(args, "populations", None))

    results: List[FetchResult] = []
    failures: List[str] = []

    for pop in populations:
        effective = pop
        if args.limit_pages:
            # dataclass is frozen; build a narrowed copy for the sample pull.
            from dataclasses import replace

            effective = replace(pop, max_pages=max(1, args.limit_pages))
            log.info(
                "Sampling '%s': capped at %d page(s)", pop.name, effective.max_pages
            )

        log.info("Fetching population '%s' from /%s", pop.name, pop.endpoint)
        try:
            result = client.fetch(effective)
        except ApiError as exc:
            log.error("Population '%s' failed: %s", pop.name, exc)
            failures.append(pop.name)
            continue

        # A --limit-pages run stops early by design; that is a sample, not a
        # truncated pull, so do not flag it as incomplete.
        if args.limit_pages:
            result.truncated = False
        results.append(result)
        log.info(
            "Population '%s': %d record(s) across %d page(s)",
            pop.name,
            result.count,
            result.pages,
        )

    return results, failures


def cmd_discover(config: Config, args: argparse.Namespace) -> int:
    results, failures = _pull(config, args)

    print()
    print(RULE)
    print("VERACROSS FIELD MAP")
    if not args.show_samples:
        print("(values shown only for code lists; pass --show-samples for more)")
    print(RULE)
    print()

    for result in results:
        profile = discovery.profile_records(
            result.population,
            result.endpoint,
            result.records,
            result.value_lists,
            result.truncated,
        )
        print(discovery.render_profile(profile, show_samples=args.show_samples))
        print()

    print(RULE)
    print(
        "RESULT: {0} population(s) profiled, {1} failed".format(
            len(results), len(failures)
        )
    )
    if failures:
        print("Failed: {0}".format(", ".join(failures)))
    print(RULE)
    return EXIT_FAILED if failures else EXIT_OK


def _write_snapshot(result: FetchResult, data_dir: Path, stamp: str) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "{0}_{1}.json".format(result.population, stamp)
    payload = {
        "population": result.population,
        "endpoint": result.endpoint,
        "fetched_at": stamp,
        "count": result.count,
        "pages": result.pages,
        "truncated": result.truncated,
        "value_lists": result.value_lists,
        "records": result.records,
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)

    # This file is student and parent PII. Restrict it to the owner where the
    # filesystem supports it; on Windows the directory ACL governs instead.
    if os.name != "nt":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            logging.getLogger("sync.fetch").warning(
                "Could not restrict permissions on %s", path
            )
    return path


def cmd_fetch(config: Config, args: argparse.Namespace) -> int:
    log = logging.getLogger("sync.fetch")
    results, failures = _pull(config, args)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    print()
    print(RULE)
    print("VERACROSS FETCH")
    print(RULE)
    print("  {0:<24} {1:>9} {2:>7}  {3}".format("POPULATION", "RECORDS", "PAGES", "NOTE"))

    total = 0
    for result in results:
        total += result.count
        note = "TRUNCATED - raise max_pages" if result.truncated else ""
        print(
            "  {0:<24} {1:>9} {2:>7}  {3}".format(
                result.population, result.count, result.pages, note
            )
        )

    if args.snapshot:
        print()
        print("  Snapshots (contains PII - do not sync or back up this directory):")
        for result in results:
            path = _write_snapshot(result, config.paths.data_dir, stamp)
            print("    {0}  ({1} record(s))".format(path, result.count))
            log.info("Wrote snapshot %s", path)

    print()
    print(RULE)
    print(
        "RESULT: {0} record(s) across {1} population(s), {2} failed".format(
            total, len(results), len(failures)
        )
    )
    if failures:
        print("Failed: {0}".format(", ".join(failures)))
    print(RULE)
    return EXIT_FAILED if failures else EXIT_OK


def cmd_push(config: Config, args: argparse.Namespace) -> int:
    """Map one Veracross population into an Emma group.

    Ordering matters: everything that can be validated locally or with a read
    is done before the single irreversible write, so a misconfiguration fails
    cleanly instead of half-landing in Emma.
    """
    log = logging.getLogger("sync.push")

    group_id = args.group_id or config.emma.group_id
    if not group_id:
        print(
            "\nNo Emma group specified. Set emma.group_id in {0} or pass "
            "--group-id.\n".format(config.source_path),
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    field_map = config.emma.field_map
    if not field_map:
        print(
            "\nemma.field_map is empty -- there is nothing to send. Map at "
            "least one Veracross field to an Emma field shortcut_name.\n",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    population = config.veracross.population(args.population)
    emma = EmmaClient(config.emma, config.options)

    # -- preflight: confirm the Emma side matches the config -----------------
    print()
    print(RULE)
    print("PUSH: veracross '{0}' -> emma group {1}".format(population.name, group_id))
    print(RULE)

    try:
        group = emma.get_group(group_id)
    except ApiError as exc:
        log.error("Could not read Emma group %s: %s", group_id, exc)
        print("Could not read Emma group {0}: {1}".format(group_id, exc), file=sys.stderr)
        return EXIT_FAILED

    if group is None:
        print(
            "Emma has no group with member_group_id {0}.".format(group_id),
            file=sys.stderr,
        )
        return EXIT_FAILED

    print(
        "  Target group: {0!r} (id {1}, {2} active member(s))".format(
            group.get("group_name"), group_id, group.get("active_count")
        )
    )

    try:
        shortcuts = emma.field_shortcuts()
    except ApiError as exc:
        print("Could not read Emma fields: {0}".format(exc), file=sys.stderr)
        return EXIT_FAILED

    unknown = [name for name in field_map.values() if name not in shortcuts]
    if unknown:
        print(
            "\nThese Emma fields do not exist in account {0}: {1}\n"
            "Available shortcut_name values: {2}\n".format(
                config.emma.account_id,
                ", ".join(unknown),
                ", ".join(sorted(shortcuts)) or "(none)",
            ),
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    print(
        "  Field map:    {0}".format(
            ", ".join(
                "{0} -> {1}".format(k, v) for k, v in sorted(field_map.items())
            )
        )
    )

    # -- read Veracross ------------------------------------------------------
    client = VeracrossClient(config.veracross, config.options)
    records = []
    for record in client.iter_records(population):
        records.append(record)
        if args.limit and len(records) >= args.limit:
            log.info("Stopping at --limit %d record(s)", args.limit)
            break

    report = mapping.build_members(
        records,
        field_map=field_map,
        email_field=config.emma.email_field,
        email_override=config.emma.email_override,
    )

    print()
    print(mapping.render_report(report))

    if not report.members:
        print("\nNothing to send.")
        return EXIT_FAILED

    # -- preview -------------------------------------------------------------
    print()
    print("  {0:<38} {1}".format("EMAIL", "FIELDS"))
    for member in report.members[:10]:
        shown = discovery.mask(member.email) if args.mask else member.email
        detail = ", ".join(
            "{0}={1}".format(k, discovery.mask(v) if args.mask else v)
            for k, v in sorted(member.fields.items())
        )
        print("  {0:<38} {1}".format(shown[:38], detail))
    if len(report.members) > 10:
        print("  ... and {0} more".format(len(report.members) - 10))

    # -- the write ------------------------------------------------------------
    if not args.commit:
        print()
        print(RULE)
        print(
            "PREVIEW ONLY: {0} member(s) would be added to group {1}.".format(
                len(report.members), group_id
            )
        )
        print("Re-run with --commit to send.")
        print(RULE)
        return EXIT_OK

    if config.options.dry_run:
        log.warning("--commit overrides options.dry_run for this run")

    print()
    log.info(
        "Sending %d member(s) to Emma group %s", len(report.members), group_id
    )
    try:
        import_id = emma.import_members(
            [m.to_json() for m in report.members],
            group_ids=[group_id],
            add_only=config.emma.add_only,
            source_filename="EmmaVeracrossSync {0}".format(population.name),
        )
    except ApiError as exc:
        log.error("Emma import failed to queue: %s", exc)
        print("Emma import failed: {0}".format(exc), file=sys.stderr)
        return EXIT_FAILED

    print("  Import {0} queued, waiting for Emma to process it...".format(import_id))
    try:
        status = emma.wait_for_import(import_id, timeout=args.timeout)
    except ApiError as exc:
        log.error("%s", exc)
        print("\n{0}".format(exc), file=sys.stderr)
        return EXIT_FAILED

    print()
    print(RULE)
    print("IMPORT {0} COMPLETE".format(import_id))
    for key in ("status", "adds", "updates", "errors", "skips", "member_count"):
        if key in status:
            print("  {0:<14} {1}".format(key, status[key]))
    print(RULE)

    try:
        after = emma.get_group(group_id)
        if after:
            print(
                "Group {0!r} now reports {1} active member(s).".format(
                    after.get("group_name"), after.get("active_count")
                )
            )
    except ApiError:
        pass

    log.info("Push complete: import %d", import_id)
    return EXIT_OK


COMMANDS = {
    "check": cmd_check,
    "discover": cmd_discover,
    "fetch": cmd_fetch,
    "push": cmd_push,
}


def main(argv: List[str] | None = None) -> int:
    args = parse_args(argv)
    command = args.command or "check"

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        # Logging is not configured yet, so write straight to stderr.
        print("\nCONFIGURATION ERROR\n{0}\n".format(exc), file=sys.stderr)
        return EXIT_CONFIG_ERROR

    log = setup_logging(
        level="DEBUG" if args.verbose else config.options.log_level,
        log_dir=config.paths.log_dir,
        secrets=config.secret_values,
        console=not args.quiet,
    )

    log.info(RULE)
    log.info(
        "Emma <-> Veracross '%s' starting (environment=%s, dry_run=%s)",
        command,
        config.options.environment,
        config.options.dry_run,
    )
    log.debug("Config loaded from %s", config.source_path)
    if config.options.dry_run:
        log.info("DRY_RUN is on -- no writes will be sent to either platform")

    try:
        return COMMANDS[command](config, args)
    except ConfigError as exc:
        print("\nCONFIGURATION ERROR\n{0}\n".format(exc), file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except KeyboardInterrupt:
        log.warning("Interrupted by user")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
