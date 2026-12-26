# Smart Downloads Organizer

[![tests](https://github.com/PradipDKshirsagar/smart-downloads-organizer/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/PradipDKshirsagar/smart-downloads-organizer/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

A safe, fast command-line tool that tidies a messy Downloads folder into category folders.

Most files are sorted instantly by extension. Only files the rules can't place are sent to
**Google Gemini**, and only their *filenames*, never their contents.

```text
$ python organizer.py ~/Downloads

[SKIP] 'Unconfirmed 658413.crdownload' (download in progress)
[DRY RUN] 'invoice_march.pdf' -> 'Documents/invoice_march.pdf'
[DRY RUN] 'vacation_photo.jpg' -> 'Images/vacation_photo.jpg'
...

--- Summary ---
Documents      201
Images         166
Spreadsheets   145
Videos         142
Archives       28
Code           26
Installers     7
Other          2
Subtitles      1
Total          718

Dry run only. Re-run with --apply to move files.
```

## Features

- **Rules first, AI second:** 716 of 718 files in a real Downloads folder were sorted by
  extension alone, with no API calls.
- **Dry run by default:** nothing moves until you pass `--apply`.
- **Undo, even after a crash:** every move is written to the undo log the moment it happens,
  so `--undo` works even if a run is interrupted halfway (Ctrl+C, a full disk, a laptop going to sleep).
  Undo also removes the folders it emptied.
- **Smart subfolders:** filename rules split the big buckets further, for example
  `Images/Screenshots`, `Images/Photos`, `Videos/Recordings`, `Documents/Invoices & Receipts`.
  Use `--flat` to turn this off.
- **Duplicate detection:** exact copies go to `Duplicates/` so you can review and delete them.
  That includes copies of each other (`invoice.pdf` and `invoice (1).pdf`) and copies of anything
  already sorted, even under a different name. Only files of equal size are compared,
  so large unique videos are never read.
- **Space report:** `--report` covers the whole folder, including subfolders, and shows space by
  file type and by folder, the largest and oldest files, and duplicates, without moving anything.
- **Never overwrites:** a name clash with a *different* file becomes `report (1).pdf`.
- **Keeps going on errors:** a file that can't be moved (permissions, a file in the way of a folder)
  is reported and skipped; the rest of the run continues.
- **Skips what it shouldn't touch:** hidden files (`.DS_Store`) and unfinished downloads
  (`.crdownload`, `.part`, `.download`, `.tmp`).
- **Constrained AI:** Gemini returns structured JSON and can only choose one of the existing
  folders. Anything else is ignored.
- **Fails safe:** no API key, no network or quota exhausted? Unknown files go to `Other`.

## How it works

```mermaid
flowchart LR
    A[Scan folder] --> B{Hidden or<br/>partial download?}
    B -- yes --> S[Skip]
    B -- no --> X{Exact copy of<br/>another file?}
    X -- yes --> U[Duplicates]
    X -- no --> C{Known<br/>extension?}
    C -- yes --> R[Rule table]
    C -- no --> G[Gemini<br/>filenames only]
    G -- error --> O[Other]
    U --> P[Plan]
    R --> P
    G --> P
    O --> P
    P --> D{--apply?}
    D -- no --> V[Print preview]
    D -- yes --> M[Move each file<br/>+ log it immediately]
```

| Folder | Extensions |
|---|---|
| Documents | pdf, doc, docx, txt, md, rtf, odt, pages, key, ppt, pptx |
| Spreadsheets | csv, xlsx, xls, numbers, ods, tsv |
| Images | jpg, jpeg, png, gif, webp, heic, svg, bmp, tiff |
| Videos | mp4, mov, webm, mkv, avi, m4v |
| Audio | mp3, wav, m4a, aac, flac, ogg |
| Archives | zip, gz, tgz, tar, rar, 7z, bz2, xz |
| Installers | dmg, pkg, exe, msi, app |
| Code | sql, json, sh, py, js, ts, rb, html, css, xml, yml, yaml, har |
| Subtitles | vtt, srt |

Inside a category, the first matching filename rule picks a subfolder:

| Subfolder | Matches |
|---|---|
| `Images/Screenshots` | names starting with `Screenshot`, `Screen Shot`, `CleanShot` |
| `Images/Photos` | camera names like `IMG_1234`, `DSC0001`, `PXL_…` |
| `Videos/Recordings` | `Screen Recording…`, `Loom…`, `Kapture…`, and all `.webm` files |
| `Documents/Invoices & Receipts` | names containing `invoice`, `receipt` or `bill` |
| `Documents/Statements` | names containing `statement` |

To add a category, an extension or a subfolder rule, edit `CATEGORIES` or `SUBFOLDER_RULES`
at the top of `organizer.py`.

## Getting started

Requires Python 3.9 or newer.

```bash
git clone https://github.com/PradipDKshirsagar/smart-downloads-organizer.git
cd smart-downloads-organizer
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Optional, to let Gemini classify unrecognised files: get a free key from
[Google AI Studio](https://aistudio.google.com/apikey).

```bash
export GEMINI_API_KEY="your-key-here"
```

Without a key, the tool still works and puts unrecognised files in `Other`.

### Try it on sample files

```bash
mkdir -p test_downloads
touch test_downloads/{notes.txt,invoice_march.pdf,vacation_photo.jpg,archive_2025.zip,setup_app.dmg,travel_itinerary}
python organizer.py                # preview on ./test_downloads
python organizer.py --apply        # move for real
```

## Usage

```bash
python organizer.py [FOLDER] [--apply] [--no-ai] [--flat] [--keep-duplicates] [--report [N]] [--undo LOG]
```

| Command | What it does |
|---|---|
| `python organizer.py ~/Downloads` | Preview the plan (dry run) |
| `python organizer.py ~/Downloads --apply` | Move the files and write an undo log to `logs/` |
| `python organizer.py ~/Downloads --no-ai` | Never call Gemini; unknown files go to `Other` |
| `python organizer.py ~/Downloads --flat` | Main categories only, no subfolders |
| `python organizer.py ~/Downloads --keep-duplicates` | Sort exact copies like any other file |
| `python organizer.py ~/Downloads --report` | Space by category, 10 largest and oldest files, duplicates. Moves nothing (`--report 25` for 25) |
| `python organizer.py --undo logs/moves-20261226-101500-123456.jsonl` | Revert a previous run |

`FOLDER` defaults to `./test_downloads` next to the script.

## Privacy

- Only **filenames** of files with an unknown extension are sent to Gemini.
  File contents are never uploaded; they are read locally only to spot duplicates.
- Files with a known extension (including spreadsheets and documents) never leave your machine.
- Use `--no-ai` to keep everything fully offline.

## Running tests

```bash
python -m unittest -v
```

The tests run against temporary folders and mock the Gemini call, so they need no API key.
GitHub Actions runs them on Python 3.10, 3.12 and 3.13 for every push.

## Project structure

```text
.
├── organizer.py              # the CLI: scan -> plan -> move / undo
├── tests/test_organizer.py   # unit tests (no network)
├── requirements.txt
└── .github/workflows/tests.yml
```

## License

[MIT](LICENSE)
