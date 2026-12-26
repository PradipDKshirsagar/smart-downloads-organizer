"""
Smart Downloads Organizer

Sorts files into category folders:
  1. Known extensions are sorted by a fixed rule table (fast, free, no AI).
  2. Only leftovers (unknown / no extension) are sent to Gemini, filenames only.

Dry run is the default. Every real run writes an undo log.

Usage:
  python organizer.py                      # dry run on ./test_downloads
  python organizer.py ~/Downloads          # dry run on Downloads
  python organizer.py ~/Downloads --apply  # actually move files
  python organizer.py ~/Downloads --no-ai  # leftovers go to "Other", no API call
  python organizer.py --undo logs/moves-20261226-101500.json
"""

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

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
ALLOWED_FOLDERS = list(CATEGORIES) + ["Other"]

# Never touch these
SKIP_SUFFIXES = {".crdownload", ".part", ".download", ".partial", ".tmp"}


# --- OBSERVE ---
def list_candidate_files(target: Path) -> List[Path]:
    files = []
    for f in sorted(target.iterdir()):
        if not f.is_file() or f.is_symlink():
            continue
        if f.name.startswith("."):
            continue  # .DS_Store, .localized, hidden files
        if f.suffix.lower() in SKIP_SUFFIXES:
            print(f"[SKIP] '{f.name}' (download in progress)")
            continue
        files.append(f)
    return files


def extension_of(path: Path) -> str:
    # "backup.tar.gz" -> "gz"; "Makefile" -> ""
    return path.suffix.lower().lstrip(".")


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


def plan_moves(files: List[Path], use_ai: bool) -> Dict[Path, str]:
    plan: Dict[Path, str] = {}
    leftovers: List[Path] = []

    for f in files:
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
    moves = []
    for src, folder in plan.items():
        dest = unique_destination(target / folder / src.name)
        if apply:
            dest.parent.mkdir(exist_ok=True)
            shutil.move(str(src), str(dest))
            moves.append({"from": str(src), "to": str(dest)})
            print(f"[MOVED] '{src.name}' -> '{dest.relative_to(target)}'")
        else:
            print(f"[DRY RUN] '{src.name}' -> '{dest.relative_to(target)}'")

    summarise(plan)

    if apply and moves:
        LOG_DIR.mkdir(exist_ok=True)
        log_file = LOG_DIR / f"moves-{datetime.now():%Y%m%d-%H%M%S}.json"
        log_file.write_text(json.dumps(moves, indent=2))
        print(f"\nUndo log: {log_file}\nTo revert: python organizer.py --undo {log_file}")
    elif not apply:
        print("\nDry run only. Re-run with --apply to move files.")


def summarise(plan: Dict[Path, str]) -> None:
    counts: Dict[str, int] = {}
    for folder in plan.values():
        counts[folder] = counts.get(folder, 0) + 1
    print("\n--- Summary ---")
    for folder, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"{folder:<14} {n}")
    print(f"{'Total':<14} {len(plan)}")


def undo(log_file: Path) -> None:
    moves = json.loads(log_file.read_text())
    for m in reversed(moves):
        src, dest = Path(m["to"]), Path(m["from"])
        if not src.exists():
            print(f"[MISSING] {src}")
            continue
        if dest.exists():
            print(f"[CONFLICT] {dest} already exists, leaving {src} in place")
            continue
        shutil.move(str(src), str(dest))
        print(f"[RESTORED] {dest.name}")


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Organize a downloads folder.")
    parser.add_argument("target", nargs="?", default=str(DEFAULT_TARGET))
    parser.add_argument("--apply", action="store_true", help="actually move files")
    parser.add_argument("--no-ai", action="store_true", help="don't call Gemini")
    parser.add_argument("--undo", metavar="LOG", help="revert a previous run")
    args = parser.parse_args(argv)

    if args.undo:
        undo(Path(args.undo).expanduser())
        return

    target = Path(args.target).expanduser().resolve()
    if not target.is_dir():
        sys.exit(f"Not a directory: {target}")

    files = list_candidate_files(target)
    if not files:
        print("Nothing to organize.")
        return

    plan = plan_moves(files, use_ai=not args.no_ai)
    execute(target, plan, apply=args.apply)


if __name__ == "__main__":
    main()
