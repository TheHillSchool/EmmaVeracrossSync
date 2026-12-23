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
        "--population",
        action="append",
        dest="populations",
        help="Limit to this population (repeatable). Default: every enabled "
        "population that has a role rule.",
    )
    push_cmd.add_argument(
        "--group-id",
        type=int,
        default=None,
        help="Emma member_group_id to add members to. Overrides emma.group_id; "
        "pass 0 for no group.",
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
        "--explain",
        metavar="EMAIL",
        help="Trace one address: show the raw Veracross record from every "
        "population it appears in, the roles parsed from it, and the exact "
        "payload Emma would receive -- or the reason it was dropped.",
    )
    push_cmd.add_argument(
        "--allow-empty-fields",
        action="store_true",
        help="Send even when a mapped field is empty on every member of a "
        "population. Off by default: that pattern means the field_map does "
        "not match the endpoint, and the members import with nothing in them.",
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


def push_populations(config: Config, names: List[str] | None):
    """Return the populations to push, in precedence order.

    Order is precedence: the first population to claim a person wins, and keeps
    its role. Employees must therefore come before parents, so a faculty member
    who is also a parent is pushed once as Faculty and their parent row is
    dropped. That is enforced here rather than left to the order keys happen to
    appear in the config file.
    """
    targets = [p for p in config.veracross.enabled_populations if p.is_push_target]
    if names:
        chosen = []
        for name in names:
            pop = config.veracross.population(name)
            if not pop.is_push_target:
                raise ConfigError(
                    "Population '{0}' has no role rule, so it cannot be pushed. "
                    "Give it emma_role or role_priority in {1}.".format(
                        name, config.source_path
                    )
                )
            chosen.append(pop)
        targets = chosen

    # Populations whose roles are a filtered subset (employees) run before
    # blanket ones (parents), so the more specific role wins a collision.
    return sorted(targets, key=lambda p: (0 if len(p.role_priority) > 1 else 1,))


def cmd_push(config: Config, args: argparse.Namespace) -> int:
    """Map Veracross populations into Emma.

    Ordering matters: everything that can be validated locally or with a read
    is done before the first irreversible write, so a misconfiguration fails
    cleanly instead of half-landing in Emma.
    """
    log = logging.getLogger("sync.push")
    emma_cfg = config.emma

    # --group-id 0 explicitly means "no group", overriding config.
    group_id = emma_cfg.group_id if args.group_id is None else args.group_id

    try:
        populations = push_populations(config, args.populations)
    except ConfigError as exc:
        print("\nCONFIGURATION ERROR\n{0}\n".format(exc), file=sys.stderr)
        return EXIT_CONFIG_ERROR

    if not populations:
        print(
            "\nNo population has a role rule, so there is nothing to push. Add "
            "emma_role or role_priority to a population in {0}.\n".format(
                config.source_path
            ),
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    emma = EmmaClient(emma_cfg, config.options)

    print()
    print(RULE)
    print(
        "PUSH: {0} -> emma account {1}{2}".format(
            ", ".join(p.name for p in populations),
            emma_cfg.account_id,
            " group {0}".format(group_id) if group_id else " (no group)",
        )
    )
    print(RULE)

    # -- preflight: confirm the Emma side matches the config -----------------
    if group_id:
        try:
            group = emma.get_group(group_id)
        except ApiError as exc:
            print("Could not read Emma group {0}: {1}".format(group_id, exc), file=sys.stderr)
            return EXIT_FAILED
        if group is None:
            print(
                "Emma has no group with member_group_id {0}.".format(group_id),
                file=sys.stderr,
            )
            return EXIT_FAILED
        print(
            "  Target group: {0!r} ({1} active member(s))".format(
                group.get("group_name"), group.get("active_count")
            )
        )
    else:
        print("  No group: members are added to the account; segment on Role.")

    try:
        shortcuts = emma.field_shortcuts()
    except ApiError as exc:
        print("Could not read Emma fields: {0}".format(exc), file=sys.stderr)
        return EXIT_FAILED

    wanted = set()
    for pop in populations:
        wanted.update((pop.field_map or emma_cfg.field_map).values())
    if emma_cfg.role_field:
        wanted.add(emma_cfg.role_field)

    unknown = sorted(name for name in wanted if name not in shortcuts)
    if unknown:
        print(
            "\nThese Emma fields do not exist in account {0}: {1}\n"
            "Available shortcut_name values: {2}\n".format(
                emma_cfg.account_id,
                ", ".join(unknown),
                ", ".join(sorted(shortcuts)) or "(none)",
            ),
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    print("  Emma fields:  {0}".format(", ".join(sorted(wanted))))
    if not emma_cfg.role_field:
        print("  NOTE: emma.role_field is unset, so Role will not be written.")

    # -- read Veracross and map ----------------------------------------------
    client = VeracrossClient(config.veracross, config.options)
    wanted_email = (args.explain or "").strip().lower()
    traced: List = []
    seen: dict = {}
    members: List[mapping.MemberPayload] = []
    reports = []
    failures: List[str] = []

    print()
    for pop in populations:
        log.info("Fetching population '%s' from /%s", pop.name, pop.endpoint)
        try:
            records = []
            for record in client.iter_records(pop):
                records.append(record)
                if wanted_email:
                    value = str(record.get(emma_cfg.email_field) or "").strip().lower()
                    if value == wanted_email:
                        traced.append((pop, record))
                if args.limit and len(records) >= args.limit:
                    log.info("Stopping '%s' at --limit %d", pop.name, args.limit)
                    break
        except ApiError as exc:
            log.error("Population '%s' failed: %s", pop.name, exc)
            print("  {0}: FAILED -- {1}".format(pop.name, exc), file=sys.stderr)
            failures.append(pop.name)
            continue

        report = mapping.build_members(
            records,
            field_map=pop.field_map or emma_cfg.field_map,
            email_field=emma_cfg.email_field,
            email_override=emma_cfg.email_override,
            role_for=pop.role_for,
            labels_for=pop.labels_for,
            role_field_name=emma_cfg.role_field,
            seen=seen,
            population=pop.name,
        )
        reports.append(report)
        members.extend(report.members)
        rendered = mapping.render_report(report)
        print(rendered)
        # Logged as well as printed: without this a completed run leaves no
        # record of what was filtered or left empty.
        for line in rendered.splitlines():
            log.info("%s", line.strip())

    if wanted_email:
        print()
        print(RULE)
        print("TRACE: {0}".format(args.explain))
        print(RULE)
        if not traced:
            print(
                "  Not found in any pushed population. Either Veracross does "
                "not carry this address in\n  students, parents or "
                "staff_faculty, or it sits in a field other than '{0}'.\n"
                "  If the member exists in Emma, this run did not create or "
                "touch it.".format(emma_cfg.email_field)
            )
        for pop, record in traced:
            print()
            print("  from population '{0}' (/{1})".format(pop.name, pop.endpoint))
            print("  raw record:")
            for key in sorted(record):
                print("    {0:<22} {1!r}".format(key, record[key]))
            labels = pop.labels_for(record)
            print("  roles parsed:   {0}".format(labels or "(none)"))
            resolved = pop.role_for(record)
            print("  role resolved:  {0}".format(resolved or "NONE -> filtered out"))
            # Scoped to this population's own members first. Searching the
            # whole run would show the payload another population produced for
            # the same person and label it "SENT", which reads as though a
            # record that was just reported as filtered had been sent anyway.
            key = str(record.get("person_pk", record.get("id")))
            own = next(
                (r.members for r in reports if r.population == pop.name), []
            )
            match = next((m for m in own if str(m.source_id) == key), None)
            if match:
                print("  SENT to Emma as:")
                print("    {0!r}".format(match.to_json()))
                continue

            elsewhere = next(
                (
                    (r.population, m)
                    for r in reports
                    for m in r.members
                    if str(m.source_id) == key or (
                        m.email.lower()
                        == str(record.get(emma_cfg.email_field) or "").strip().lower()
                    )
                ),
                None,
            )
            if elsewhere:
                print(
                    "  NOT SENT from this population -- this person is already "
                    "covered by '{0}'".format(elsewhere[0])
                )
                print("  that population sent:")
                print("    {0!r}".format(elsewhere[1].to_json()))
            else:
                print("  NOT SENT (filtered, deduped, or missing an email)")
        print(RULE)

    if failures:
        print(
            "\n{0} population(s) failed; nothing sent.".format(len(failures)),
            file=sys.stderr,
        )
        return EXIT_FAILED

    if not members:
        print("\nNothing to send.")
        return EXIT_FAILED

    # -- summary -------------------------------------------------------------
    by_role: dict = {}
    for member in members:
        by_role[member.role or "(no role)"] = by_role.get(member.role or "(no role)", 0) + 1

    print()
    print("  TOTAL: {0} member(s)".format(len(members)))
    for role, count in sorted(by_role.items(), key=lambda kv: (-kv[1], kv[0])):
        print("    {0:<16} {1}".format(role, count))

    print()
    print("  {0:<38} {1:<14} {2}".format("EMAIL", "ROLE", "FIELDS"))
    for member in members[:10]:
        shown = discovery.mask(member.email) if args.mask else member.email
        detail = ", ".join(
            "{0}={1}".format(k, discovery.mask(v) if args.mask else v)
            for k, v in sorted(member.fields.items())
        )
        print("  {0:<38} {1:<14} {2}".format(shown[:38], member.role or "", detail[:60]))
    if len(members) > 10:
        print("  ... and {0} more".format(len(members) - 10))

    # -- guard: a field_map that does not match the endpoint -----------------
    # A single always-empty field is ordinary sparse data (plenty of people
    # have no preferred name). Every mapped field empty at once is not: it
    # means this endpoint names its fields differently, and those members
    # would import carrying nothing but their address. The email echo is
    # excluded because it is populated by construction and would mask the
    # pattern.
    broken = []
    for report in reports:
        never = set(report.never_populated())
        if not never:
            continue
        pop = next(p for p in populations if p.name == report.population)
        mapped = set(pop.field_map or emma_cfg.field_map) - {emma_cfg.email_field}
        if mapped and mapped <= never:
            broken.append((report.population, sorted(never)))
    if broken:
        print()
        print("  FIELD MAP MISMATCH")
        for pop_name, fields in broken:
            print(
                "    {0}: {1} empty on every member".format(
                    pop_name, ", ".join(fields)
                )
            )
        print(
            "    Those members would import with nothing in those fields.\n"
            "    Check the endpoint's real field names:\n"
            "      python main.py discover --population {0} --limit-pages 1\n"
            "    then give that population its own field_map.".format(broken[0][0])
        )
        for pop_name, fields in broken:
            log.error(
                "Field map mismatch: %s has %s empty on every member",
                pop_name,
                ", ".join(fields),
            )

    if not args.commit:
        print()
        print(RULE)
        print(
            "PREVIEW ONLY: {0} member(s) would be sent{1}.".format(
                len(members),
                " to group {0}".format(group_id) if group_id else "",
            )
        )
        print("Re-run with --commit to send.")
        print(RULE)
        return EXIT_OK

    if broken and not args.allow_empty_fields:
        print()
        print(RULE)
        print("REFUSING TO SEND: a field map does not match its endpoint.")
        print("Fix the field_map, or pass --allow-empty-fields to send anyway.")
        print(RULE)
        return EXIT_CONFIG_ERROR

    if config.options.dry_run:
        log.warning("--commit overrides options.dry_run for this run")

    batch_size = max(1, emma_cfg.import_batch_size)
    batches = [
        members[i : i + batch_size] for i in range(0, len(members), batch_size)
    ]
    print()
    print(
        "  Sending {0} member(s) in {1} import(s)...".format(len(members), len(batches))
    )

    totals: dict = {}
    for index, batch in enumerate(batches, start=1):
        try:
            import_id = emma.import_members(
                [m.to_json() for m in batch],
                group_ids=[group_id] if group_id else (),
                add_only=emma_cfg.add_only,
                source_filename="EmmaVeracrossSync {0}".format(
                    "+".join(p.name for p in populations)
                ),
            )
        except ApiError as exc:
            log.error("Import %d of %d failed to queue: %s", index, len(batches), exc)
            print(
                "\nImport {0} of {1} failed: {2}\n"
                "{3} member(s) in earlier batches were already sent.".format(
                    index, len(batches), exc, (index - 1) * batch_size
                ),
                file=sys.stderr,
            )
            return EXIT_FAILED

        print(
            "    import {0} ({1}/{2}, {3} member(s)) queued...".format(
                import_id, index, len(batches), len(batch)
            )
        )
        try:
            status = emma.wait_for_import(import_id, timeout=args.timeout)
        except ApiError as exc:
            log.error("%s", exc)
            print("\n{0}".format(exc), file=sys.stderr)
            return EXIT_FAILED

        for key in ("adds", "updates", "errors", "skips"):
            if key in status:
                try:
                    totals[key] = totals.get(key, 0) + int(status[key])
                except (TypeError, ValueError):
                    pass

    print()
    print(RULE)
    print("IMPORT COMPLETE: {0} member(s) across {1} import(s)".format(
        len(members), len(batches)
    ))
    for key in ("adds", "updates", "errors", "skips"):
        if key in totals:
            print("  {0:<10} {1}".format(key, totals[key]))
    print(RULE)

    if group_id:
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

    log.info("Push complete: %d member(s)", len(members))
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
