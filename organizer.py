"""
Smart Downloads Organizer

Sorts files into category folders:
  1. Exact duplicates (same contents) go to Duplicates/.
  2. Known extensions are sorted by a fixed rule table (fast, free, no AI).
  3. Only leftovers (unknown / no extension) are sent to Gemini, filenames only.

Dry run is the default. Every real run writes an undo log, one line per move,
so a run that crashes halfway can still be undone.

Usage:
  python organizer.py                      # dry run on ./test_downloads
  python organizer.py ~/Downloads          # dry run on Downloads
  python organizer.py ~/Downloads --apply  # actually move files
  python organizer.py ~/Downloads --no-ai  # leftovers go to "Other", no API call
  python organizer.py ~/Downloads --report # where is the space going? (moves nothing)
  python organizer.py --undo logs/moves-20261226-101500-123456.jsonl
"""

import argparse
import hashlib
import json
import re
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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

# Never touch these
SKIP_SUFFIXES = {".crdownload", ".part", ".download", ".partial", ".tmp"}

# "report (1)", "report copy", "report copy 2" -> probably the copy, not the original
COPY_SUFFIX = re.compile(r"( \(\d+\)| copy( \d+)?)$", re.IGNORECASE)


# --- OBSERVE ---
def list_candidate_files(target: Path, verbose: bool = True) -> List[Path]:
    files = []
    for f in sorted(target.iterdir()):
        if not f.is_file() or f.is_symlink():
            continue
        if f.name.startswith("."):
            continue  # .DS_Store, .localized, hidden files
        if f.suffix.lower() in SKIP_SUFFIXES:
            if verbose:
                print(f"[SKIP] '{f.name}' (download in progress)")
            continue
        files.append(f)
    return files


def extension_of(path: Path) -> str:
    # "backup.tar.gz" -> "gz"; "Makefile" -> ""
    return path.suffix.lower().lstrip(".")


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


def keeper_rank(path: Path) -> Tuple[bool, int, str]:
    """Prefer 'invoice.pdf' over 'invoice (1).pdf' as the copy to keep."""
    return (bool(COPY_SUFFIX.search(path.stem)), len(path.name), path.name)


def find_duplicates(files: List[Path]) -> Dict[Path, Path]:
    """Return {duplicate: original} for files with identical contents.

    Only files that share a size are hashed, so big unique videos are never read.
    Empty files are ignored: they are all "identical" but rarely real duplicates.
    """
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


def plan_moves(files: List[Path], use_ai: bool, dedupe: bool = True) -> Dict[Path, str]:
    plan: Dict[Path, str] = {}
    leftovers: List[Path] = []

    duplicates = find_duplicates(files) if dedupe else {}

    for f in files:
        if f in duplicates:
            plan[f] = DUPLICATES
            continue
        folder = EXTENSION_MAP.get(extension_of(f))
        if folder:
            plan[f] = folder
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
            plan[f] = ai_choices.get(f.name, "Other")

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


def execute(target: Path, plan: Dict[Path, str], apply: bool) -> None:
    log = MoveLog() if apply else None
    outcome: Dict[Path, str] = {}
    failed = 0

    try:
        for src, folder in plan.items():
            # Already organized an identical copy earlier? Then this one is a duplicate.
            existing = target / folder / src.name
            if folder != DUPLICATES and same_content(src, existing):
                folder = DUPLICATES

            folder_path = target / folder
            if folder_path.exists() and not folder_path.is_dir():
                print(f"[ERROR] '{src.name}': a file named '{folder_path.name}' is in the way of the "
                      f"'{folder}' folder. Rename it and run again.")
                failed += 1
                continue

            dest = unique_destination(folder_path / src.name)
            if not apply:
                print(f"[DRY RUN] '{src.name}' -> '{dest.relative_to(target)}'")
                outcome[src] = folder
                continue

            try:
                folder_path.mkdir(exist_ok=True)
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
    print("\n--- Summary ---")
    for folder, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"{folder:<14} {n}")
    print(f"{'Total':<14} {len(outcome)}")
    if failed:
        print(f"{'Failed':<14} {failed}")


def undo(log_file: Path) -> None:
    for m in reversed(read_log(log_file)):
        src, dest = Path(m["to"]), Path(m["from"])
        if not src.exists():
            print(f"[MISSING] {src}")
            continue
        if dest.exists():
            print(f"[CONFLICT] {dest} already exists, leaving {src} in place")
            continue
        shutil.move(str(src), str(dest))
        print(f"[RESTORED] {dest.name}")


# --- REPORT ---
def human_size(n: float) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def report(target: Path, top: int) -> None:
    """Read-only overview: what takes space, what is old, what is duplicated."""
    files = list_candidate_files(target, verbose=False)
    if not files:
        print("Nothing to report.")
        return

    sizes = {f: f.stat().st_size for f in files}
    plan = plan_moves(files, use_ai=False, dedupe=False)

    print(f"{len(files)} files, {human_size(sum(sizes.values()))} in {target}\n")

    print("--- Space by category ---")
    by_folder: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
    for f, folder in plan.items():
        by_folder[folder][0] += 1
        by_folder[folder][1] += sizes[f]
    for folder, (count, size) in sorted(by_folder.items(), key=lambda kv: -kv[1][1]):
        print(f"{folder:<14} {count:>5} files  {human_size(size):>10}")

    print(f"\n--- {top} largest files ---")
    for f in sorted(files, key=lambda f: -sizes[f])[:top]:
        print(f"{human_size(sizes[f]):>10}  {f.name}")

    print(f"\n--- {top} oldest files ---")
    now = datetime.now().timestamp()
    for f in sorted(files, key=lambda f: f.stat().st_mtime)[:top]:
        days = int((now - f.stat().st_mtime) // 86400)
        print(f"{days:>6} days  {f.name}")

    duplicates = find_duplicates(files)
    print("\n--- Duplicates ---")
    if not duplicates:
        print("None found.")
    else:
        wasted = sum(sizes[d] for d in duplicates)
        print(f"{len(duplicates)} duplicate files, {human_size(wasted)} reclaimable")
        for dup, original in sorted(duplicates.items(), key=lambda kv: -sizes[kv[0]])[:top]:
            print(f"{human_size(sizes[dup]):>10}  {dup.name}  (same as {original.name})")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Organize a downloads folder.")
    parser.add_argument("target", nargs="?", default=str(DEFAULT_TARGET))
    parser.add_argument("--apply", action="store_true", help="actually move files")
    parser.add_argument("--no-ai", action="store_true", help="don't call Gemini")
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

    plan = plan_moves(files, use_ai=not args.no_ai, dedupe=not args.keep_duplicates)
    execute(target, plan, apply=args.apply)


if __name__ == "__main__":
    main()
