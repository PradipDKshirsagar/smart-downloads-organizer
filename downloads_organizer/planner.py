"""Decide where every file goes: duplicates, then rules, then Gemini for the rest."""

from __future__ import annotations

from pathlib import Path

from . import ai
from .duplicates import find_duplicates
from .files import all_files, in_duplicates_folder
from .rules import DEFAULT_RULES, DUPLICATES, OTHER, Rules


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
                ai_choices = ai.classify_with_ai([f.name for f in leftovers], rules.folders)
            except Exception as e:  # no key, network, quota -> fall back safely
                print(f"[AI ERROR] {e}\nFalling back to '{OTHER}' for unrecognised files.")
        for f in leftovers:
            plan[f] = place(f, ai_choices.get(f.name, OTHER))

    return plan
