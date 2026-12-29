"""The downloads-organizer command."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, agent, duplicates, launchagent, paths, tracing, ui, watcher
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
        "--agent",
        nargs="?",
        const="",
        metavar="INSTRUCTION",
        help="let Gemini plan the moves with tools, optionally following your instruction "
        '(e.g. "tax files go to Finance/2026"); sends all loose filenames to Gemini',
    )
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
    parser.add_argument(
        "--ui", action="store_true", help="open the organizer in your browser (local only; you review, then Apply)"
    )
    parser.add_argument("--port", type=int, default=0, help="with --ui: port to use (default: any free port)")
    parser.add_argument("--no-browser", action="store_true", help="with --ui: print the link instead of opening it")
    parser.add_argument(
        "--trace-report",
        nargs="?",
        const="",
        metavar="FILE",
        help="show the timing and token breakdown of the last agent run (or of FILE)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    duplicates._hash_cache.clear()  # files may have changed since a previous call in the same process

    modes = [
        "agent",
        "watch",
        "report",
        "trash_duplicates",
        "undo",
        "install_watcher",
        "uninstall_watcher",
        "ui",
        "trace_report",
    ]
    chosen = [m for m in modes if getattr(args, m) not in (None, False)]
    if len(chosen) > 1:
        parser.error("use only one of: " + ", ".join("--" + m.replace("_", "-") for m in chosen))
    if args.agent is not None and args.no_ai:
        parser.error("--agent uses Gemini, so it can't be combined with --no-ai")
    if args.settle <= 0:
        parser.error("--settle must be more than 0 seconds")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    if args.trace_report is not None:
        show_trace(args.trace_report)
        return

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

    if args.ui:
        ui.serve(target, rules, port=args.port, open_browser=not args.no_browser)
        return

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

    if args.agent is not None:
        run_agent_mode(target, rules, args.agent, apply=args.apply)
        return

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


def run_agent_mode(target: Path, rules, instruction: str, apply: bool) -> None:
    files = list_candidate_files(target)
    if not files:
        print("Nothing to organize.")
        return
    print(agent.privacy_notice(len(files)))
    try:
        result = agent.run_agent(target, files, rules, instruction=instruction)
    except Exception as e:  # no key, network, quota, bad response
        sys.exit(f"Agent error: {e}\nNothing was moved.")
    print("\n" + agent.describe(result, target))
    trace_file = result.trace.save(paths.LOG_DIR / "traces")
    print(f"Trace: {trace_file} (see it with --trace-report)\n")
    plan = result.session.plan
    if not plan:
        print("The agent planned no moves.")
        return
    execute(target, plan, apply=apply)


def show_trace(file: str) -> None:
    path = Path(file).expanduser() if file else tracing.latest(paths.LOG_DIR / "traces")
    if path is None or not path.is_file():
        sys.exit("No agent trace yet: run --agent first." if path is None else f"No such trace: {path}")
    summary, spans = tracing.load(path)
    print(tracing.report(summary, spans))
    print(f"\n{path}")


if __name__ == "__main__":
    main()
