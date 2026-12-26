"""Exact-copy detection. Only files that share a size are hashed."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

# "report (1)", "report copy", "report copy 2" -> probably the copy, not the original
COPY_SUFFIX = re.compile(r"( \(\d+\)| copy( \d+)?)$", re.IGNORECASE)


_hash_cache: dict[Path, str] = {}


def file_hash(path: Path) -> str:
    if path not in _hash_cache:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        _hash_cache[path] = h.hexdigest()
    return _hash_cache[path]


def same_content(a: Path, b: Path) -> bool:
    return a.is_file() and b.is_file() and a.stat().st_size == b.stat().st_size and file_hash(a) == file_hash(b)


def find_duplicates(files: Iterable[Path], prefer: set[Path] | None = None) -> dict[Path, Path]:
    """Return {duplicate: original} for files with identical contents.

    Files in `prefer` win as the original. Otherwise 'invoice.pdf' is kept over 'invoice (1).pdf'.
    Only files that share a size are hashed, so big unique videos are never read.
    Empty files are ignored: they are all "identical" but rarely real duplicates.
    """
    prefer = prefer or set()

    def keeper_rank(path: Path) -> tuple[bool, bool, int, str]:
        return (path not in prefer, bool(COPY_SUFFIX.search(path.stem)), len(path.name), str(path))

    by_size: dict[int, list[Path]] = defaultdict(list)
    for f in files:
        size = f.stat().st_size
        if size > 0:
            by_size[size].append(f)

    duplicates: dict[Path, Path] = {}
    for group in by_size.values():
        if len(group) < 2:
            continue
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for f in group:
            by_hash[file_hash(f)].append(f)
        for same in by_hash.values():
            if len(same) < 2:
                continue
            keeper, *copies = sorted(same, key=keeper_rank)
            for copy in copies:
                duplicates[copy] = keeper
    return duplicates
