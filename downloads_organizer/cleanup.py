"""Move exact copies to the system Trash, after confirming."""

from __future__ import annotations

from pathlib import Path

from .duplicates import find_duplicates, same_content
from .files import all_files, in_duplicates_folder
from .report import human_size


def trash_duplicates(target: Path, assume_yes: bool = False) -> None:
    """Move exact copies to the system Trash (recoverable), keeping one copy of each file.

    The copy kept is the one outside Duplicates/, and the one without "(1)" / "copy" in its name.
    """
    files = all_files(target)
    keep_first = {f for f in files if not in_duplicates_folder(target, f)}
    duplicates = find_duplicates(files, prefer=keep_first)
    if not duplicates:
        print("No duplicates found.")
        return

    sizes = {f: f.stat().st_size for f in duplicates}
    print("These files are exact copies of another file and will be moved to the Trash:\n")
    for dup, original in sorted(duplicates.items(), key=lambda kv: -sizes[kv[0]]):
        print(f"{human_size(sizes[dup]):>10}  {dup.relative_to(target)}  (keeping {original.relative_to(target)})")
    total = f"{len(duplicates)} file(s), {human_size(sum(sizes.values()))}"

    if not assume_yes:
        answer = input(f"\nMove {total} to the Trash? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing moved.")
            return

    from send2trash import send2trash

    trashed = failed = 0
    for dup, original in duplicates.items():
        if not same_content(dup, original):  # changed or removed since we looked: don't risk it
            print(f"[SKIP] {dup.relative_to(target)}: its original changed, keeping it")
            failed += 1
            continue
        try:
            send2trash(str(dup))
        except Exception as e:
            print(f"[ERROR] {dup.relative_to(target)}: {e}")
            failed += 1
            continue
        trashed += 1
        print(f"[TRASHED] {dup.relative_to(target)}")

    print(f"\nMoved {trashed} file(s) to the Trash." + (f" {failed} skipped." if failed else ""))
    if trashed:
        print("To get one back: open the Trash in Finder, right-click the file, choose Put Back.")
