"""Start the watcher automatically at login on macOS, using a LaunchAgent.

The LaunchAgent is a small settings file in ~/Library/LaunchAgents that tells macOS to run
`downloads-organizer --watch --apply --no-ai FOLDER` at login and restart it if it stops.
Gemini is never used in the background: the API key lives in your shell, not in the LaunchAgent,
and it should not be written to a settings file.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from . import paths

LABEL = "com.smart-downloads-organizer.watcher"


def plist_path() -> Path:
    return paths.LAUNCH_AGENTS_DIR / f"{LABEL}.plist"


def build_plist(target: Path, config: Path | None = None) -> dict:
    args = [sys.executable, "-m", "downloads_organizer", str(target), "--watch", "--apply", "--no-ai"]
    if config is not None:
        args += ["--config", str(config)]
    return {
        "Label": LABEL,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": str(paths.WATCH_LOG),
        "StandardErrorPath": str(paths.WATCH_LOG),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},  # so the log updates as it happens
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _require_macos() -> None:
    if sys.platform != "darwin":
        sys.exit("--install-watcher and --uninstall-watcher only work on macOS. Run --watch in a terminal instead.")


def install(target: Path, config: Path | None = None, assume_yes: bool = False) -> None:
    _require_macos()
    print(
        f"This starts a background watcher at every login. It moves new files in {target}\n"
        "into folders as soon as they finish downloading (no Gemini; unknown files go to Other).\n"
        f"Log: {paths.WATCH_LOG}\n"
        "Each batch writes an undo log, and --uninstall-watcher stops it."
    )
    if not assume_yes:
        answer = input("\nInstall the watcher? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing installed.")
            return

    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.WATCH_LOG.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        plistlib.dump(build_plist(target, config), f)

    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{LABEL}")  # replace a previous install; fails harmlessly if none
    result = _launchctl("bootstrap", domain, str(path))
    if result.returncode != 0:
        sys.exit(f"Wrote {path}, but launchctl couldn't start it: {result.stderr.strip() or result.returncode}")

    print(f"\nInstalled and running. Settings file: {path}")
    print(
        "If the log shows 'Operation not permitted', allow Python to access your Downloads folder in\n"
        "System Settings > Privacy & Security > Files and Folders (or Full Disk Access)."
    )


def uninstall() -> None:
    _require_macos()
    path = plist_path()
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    if path.exists():
        path.unlink()
        print(f"Watcher stopped and removed ({path}).")
    else:
        print("No watcher was installed.")
    print("Your sorted files and undo logs are untouched.")
