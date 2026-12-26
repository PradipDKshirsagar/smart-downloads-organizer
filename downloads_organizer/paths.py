"""Where the organizer keeps its own files. Read at call time, so tests can redirect them."""

from pathlib import Path

APP_DIR = Path.home() / ".downloads-organizer"
CONFIG_FILE = APP_DIR / "config.toml"
LOG_DIR = APP_DIR / "logs"
DEFAULT_TARGET = Path.home() / "Downloads"
WATCH_LOG = APP_DIR / "watcher.log"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
