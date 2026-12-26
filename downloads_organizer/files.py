"""Which files to look at."""

from __future__ import annotations

import os
from pathlib import Path

from .rules import DUPLICATES

# Never touch these
SKIP_SUFFIXES = {".crdownload", ".part", ".download", ".partial", ".tmp"}


def is_candidate(f: Path) -> bool:
    return f.is_file() and not f.is_symlink() and not f.name.startswith(".") and f.suffix.lower() not in SKIP_SUFFIXES


def list_candidate_files(target: Path, verbose: bool = True) -> list[Path]:
    """Loose files directly inside target: the ones we organize."""
    files = []
    for f in sorted(target.iterdir()):
        if verbose and f.is_file() and f.suffix.lower() in SKIP_SUFFIXES:
            print(f"[SKIP] '{f.name}' (download in progress)")
        if is_candidate(f):
            files.append(f)
    return files


def all_files(target: Path) -> list[Path]:
    """Every file under target, including subfolders (hidden folders skipped)."""
    found = []
    for root, dirs, names in os.walk(target):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            f = Path(root) / name
            if is_candidate(f):
                found.append(f)
    return found


def in_duplicates_folder(target: Path, f: Path) -> bool:
    return f.parent != target and f.relative_to(target).parts[0] == DUPLICATES
