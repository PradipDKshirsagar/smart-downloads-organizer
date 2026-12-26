"""Where files go: extension -> category, filename -> subfolder, and the TOML config that changes it."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.9/3.10
    import tomli as tomllib

DUPLICATES = "Duplicates"
OTHER = "Other"


def extension_of(path: Path) -> str:
    # "backup.tar.gz" -> "gz"; "Makefile" -> ""
    return path.suffix.lower().lstrip(".")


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


SAFE_FOLDER_NAME = re.compile(r"[^/\\.][^/\\]*")  # no slashes, can't start with "." (blocks "..", hidden folders)


def _check_folder_name(name: object, what: str, nested: bool = False) -> str:
    """A safe folder name. With nested=True, "Finance/2026" style paths are allowed too."""
    parts = name.split("/") if isinstance(name, str) and nested else [name]
    if (
        not isinstance(name, str)
        or not all(isinstance(p, str) and SAFE_FOLDER_NAME.fullmatch(p) for p in parts)
        or parts[0] == DUPLICATES
    ):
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
