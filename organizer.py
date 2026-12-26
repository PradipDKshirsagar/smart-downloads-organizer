"""
Smart Downloads Organizer

Sorts the loose files in a folder into category folders:
  1. Exact duplicates (of each other, or of anything already sorted) go to Duplicates/.
  2. Known extensions are sorted by a fixed rule table (fast, free, no AI),
     then into subfolders by filename (Images/Screenshots, Documents/Invoices & Receipts, ...).
  3. Only leftovers (unknown / no extension) are sent to Gemini, filenames only.

Dry run is the default. Every real run writes an undo log, one line per move,
so a run that crashes halfway can still be undone.

Usage:
  python organizer.py                      # dry run on ./test_downloads
  python organizer.py ~/Downloads          # dry run on Downloads
  python organizer.py ~/Downloads --apply  # actually move files
  python organizer.py ~/Downloads --no-ai  # leftovers go to "Other", no API call
  python organizer.py ~/Downloads --flat   # no subfolders, just the main categories
  python organizer.py ~/Downloads --report # where is the space going? (moves nothing)
  python organizer.py --undo logs/moves-20261226-101500-123456.jsonl
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from pydantic import BaseModel

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_TARGET = PROJECT_DIR / "test_downloads"
LOG_DIR = PROJECT_DIR / "logs"
MODEL = "gemini-3.5-flash-lite"
AI_BATCH_SIZE = 100

# --- RULES: extension -> folder ---
CATEGORIES: Dict[str, List[str]] = {
    "Documents": ["pdf", "doc", "docx", "txt", "md", "rtf", "odt", "pages", "key", "ppt", "pptx"],
    "Spreadsheets": ["csv", "xlsx", "xls", "numbers", "ods", "tsv"],
    "Images": ["jpg", "jpeg", "png", "gif", "webp", "heic", "svg", "bmp", "tiff"],
    "Videos": ["mp4", "mov", "webm", "mkv", "avi", "m4v"],
    "Audio": ["mp3", "wav", "m4a", "aac", "flac", "ogg"],
    "Archives": ["zip", "gz", "tgz", "tar", "rar", "7z", "bz2", "xz"],
    "Installers": ["dmg", "pkg", "exe", "msi", "app"],
    "Code": ["sql", "json", "sh", "py", "js", "ts", "rb", "html", "css", "xml", "yml", "yaml", "har"],
    "Subtitles": ["vtt", "srt"],
}
EXTENSION_MAP = {ext: folder for folder, exts in CATEGORIES.items() for ext in exts}
ALLOWED_FOLDERS = list(CATEGORIES) + ["Other"]  # what Gemini may choose from
DUPLICATES = "Duplicates"

# --- RULES: filename -> subfolder inside a category (first match wins) ---
SUBFOLDER_RULES: List[Tuple[str, "re.Pattern[str]", str]] = [
    ("Images", re.compile(r"^(screenshot|screen shot|cleanshot)", re.I), "Screenshots"),
    ("Images", re.compile(r"^(img|dsc|pxl|photo)[_-]?\d", re.I), "Photos"),
    ("Videos", re.compile(r"^(screen recording|recording|loom|kapture)|\.webm$", re.I), "Recordings"),
    ("Documents", re.compile(r"invoice|receipt|bill\b", re.I), "Invoices & Receipts"),
    ("Documents", re.compile(r"statement", re.I), "Statements"),
]

# Never touch these
SKIP_SUFFIXES = {".crdownload", ".part", ".download", ".partial", ".tmp"}

# "report (1)", "report copy", "report copy 2" -> probably the copy, not the original
COPY_SUFFIX = re.compile(r"( \(\d+\)| copy( \d+)?)$", re.IGNORECASE)


# --- OBSERVE ---
def is_candidate(f: Path) -> bool:
    return f.is_file() and not f.is_symlink() and not f.name.startswith(".") and f.suffix.lower() not in SKIP_SUFFIXES


def list_candidate_files(target: Path, verbose: bool = True) -> List[Path]:
    """Loose files directly inside target: the ones we organize."""
    files = []
    for f in sorted(target.iterdir()):
        if verbose and f.is_file() and f.suffix.lower() in SKIP_SUFFIXES:
            print(f"[SKIP] '{f.name}' (download in progress)")
        if is_candidate(f):
            files.append(f)
    return files


def all_files(target: Path) -> List[Path]:
    """Every file under target, including subfolders (hidden folders skipped)."""
    found = []
    for root, dirs, names in os.walk(target):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            f = Path(root) / name
            if is_candidate(f):
                found.append(f)
    return found


def extension_of(path: Path) -> str:
    # "backup.tar.gz" -> "gz"; "Makefile" -> ""
    return path.suffix.lower().lstrip(".")


def subfolder_for(path: Path, category: str) -> str:
    for rule_category, pattern, subfolder in SUBFOLDER_RULES:
        if rule_category == category and pattern.search(path.name):
            return f"{category}/{subfolder}"
    return category


# --- DUPLICATES ---
_hash_cache: Dict[Path, str] = {}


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


def find_duplicates(files: Iterable[Path], prefer: Optional[Set[Path]] = None) -> Dict[Path, Path]:
    """Return {duplicate: original} for files with identical contents.

    Files in `prefer` (already-sorted files) win as the original. Otherwise
    'invoice.pdf' is kept over 'invoice (1).pdf'.
    Only files that share a size are hashed, so big unique videos are never read.
    Empty files are ignored: they are all "identical" but rarely real duplicates.
    """
    prefer = prefer or set()

    def keeper_rank(path: Path) -> Tuple[bool, bool, int, str]:
        return (path not in prefer, bool(COPY_SUFFIX.search(path.stem)), len(path.name), str(path))

    by_size: Dict[int, List[Path]] = defaultdict(list)
    for f in files:
        size = f.stat().st_size
        if size > 0:
            by_size[size].append(f)

    duplicates: Dict[Path, Path] = {}
    for group in by_size.values():
        if len(group) < 2:
            continue
        by_hash: Dict[str, List[Path]] = defaultdict(list)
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


def classify_with_ai(filenames: List[str]) -> Dict[str, str]:
    """Ask Gemini to place unknown files into one of ALLOWED_FOLDERS. Filenames only."""
    from google import genai
    from google.genai import types

    client = genai.Client()
    results: Dict[str, str] = {}

    for i in range(0, len(filenames), AI_BATCH_SIZE):
        batch = filenames[i : i + AI_BATCH_SIZE]
        prompt = (
            "Assign each filename to exactly one of these folders: "
            f"{', '.join(ALLOWED_FOLDERS)}. "
            "Use 'Other' if unsure. Filenames:\n" + "\n".join(batch)
        )
        response = client.models.generate_content(
            model=MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=List[FileCategory],
            ),
        )
        for item in response.parsed or []:
            # Guardrail: only accept known filenames and allowed folders
            if item.filename in batch and item.category in ALLOWED_FOLDERS:
                results[item.filename] = item.category

    return results


def sorted_files(target: Path) -> List[Path]:
    """Files already inside subfolders of target (excluding Duplicates/)."""
    return [f for f in all_files(target)
            if f.parent != target and f.relative_to(target).parts[0] != DUPLICATES]


def plan_moves(files: List[Path], use_ai: bool, dedupe: bool = True,
               target: Optional[Path] = None, smart: bool = True) -> Dict[Path, str]:
    plan: Dict[Path, str] = {}
    leftovers: List[Path] = []

    duplicates: Dict[Path, Path] = {}
    if dedupe:
        existing = sorted_files(target) if target else []
        candidates = set(files)
        found = find_duplicates(files + existing, prefer=set(existing))
        duplicates = {dup: orig for dup, orig in found.items() if dup in candidates}

    def place(f: Path, category: str) -> str:
        return subfolder_for(f, category) if smart else category

    for f in files:
        if f in duplicates:
            plan[f] = DUPLICATES
            continue
        category = EXTENSION_MAP.get(extension_of(f))
        if category:
            plan[f] = place(f, category)
        else:
            leftovers.append(f)

    if leftovers:
        ai_choices: Dict[str, str] = {}
        if use_ai:
            print(f"Asking Gemini about {len(leftovers)} unrecognised file(s)...")
            try:
                ai_choices = classify_with_ai([f.name for f in leftovers])
            except Exception as e:  # no key, network, quota -> fall back safely
                print(f"[AI ERROR] {e}\nFalling back to 'Other' for unrecognised files.")
        for f in leftovers:
            plan[f] = place(f, ai_choices.get(f.name, "Other"))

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
            self.path.parent.mkdir(exist_ok=True)
            self._fh = self.path.open("a")
        self._fh.write(json.dumps({"from": str(src), "to": str(dest)}) + "\n")
        self._fh.flush()
        self.count += 1

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()


def read_log(log_file: Path) -> List[Dict[str, str]]:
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


def blocking_file(target: Path, folder: str) -> Optional[Path]:
    """A file sitting where one of the folders in `folder` (e.g. 'Images/Screenshots') must go."""
    path = target
    for part in Path(folder).parts:
        path = path / part
        if path.exists() and not path.is_dir():
            return path
    return None


def execute(target: Path, plan: Dict[Path, str], apply: bool) -> None:
    log = MoveLog() if apply else None
    outcome: Dict[Path, str] = {}
    failed = 0

    try:
        for src, folder in plan.items():
            # Already organized an identical copy under the same name? Then this one is a duplicate.
            existing = target / folder / src.name
            if folder != DUPLICATES and same_content(src, existing):
                folder = DUPLICATES

            blocker = blocking_file(target, folder)
            if blocker is not None:
                print(f"[ERROR] '{src.name}': a file named '{blocker.name}' is in the way of the "
                      f"'{folder}' folder. Rename it and run again.")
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
                print(f"\nUndo log: {log.path}\nTo revert: python organizer.py --undo {log.path}")

    summarise(outcome, failed)
    if not apply:
        print("\nDry run only. Re-run with --apply to move files.")


def summarise(outcome: Dict[Path, str], failed: int = 0) -> None:
    counts: Dict[str, int] = defaultdict(int)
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
def remove_empty_folders(folders: Set[Path], stop_at: Set[Path]) -> None:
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
    folders: Set[Path] = set()
    stop_at: Set[Path] = set()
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


def report(target: Path, top: int) -> None:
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
        groups: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
        for f in files:
            groups[key(f)][0] += 1
            groups[key(f)][1] += sizes[f]
        width = max(len(g) for g in groups) + 2
        print(f"\n--- {title} ---")
        for name, (count, size) in sorted(groups.items(), key=lambda kv: -kv[1][1]):
            print(f"{name:<{width}} {count:>6} files  {human_size(size):>10}")

    table("Space by file type", lambda f: EXTENSION_MAP.get(extension_of(f), "Other"))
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


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Organize a downloads folder.")
    parser.add_argument("target", nargs="?", default=str(DEFAULT_TARGET))
    parser.add_argument("--apply", action="store_true", help="actually move files")
    parser.add_argument("--no-ai", action="store_true", help="don't call Gemini")
    parser.add_argument("--flat", action="store_true", help="no subfolders like Images/Screenshots")
    parser.add_argument("--keep-duplicates", action="store_true", help="sort duplicates like any other file")
    parser.add_argument("--report", nargs="?", const=10, type=int, metavar="N",
                        help="show space usage, largest/oldest N files and duplicates; moves nothing")
    parser.add_argument("--undo", metavar="LOG", help="revert a previous run")
    args = parser.parse_args(argv)
    _hash_cache.clear()  # files may have changed since a previous call in the same process

    if args.undo:
        undo(Path(args.undo).expanduser())
        return

    target = Path(args.target).expanduser().resolve()
    if not target.is_dir():
        sys.exit(f"Not a directory: {target}")

    if args.report is not None:
        report(target, args.report)
        return

    files = list_candidate_files(target)
    if not files:
        print("Nothing to organize.")
        return

    plan = plan_moves(files, use_ai=not args.no_ai, dedupe=not args.keep_duplicates,
                      target=target, smart=not args.flat)
    execute(target, plan, apply=args.apply)


if __name__ == "__main__":
    main()
