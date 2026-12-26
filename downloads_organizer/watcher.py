"""Watch a folder and sort new downloads once they have finished.

A file counts as finished when nothing has happened to it for `settle` seconds. Browsers download
into a temporary file (.crdownload, .part) and rename it at the end; temporary files are ignored, so
the rename is what wakes us up. Only files that appear after the watcher starts are touched.
"""

from __future__ import annotations

import signal
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import duplicates
from .files import SKIP_SUFFIXES, is_candidate

DEFAULT_SETTLE_SECONDS = 5.0


class Watcher:
    """Collects file events and hands over files that have been quiet for `settle` seconds.

    Kept free of watchdog so the timing rules can be tested with a fake clock.
    """

    def __init__(
        self,
        target: Path,
        on_batch: Callable[[list[Path]], None],
        settle: float = DEFAULT_SETTLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        existing: set[Path] | None = None,
    ) -> None:
        self.target = target
        # Files already here when watching started are never touched, even if the system reports a late
        # event for them (macOS delivers file events in batches, so that happens).
        self.existing = set(existing or ())
        self.on_batch = on_batch
        self.settle = settle
        self.clock = clock
        self._pending: dict[Path, float] = {}  # file -> time of its last event
        self._lock = threading.Lock()

    def notify(self, path: str | Path) -> None:
        """A file was created, changed or renamed into place."""
        path = Path(path)
        if path.parent.resolve() != self.target:
            return  # inside a subfolder, e.g. a file we just sorted
        if path.name.startswith(".") or path.suffix.lower() in SKIP_SUFFIXES:
            return  # hidden file or a download still in progress
        if self.target / path.name in self.existing:
            return
        with self._lock:
            self._pending[self.target / path.name] = self.clock()

    def forget(self, path: str | Path) -> None:
        """A file was deleted or renamed away: a new file with that name later counts as new."""
        path = self.target / Path(path).name
        self.existing.discard(path)
        with self._lock:
            self._pending.pop(path, None)

    def tick(self) -> None:
        """Sort every file that has been quiet long enough."""
        now = self.clock()
        with self._lock:
            ready = [p for p, last in self._pending.items() if now - last >= self.settle]
            for p in ready:
                del self._pending[p]
        ready = sorted(p for p in ready if is_candidate(p))  # gone, renamed again, or now a folder: skip
        if ready:
            self.on_batch(ready)

    @property
    def waiting(self) -> int:
        with self._lock:
            return len(self._pending)


def _event_handler(watcher: Watcher):
    from watchdog.events import FileSystemEventHandler

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event) -> None:
            if event.is_directory:
                return
            if event.event_type == "moved":
                watcher.forget(event.src_path)
                watcher.notify(event.dest_path)  # e.g. report.pdf.crdownload -> report.pdf
            elif event.event_type == "deleted":
                watcher.forget(event.src_path)
            elif event.event_type in ("created", "modified", "closed"):
                watcher.notify(event.src_path)

    return Handler()


def watch(
    target: Path,
    sort_files: Callable[[list[Path]], None],
    settle: float = DEFAULT_SETTLE_SECONDS,
    stop: threading.Event | None = None,
    poll: float = 0.5,
) -> None:
    """Run until Ctrl+C (or until `stop` is set), sorting new files as they finish downloading."""
    from watchdog.observers import Observer

    def on_batch(files: list[Path]) -> None:
        print(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] {len(files)} new file(s)", flush=True)
        duplicates._hash_cache.clear()  # files may have changed since the last batch
        try:
            sort_files(files)
        except Exception as e:  # never let one bad batch stop the watcher
            print(f"[ERROR] sorting failed: {e}")
        sys.stdout.flush()  # keep the log current when running in the background

    existing = {f for f in target.iterdir() if f.is_file()}  # taken before watching starts
    watcher = Watcher(target, on_batch, settle, existing=existing)
    observer = Observer()
    observer.schedule(_event_handler(watcher), str(target), recursive=False)
    observer.start()
    print(f"Watching {target}. New files are sorted {settle:g}s after they finish. Press Ctrl+C to stop.", flush=True)
    stop = stop or threading.Event()
    _stop_on_sigterm(stop)
    try:
        while not stop.is_set():
            stop.wait(poll)
            watcher.tick()
    except KeyboardInterrupt:
        stop.set()
        print()
    finally:
        observer.stop()
        observer.join()
    if stop.is_set():
        print("Stopped watching.", flush=True)


def _stop_on_sigterm(stop: threading.Event) -> None:
    """macOS stops background jobs (launchctl bootout, logout) with SIGTERM: finish the current batch, then exit."""
    if threading.current_thread() is not threading.main_thread():
        return  # signal handlers can only be set from the main thread (tests run watch() in a thread)
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
