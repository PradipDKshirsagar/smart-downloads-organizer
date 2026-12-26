"""Read-only overview: what takes space, what is old, what is duplicated."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from pathlib import Path

from .duplicates import find_duplicates
from .files import all_files
from .rules import DEFAULT_RULES, OTHER, Rules


def human_size(n: float) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def report(target: Path, top: int, rules: Rules = DEFAULT_RULES) -> None:
    """Read-only overview of everything under target, sorted or not."""
    files = all_files(target)
    if not files:
        print("Nothing to report.")
        return

    sizes = {f: f.stat().st_size for f in files}
    rel = {f: str(f.relative_to(target)) for f in files}
    loose = sum(1 for f in files if f.parent == target)

    print(f"{len(files)} files, {human_size(sum(sizes.values()))} in {target}")
    if loose:
        print(f"{loose} loose file(s) not sorted yet. Run without --report to sort them.")

    def table(title: str, key) -> None:
        groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for f in files:
            groups[key(f)][0] += 1
            groups[key(f)][1] += sizes[f]
        width = max(len(g) for g in groups) + 2
        print(f"\n--- {title} ---")
        for name, (count, size) in sorted(groups.items(), key=lambda kv: -kv[1][1]):
            print(f"{name:<{width}} {count:>6} files  {human_size(size):>10}")

    table("Space by file type", lambda f: rules.category_for(f) or OTHER)
    table("Space by folder", lambda f: "(top level)" if f.parent == target else f.relative_to(target).parts[0])

    print(f"\n--- {top} largest files ---")
    for f in sorted(files, key=lambda f: -sizes[f])[:top]:
        print(f"{human_size(sizes[f]):>10}  {rel[f]}")

    print(f"\n--- {top} oldest files ---")
    now = datetime.now().timestamp()
    for f in sorted(files, key=lambda f: f.stat().st_mtime)[:top]:
        days = int((now - f.stat().st_mtime) // 86400)
        print(f"{days:>6} days  {rel[f]}")

    duplicates = find_duplicates(files)
    print("\n--- Duplicates ---")
    if not duplicates:
        print("None found.")
    else:
        wasted = sum(sizes[d] for d in duplicates)
        print(f"{len(duplicates)} duplicate files, {human_size(wasted)} reclaimable")
        for dup, original in sorted(duplicates.items(), key=lambda kv: -sizes[kv[0]])[:top]:
            print(f"{human_size(sizes[dup]):>10}  {rel[dup]}  (same as {rel[original]})")
        print("Run with --trash-duplicates to move them to the Trash.")
