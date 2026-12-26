"""The downloads-organizer command."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, duplicates, launchagent, paths, watcher
from .cleanup import trash_duplicates
from .files import list_candidate_files
from .mover import execute, undo
from .planner import plan_moves
from .report import report
from .rules import DEFAULT_RULES, ConfigError, load_config


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="downloads-organizer",
        description="Sort a messy Downloads folder into category folders. Dry run unless --apply is given.",
    )
    parser.add_argument(
        "target", nargs="?", default=str(paths.DEFAULT_TARGET), help="folder to organize (default: ~/Downloads)"
    )
    parser.add_argument("--apply", action="store_true", help="actually move files")
    parser.add_argument("--no-ai", action="store_true", help="don't call Gemini")
    parser.add_argument("--flat", action="store_true", help="no subfolders like Images/Screenshots")
    parser.add_argument("--keep-duplicates", action="store_true", help="sort duplicates like any other file")
    parser.add_argument(
        "--report",
        nargs="?",
        const=10,
        type=int,
        metavar="N",
        help="show space usage, largest/oldest N files and duplicates; moves nothing",
    )
    parser.add_argument(
        "--trash-duplicates", action="store_true", help="move exact copies to the Trash, after confirming"
    )
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation (with --trash-duplicates)")
    parser.add_argument("--config", metavar="FILE", help=f"custom rules (default: {paths.CONFIG_FILE} if it exists)")
    parser.add_argument("--undo", metavar="LOG", help="revert a previous run")
    parser.add_argument(
        "--watch", action="store_true", help="keep running and sort new files as they finish downloading"
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=watcher.DEFAULT_SETTLE_SECONDS,
        metavar="SECONDS",
        help="with --watch: how long a new file must be untouched before it's sorted (default: %(default)g)",
    )
    parser.add_argument(
        "--install-watcher",
        action="store_true",
        help="macOS: run --watch --apply --no-ai in the background from every login",
    )
    parser.add_argument(
        "--uninstall-watcher", action="store_true", help="macOS: stop and remove the background watcher"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    duplicates._hash_cache.clear()  # files may have changed since a previous call in the same process

    modes = ["watch", "report", "trash_duplicates", "undo", "install_watcher", "uninstall_watcher"]
    chosen = [m for m in modes if getattr(args, m) not in (None, False)]
    if len(chosen) > 1:
        parser.error("use only one of: " + ", ".join("--" + m.replace("_", "-") for m in chosen))
    if args.settle <= 0:
        parser.error("--settle must be more than 0 seconds")

    if args.uninstall_watcher:
        launchagent.uninstall()
        return

    if args.undo:
        undo(Path(args.undo).expanduser())
        return

    config_path = Path(args.config).expanduser() if args.config else paths.CONFIG_FILE
    rules = DEFAULT_RULES
    if args.config or config_path.exists():
        try:
            rules = load_config(config_path)
        except ConfigError as e:
            sys.exit(f"Config error: {e}")

    target = Path(args.target).expanduser().resolve()
    if not target.is_dir():
        sys.exit(f"Not a directory: {target}")

    if args.report is not None:
        report(target, args.report, rules)
        return

    if args.trash_duplicates:
        trash_duplicates(target, assume_yes=args.yes)
        return

    if args.install_watcher:
        config = Path(args.config).expanduser().resolve() if args.config else None
        launchagent.install(target, config, assume_yes=args.yes)
        return

    def sort_files(files: list[Path]) -> None:
        plan = plan_moves(
            files,
            use_ai=not args.no_ai,
            dedupe=not args.keep_duplicates,
            target=target,
            smart=not args.flat,
            rules=rules,
        )
        execute(target, plan, apply=args.apply)

    if args.watch:
        if not args.apply:
            print("Preview mode: new files are reported, not moved. Add --apply to move them.")
        watcher.watch(target, sort_files, settle=args.settle)
        return

    files = list_candidate_files(target)
    if not files:
        print("Nothing to organize.")
        return
    sort_files(files)


if __name__ == "__main__":
    main()
