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
- **Undo:** every real run writes a JSON log, and `--undo` puts every file back.
- **Never overwrites:** a name clash becomes `report (1).pdf`.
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
    B -- no --> C{Known<br/>extension?}
    C -- yes --> R[Rule table]
    C -- no --> G[Gemini<br/>filenames only]
    G -- error --> O[Other]
    R --> P[Plan]
    G --> P
    O --> P
    P --> D{--apply?}
    D -- no --> V[Print preview]
    D -- yes --> M[Move files<br/>+ write undo log]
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

To add a category or an extension, edit `CATEGORIES` at the top of `organizer.py`.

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
python organizer.py [FOLDER] [--apply] [--no-ai] [--undo LOG]
```

| Command | What it does |
|---|---|
| `python organizer.py ~/Downloads` | Preview the plan (dry run) |
| `python organizer.py ~/Downloads --apply` | Move the files and write an undo log to `logs/` |
| `python organizer.py ~/Downloads --no-ai` | Never call Gemini; unknown files go to `Other` |
| `python organizer.py --undo logs/moves-20261226-101500.json` | Revert a previous run |

`FOLDER` defaults to `./test_downloads` next to the script.

## Privacy

- Only **filenames** of files with an unknown extension are sent to Gemini.
  Contents are never read or uploaded.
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
