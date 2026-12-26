"""
Smart Downloads Organizer

Sorts the loose files in a folder into category folders:
  1. Exact duplicates (of each other, or of anything already sorted) go to Duplicates/.
  2. Known extensions are sorted by a rule table (fast, free, no AI),
     then into subfolders by filename (Images/Screenshots, Documents/Invoices & Receipts, ...).
  3. Only leftovers (unknown / no extension) are sent to Gemini, filenames only.

Dry run is the default. Every real run writes an undo log, one line per move,
so a run that crashes halfway can still be undone.

Usage:
  downloads-organizer                          # dry run on ~/Downloads
  downloads-organizer ~/Desktop --apply        # actually move files
  downloads-organizer --no-ai                  # leftovers go to "Other", no API call
  downloads-organizer --flat                   # no subfolders, just the main categories
  downloads-organizer --report                 # where is the space going? (moves nothing)
  downloads-organizer --trash-duplicates       # move exact copies to the Trash, after confirming
  downloads-organizer --config my-rules.toml   # custom categories and subfolder rules
  downloads-organizer --undo ~/.downloads-organizer/logs/moves-....jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.9/3.10
    import tomli as tomllib

APP_DIR = Path.home() / ".downloads-organizer"
CONFIG_FILE = APP_DIR / "config.toml"
LOG_DIR = APP_DIR / "logs"
DEFAULT_TARGET = Path.home() / "Downloads"
MODEL = "gemini-3.5-flash-lite"
AI_BATCH_SIZE = 100
DUPLICATES = "Duplicates"
OTHER = "Other"

# Never touch these
SKIP_SUFFIXES = {".crdownload", ".part", ".download", ".partial", ".tmp"}

# "report (1)", "report copy", "report copy 2" -> probably the copy, not the original
COPY_SUFFIX = re.compile(r"( \(\d+\)| copy( \d+)?)$", re.IGNORECASE)


# --- RULES ---
@dataclass(frozen=True)
class SubfolderRule:
    category: str
    pattern: re.Pattern[str]
    folder: str


@dataclass
class Rules:
    """Where files go: extension -> category, then filename -> subfolder (first match wins)."""

    categories: dict[str, list[str]]
    subfolders: list[SubfolderRule] = field(default_factory=list)

    @property
    def extension_map(self) -> dict[str, str]:
        return {ext: name for name, exts in self.categories.items() for ext in exts}

    @property
    def folders(self) -> list[str]:
        """What Gemini may choose from."""
        return [*self.categories, OTHER]

    def category_for(self, path: Path) -> str | None:
        return self.extension_map.get(extension_of(path))

    def subfolder_for(self, path: Path, category: str) -> str:
        for rule in self.subfolders:
            if rule.category == category and rule.pattern.search(path.name):
                return f"{category}/{rule.folder}"
        return category


def _rule(category: str, pattern: str, folder: str) -> SubfolderRule:
    return SubfolderRule(category, re.compile(pattern, re.IGNORECASE), folder)


DEFAULT_RULES = Rules(
    categories={
        "Documents": ["pdf", "doc", "docx", "txt", "md", "rtf", "odt", "pages", "key", "ppt", "pptx"],
        "Spreadsheets": ["csv", "xlsx", "xls", "numbers", "ods", "tsv"],
        "Images": ["jpg", "jpeg", "png", "gif", "webp", "heic", "svg", "bmp", "tiff"],
        "Videos": ["mp4", "mov", "webm", "mkv", "avi", "m4v"],
        "Audio": ["mp3", "wav", "m4a", "aac", "flac", "ogg"],
        "Archives": ["zip", "gz", "tgz", "tar", "rar", "7z", "bz2", "xz"],
        "Installers": ["dmg", "pkg", "exe", "msi", "app"],
        "Code": ["sql", "json", "sh", "py", "js", "ts", "rb", "html", "css", "xml", "yml", "yaml", "har"],
        "Subtitles": ["vtt", "srt"],
    },
    subfolders=[
        _rule("Images", r"^(screenshot|screen shot|cleanshot)", "Screenshots"),
        _rule("Images", r"^(img|dsc|pxl|photo)[_-]?\d", "Photos"),
        _rule("Videos", r"^(screen recording|recording|loom|kapture)|\.webm$", "Recordings"),
        _rule("Documents", r"invoice|receipt|bill\b", "Invoices & Receipts"),
        _rule("Documents", r"statement", "Statements"),
    ],
)


# --- CONFIG FILE ---
class ConfigError(Exception):
    pass


SAFE_FOLDER_NAME = re.compile(r"[^/\\.][^/\\]*")


def _check_folder_name(name: object, what: str) -> str:
    if not isinstance(name, str) or not SAFE_FOLDER_NAME.fullmatch(name) or name == DUPLICATES:
        raise ConfigError(f"{what} {name!r} is not a valid folder name")
    return name


def load_config(path: Path) -> Rules:
    """Build rules from a TOML file on top of the defaults.

    [categories] entries add a category or replace that category's extensions;
    an extension listed here is taken away from any default category.
    [[subfolders]] entries, if present, replace the default subfolder rules.
    """
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"can't read {path}: {e}") from e

    unknown = set(data) - {"categories", "subfolders"}
    if unknown:
        raise ConfigError(f"unknown section(s) {sorted(unknown)} in {path}; expected [categories] and [[subfolders]]")

    categories = {name: list(exts) for name, exts in DEFAULT_RULES.categories.items()}
    for name, exts in data.get("categories", {}).items():
        _check_folder_name(name, "category")
        if not isinstance(exts, list) or not all(isinstance(e, str) for e in exts):
            raise ConfigError(f'category {name!r} must be a list of extensions, like ["pdf", "txt"]')
        exts = [e.lower().lstrip(".") for e in exts]
        for other in categories.values():
            other[:] = [e for e in other if e not in exts]
        categories[name] = exts
    categories = {name: exts for name, exts in categories.items() if exts}

    subfolders = DEFAULT_RULES.subfolders
    if "subfolders" in data:
        subfolders = []
        for i, entry in enumerate(data["subfolders"], start=1):
            if not isinstance(entry, dict) or set(entry) != {"category", "pattern", "folder"}:
                raise ConfigError(f"subfolder rule #{i} needs exactly: category, pattern, folder")
            if entry["category"] not in categories and entry["category"] != OTHER:
                raise ConfigError(f"subfolder rule #{i}: unknown category {entry['category']!r}")
            _check_folder_name(entry["folder"], f"subfolder rule #{i}: folder")
            try:
                subfolders.append(_rule(entry["category"], entry["pattern"], entry["folder"]))
            except (re.error, TypeError) as e:
                raise ConfigError(f"subfolder rule #{i}: bad pattern {entry['pattern']!r}: {e}") from e

    return Rules(categories, subfolders)


# --- OBSERVE ---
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


def extension_of(path: Path) -> str:
    # "backup.tar.gz" -> "gz"; "Makefile" -> ""
    return path.suffix.lower().lstrip(".")


# --- DUPLICATES ---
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


# --- DECIDE: AI for leftovers only ---
class FileCategory(BaseModel):
    filename: str
    category: str


def classify_with_ai(filenames: list[str], folders: list[str] | None = None) -> dict[str, str]:
    """Ask Gemini to place unknown files into one of `folders`. Filenames only."""
    from google import genai
    from google.genai import types

    folders = folders or DEFAULT_RULES.folders
    client = genai.Client()
    results: dict[str, str] = {}

    for i in range(0, len(filenames), AI_BATCH_SIZE):
        batch = filenames[i : i + AI_BATCH_SIZE]
        prompt = (
            f"Assign each filename to exactly one of these folders: {', '.join(folders)}. "
            f"Use '{OTHER}' if unsure. Filenames:\n" + "\n".join(batch)
        )
        response = client.models.generate_content(
            model=MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=list[FileCategory],
            ),
        )
        for item in response.parsed or []:
            # Guardrail: only accept known filenames and allowed folders
            if item.filename in batch and item.category in folders:
                results[item.filename] = item.category

    return results


def plan_moves(
    files: list[Path],
    use_ai: bool,
    dedupe: bool = True,
    target: Path | None = None,
    smart: bool = True,
    rules: Rules = DEFAULT_RULES,
) -> dict[Path, str]:
    plan: dict[Path, str] = {}
    leftovers: list[Path] = []

    duplicates: dict[Path, Path] = {}
    if dedupe:
        existing = (
            [f for f in all_files(target) if f.parent != target and not in_duplicates_folder(target, f)]
            if target
            else []
        )
        candidates = set(files)
        found = find_duplicates(files + existing, prefer=set(existing))
        duplicates = {dup: orig for dup, orig in found.items() if dup in candidates}

    def place(f: Path, category: str) -> str:
        return rules.subfolder_for(f, category) if smart else category

    for f in files:
        if f in duplicates:
            plan[f] = DUPLICATES
            continue
        category = rules.category_for(f)
        if category:
            plan[f] = place(f, category)
        else:
            leftovers.append(f)

    if leftovers:
        ai_choices: dict[str, str] = {}
        if use_ai:
            print(f"Asking Gemini about {len(leftovers)} unrecognised file(s)...")
            try:
                ai_choices = classify_with_ai([f.name for f in leftovers], rules.folders)
            except Exception as e:  # no key, network, quota -> fall back safely
                print(f"[AI ERROR] {e}\nFalling back to '{OTHER}' for unrecognised files.")
        for f in leftovers:
            plan[f] = place(f, ai_choices.get(f.name, OTHER))

    return plan


# --- ACT ---
class MoveLog:
    """Undo log written one line per move, so it survives a crash mid-run."""

    def __init__(self) -> None:
        self.path = LOG_DIR / f"moves-{datetime.now():%Y%m%d-%H%M%S-%f}.jsonl"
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


def execute(target: Path, plan: dict[Path, str], apply: bool) -> None:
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
            outcome[src] = folder
            print(f"[MOVED] '{src.name}' -> '{dest.relative_to(target)}'")
    finally:
        if log is not None:
            log.close()
            if log.count:
                print(f"\nUndo log: {log.path}\nTo revert: downloads-organizer --undo '{log.path}'")

    summarise(outcome, failed)
    if not apply:
        print("\nDry run only. Re-run with --apply to move files.")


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


def undo(log_file: Path) -> None:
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
        print(f"[RESTORED] {dest.name}")

    remove_empty_folders(folders, stop_at)


# --- REPORT ---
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


# --- TRASH DUPLICATES ---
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


# --- CLI ---
def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="downloads-organizer",
        description="Sort a messy Downloads folder into category folders. Dry run unless --apply is given.",
    )
    parser.add_argument(
        "target", nargs="?", default=str(DEFAULT_TARGET), help="folder to organize (default: ~/Downloads)"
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
    parser.add_argument("--config", metavar="FILE", help=f"custom rules (default: {CONFIG_FILE} if it exists)")
    parser.add_argument("--undo", metavar="LOG", help="revert a previous run")
    args = parser.parse_args(argv)
    _hash_cache.clear()  # files may have changed since a previous call in the same process

    if args.undo:
        undo(Path(args.undo).expanduser())
        return

    config_path = Path(args.config).expanduser() if args.config else CONFIG_FILE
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

    files = list_candidate_files(target)
    if not files:
        print("Nothing to organize.")
        return

    plan = plan_moves(
        files,
        use_ai=not args.no_ai,
        dedupe=not args.keep_duplicates,
        target=target,
        smart=not args.flat,
        rules=rules,
    )
    execute(target, plan, apply=args.apply)


if __name__ == "__main__":
    main()
