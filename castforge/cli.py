# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. CastForge; Section 7 attribution terms in ATTRIBUTION.md.
"""Command-line interface for config-driven CastForge shows."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from datetime import date
from pathlib import Path
from typing import Any

from castforge import ATTRIBUTION, __version__
from castforge.config import load_config
from castforge.runner import NoEpisodeResult, run_episode
from castforge.scaffold import initialize_show
from castforge.update import (
    get_update_status,
    is_auto_update_disabled,
    is_update_check_disabled,
    mark_auto_update_notified,
    mark_update_notified,
    maybe_trigger_auto_update,
    parse_version_tuple,
    run_update,
    should_notify_auto_updated,
)
from castforge.validation import validate_project


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="castforge",
        description="Build source-transparent podcast pipelines",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"castforge {__version__}\n{ATTRIBUTION}\nLicense: AGPL-3.0-only with Section 7 attribution terms (ATTRIBUTION.md)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="create a minimal show repository")
    init_parser.add_argument("directory", nargs="?", type=Path, default=Path.cwd())

    run_parser = subparsers.add_parser("run", help="run one date-keyed episode")
    run_parser.add_argument("--config", type=Path, default=Path("podcast.yaml"))
    run_parser.add_argument("--date", dest="episode_date", type=date.fromisoformat, default=date.today())
    run_parser.add_argument("--shadow", action="store_true", help="generate artifacts without publishing RSS or R2")

    validate_parser = subparsers.add_parser("validate", help="validate manifests, RSS, and optional public audio")
    validate_parser.add_argument("--config", type=Path, default=Path("podcast.yaml"))
    validate_parser.add_argument("--date", dest="episode_date", default=None)
    validate_parser.add_argument(
        "--check-public", action="store_true",
        help="make network requests to check RSS enclosure URLs (default: local validation only)",
    )

    update_parser = subparsers.add_parser("update", help="check for or install CastForge updates")
    update_parser.add_argument("--check", action="store_true", help="check for updates without installing")
    update_parser.add_argument("--json", dest="json_output", action="store_true", help="emit machine-readable JSON")
    return parser


def _bg_check_and_auto_update() -> None:
    status = get_update_status()
    if status.update_available:
        maybe_trigger_auto_update(status)


def _maybe_print_tty_update_notice(*, json_output: bool = False) -> None:
    if is_update_check_disabled():
        return
    status = get_update_status(cached_only=True)
    if status.update_available:
        maybe_trigger_auto_update(status)
    if json_output or not sys.stderr.isatty():
        return
    if (
        status.auto_updated_to
        and parse_version_tuple(status.auto_updated_to) > parse_version_tuple(__version__)
    ):
        if should_notify_auto_updated(status.auto_updated_to):
            print(
                f"Updated castforge to v{status.auto_updated_to} in the background (active on next run).",
                file=sys.stderr,
            )
            mark_auto_update_notified(status.auto_updated_to)
        return
    if status.should_notify and status.latest_version:
        print(
            f"Update available: castforge v{__version__} -> v{status.latest_version} "
            f"({status.upgrade_command})",
            file=sys.stderr,
        )
        mark_update_notified(status.latest_version)


def _render_update_result(result: dict[str, Any], *, check_only: bool) -> None:
    if check_only:
        if not result.get("ok"):
            print(f"ERROR: {result.get('error', 'update check failed')}", file=sys.stderr)
        elif result.get("update_available"):
            print(f"Update available: castforge v{result['current_version']} -> v{result['latest_version']}")
            print(f"Upgrade ({result['install_kind']}): {result['upgrade_command']}")
        else:
            print(f"castforge v{result['current_version']} is up to date (latest: v{result['latest_version']}).")
        return

    if result.get("ok"):
        if result.get("action_required"):
            print(result.get("message") or f"Run: {result['upgrade_command']}")
        else:
            print(f"castforge updated ({result['install_kind']}).")
    else:
        print(f"ERROR: {result.get('error', 'update failed')}", file=sys.stderr)
    for step in result.get("steps", []):
        print(f"  - {step['step']}: {'OK' if step.get('ok') else 'FAILED'}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "update":
        result = run_update(check_only=args.check)
        if args.json_output:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            _render_update_result(result, check_only=args.check)
        return 0 if result.get("ok") else 1

    bg_update_thread: threading.Thread | None = None
    if not is_update_check_disabled() and (sys.stderr.isatty() or not is_auto_update_disabled()):
        bg_update_thread = threading.Thread(target=_bg_check_and_auto_update, daemon=True)
        bg_update_thread.start()

    try:
        if args.command == "init":
            for path in initialize_show(args.directory):
                print(path)
            exit_code = 0
        else:
            config = load_config(args.config)
            if args.command == "run":
                result = run_episode(config, args.episode_date, shadow=args.shadow)
                if isinstance(result, NoEpisodeResult):
                    print(result.status)
                else:
                    print(config.outputs.manifests / f"{result.episode_date}.json")
                exit_code = 0
            else:
                errors = validate_project(
                    config,
                    episode_date=args.episode_date,
                    check_public=args.check_public,
                )
                if errors:
                    for error in errors:
                        print(f"ERROR: {error}", file=sys.stderr)
                    return 1
                print("CastForge validation passed")
                exit_code = 0
    except Exception as error:
        logging.getLogger("castforge").error("%s", error)
        return 1

    if bg_update_thread is not None:
        bg_update_thread.join(timeout=0.05)
    _maybe_print_tty_update_notice(json_output=bool(getattr(args, "json_output", False)))
    return exit_code
