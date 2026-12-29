"""Move files, write the undo log as we go, and undo a run."""

from __future__ import annotations

import json
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import paths
from .duplicates import same_content
from .rules import DUPLICATES


class MoveLog:
    """Undo log written one line per move, so it survives a crash mid-run."""

    def __init__(self) -> None:
        self.path = paths.LOG_DIR / f"moves-{datetime.now():%Y%m%d-%H%M%S-%f}.jsonl"
        self.count = 0
        self._fh = None

    def record(self, src: Path, dest: Path) -> None:
        if self._fh is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a")
        self._fh.write(json.dumps({"from": str(src), "to": str(dest)}) + "\n")
        self._fh.flush()
        self.count += 1

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()


def read_log(log_file: Path) -> list[dict[str, str]]:
    text = log_file.read_text()
    if text.lstrip().startswith("["):  # older logs were a single JSON array
        return json.loads(text)
    moves = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            moves.append(json.loads(line))
        except json.JSONDecodeError:
            print(f"[WARN] skipping unreadable log line: {line[:80]}")
    return moves


def unique_destination(dest: Path) -> Path:
    """report.pdf -> report (1).pdf if it already exists. Never overwrite."""
    if not dest.exists():
        return dest
    n = 1
    while True:
        candidate = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def blocking_file(target: Path, folder: str) -> Path | None:
    """A file sitting where one of the folders in `folder` (e.g. 'Images/Screenshots') must go."""
    path = target
    for part in Path(folder).parts:
        path = path / part
        if path.exists() and not path.is_dir():
            return path
    return None


@dataclass
class ExecuteResult:
    moved: list[tuple[Path, Path]] = field(default_factory=list)  # (from, to) for every file moved
    failed: int = 0
    log_path: Path | None = None  # the undo log, if anything moved


def execute(target: Path, plan: dict[Path, str], apply: bool) -> ExecuteResult:
    result = ExecuteResult()
    log = MoveLog() if apply else None
    outcome: dict[Path, str] = {}
    failed = 0

    try:
        for src, planned in plan.items():
            folder = planned
            # Already organized an identical copy under the same name? Then this one is a duplicate.
            if folder != DUPLICATES and same_content(src, target / folder / src.name):
                folder = DUPLICATES

            blocker = blocking_file(target, folder)
            if blocker is not None:
                print(
                    f"[ERROR] '{src.name}': a file named '{blocker.name}' is in the way of the "
                    f"'{folder}' folder. Rename it and run again."
                )
                failed += 1
                continue

            folder_path = target / folder
            dest = unique_destination(folder_path / src.name)
            if not apply:
                print(f"[DRY RUN] '{src.name}' -> '{dest.relative_to(target)}'")
                outcome[src] = folder
                continue

            try:
                folder_path.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
            except OSError as e:
                print(f"[ERROR] '{src.name}': {e}")
                failed += 1
                continue
            log.record(src, dest)
            result.moved.append((src, dest))
            outcome[src] = folder
            print(f"[MOVED] '{src.name}' -> '{dest.relative_to(target)}'")
    finally:
        if log is not None:
            log.close()
            if log.count:
                result.log_path = log.path
                print(f"\nUndo log: {log.path}\nTo revert: downloads-organizer --undo '{log.path}'")

    summarise(outcome, failed)
    if not apply:
        print("\nDry run only. Re-run with --apply to move files.")
    result.failed = failed
    return result


def summarise(outcome: dict[Path, str], failed: int = 0) -> None:
    counts: dict[str, int] = defaultdict(int)
    for folder in outcome.values():
        counts[folder] += 1
    width = max([14] + [len(f) + 2 for f in counts])
    print("\n--- Summary ---")
    for folder, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"{folder:<{width}} {n}")
    print(f"{'Total':<{width}} {len(outcome)}")
    if failed:
        print(f"{'Failed':<{width}} {failed}")


# --- UNDO ---
def remove_empty_folders(folders: set[Path], stop_at: set[Path]) -> None:
    """Remove folders the organizer created that are now empty (a lone .DS_Store counts as empty)."""
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):  # deepest first
        if folder in stop_at or not folder.is_dir():
            continue
        entries = list(folder.iterdir())
        if any(e.name != ".DS_Store" for e in entries):
            continue
        for e in entries:
            e.unlink()
        folder.rmdir()
        print(f"[CLEANED] removed empty folder {folder.name}")


def undo(log_file: Path) -> list[Path]:
    """Move files back. Returns the original paths that were restored."""
    restored: list[Path] = []
    folders: set[Path] = set()
    stop_at: set[Path] = set()
    for m in reversed(read_log(log_file)):
        src, dest = Path(m["to"]), Path(m["from"])
        stop_at.add(dest.parent)
        # every folder between the original location and where the file went, e.g. Images/Screenshots and Images
        folder = src.parent
        while folder != dest.parent and dest.parent in folder.parents:
            folders.add(folder)
            folder = folder.parent

        if not src.exists():
            print(f"[MISSING] {src}")
            continue
        if dest.exists():
            print(f"[CONFLICT] {dest} already exists, leaving {src} in place")
            continue
        shutil.move(str(src), str(dest))
        restored.append(dest)
        print(f"[RESTORED] {dest.name}")

    remove_empty_folders(folders, stop_at)
    return restored
