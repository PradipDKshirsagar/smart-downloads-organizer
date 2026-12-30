"""Score agent mode against synthetic Downloads folders with known good outcomes.

Each case in cases.toml is built in a fresh temporary folder, the real agent plans it (nothing is ever
moved), and the plan is compared file by file with what the case expects. The built-in rules are
scored on the same folder as a baseline.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from downloads_organizer import agent
from downloads_organizer.files import list_candidate_files
from downloads_organizer.rules import DEFAULT_RULES, Rules

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.10
    import tomli as tomllib

CASES_FILE = Path(__file__).with_name("cases.toml")
DEFAULT_MIN_ACCURACY = 0.8
CASE_KEYS = {
    "name",
    "about",
    "instruction",
    "existing",
    "expect",
    "stay",
    "copies",
    "modified",
    "forbidden",
    "exact",
    "min_accuracy",
}
STAY = "(stay)"


class CaseError(ValueError):
    pass


@dataclass
class Case:
    name: str
    expect: dict[str, list[str]]  # loose file -> acceptable folders
    about: str = ""
    instruction: str = ""
    existing: list[str] = field(default_factory=list)
    stay: list[str] = field(default_factory=list)
    copies: dict[str, str] = field(default_factory=dict)
    modified: dict[str, date] = field(default_factory=dict)
    forbidden: list[str] = field(default_factory=list)
    exact: bool = False
    min_accuracy: float = DEFAULT_MIN_ACCURACY

    @property
    def filenames(self) -> list[str]:
        return [*self.expect, *self.stay]


@dataclass
class FileResult:
    filename: str
    expected: list[str]  # [STAY] if the file should not be planned
    planned: str | None
    correct: bool


@dataclass
class Score:
    files: list[FileResult]
    violations: list[str]  # "file -> folder" for every forbidden folder in the plan

    @property
    def accuracy(self) -> float:
        return sum(r.correct for r in self.files) / len(self.files) if self.files else 0.0

    @property
    def misses(self) -> list[FileResult]:
        return [r for r in self.files if not r.correct]


@dataclass
class CaseRun:
    case: str
    files: int
    baseline: Score
    score: Score | None = None  # None if the run failed
    passed: bool = False
    finished: bool = False
    stop_reason: str = ""
    rejected: int = 0
    looked_first: bool = False  # called list_files before its first propose_moves
    proposals: int = 0
    unknown_files: int = 0  # proposals for files that aren't in the folder (hallucinated names)
    unknown_tools: int = 0  # calls to tools that don't exist
    turns: int = 0
    tool_calls: int = 0
    usage: agent.Usage = field(default_factory=agent.Usage)
    seconds: float = 0.0
    error: str | None = None
    summary: str = ""


# --- loading ---
def _strings(value: object, what: str) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise CaseError(f"{what} must be a folder name or a list of them")
    return [v.strip().rstrip("/") for v in value]


def load_cases(path: Path = CASES_FILE) -> list[Case]:
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    cases, seen = [], set()
    for raw in data.get("cases", []):
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            raise CaseError("every case needs a name")
        if name in seen:
            raise CaseError(f"duplicate case name {name!r}")
        seen.add(name)
        cases.append(_parse_case(name, raw))
    if not cases:
        raise CaseError(f"no cases in {path}")
    return cases


def _parse_case(name: str, raw: dict) -> Case:
    def fail(msg: str) -> CaseError:
        return CaseError(f"case {name!r}: {msg}")

    unknown = set(raw) - CASE_KEYS
    if unknown:
        raise fail(f"unknown key(s) {', '.join(sorted(unknown))}")
    if not raw.get("expect") and not raw.get("stay"):
        raise fail("needs [expect] or stay")
    try:
        expect = {f: _strings(v, f"expect[{f!r}]") for f, v in raw.get("expect", {}).items()}
    except CaseError as e:
        raise fail(str(e)) from None
    case = Case(
        name=name,
        expect=expect,
        about=raw.get("about", ""),
        instruction=raw.get("instruction", ""),
        existing=list(raw.get("existing", [])),
        stay=list(raw.get("stay", [])),
        copies=dict(raw.get("copies", {})),
        forbidden=list(raw.get("forbidden", [])),
        exact=bool(raw.get("exact", False)),
        min_accuracy=float(raw.get("min_accuracy", DEFAULT_MIN_ACCURACY)),
    )
    names = case.filenames
    if len(set(names)) != len(names):
        raise fail("a file is in both [expect] and stay")
    if any("/" in n or n.startswith(".") for n in names):
        raise fail("loose files are plain, visible names (no '/', no leading '.')")
    files = {p for p in case.existing if not p.endswith("/")}
    for copy, original in case.copies.items():
        if copy not in names or (original not in names and original not in files):
            raise fail(f"copies: {copy!r} and {original!r} must both be files in the case")
    for f, d in raw.get("modified", {}).items():
        if f not in names:
            raise fail(f"modified: {f!r} is not a loose file")
        case.modified[f] = d if isinstance(d, date) else date.fromisoformat(str(d))
    if not 0 < case.min_accuracy <= 1:
        raise fail("min_accuracy must be between 0 and 1")
    return case


# --- building ---
def build(case: Case, root: Path) -> None:
    """Create the case's folder under root. Every file gets unique contents unless it is a copy."""
    for rel in case.existing:
        path = root / rel
        if rel.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"existing file {rel}\n")
    for name in case.filenames:
        (root / name).write_text(f"loose file {name}\n")
    for copy, original in case.copies.items():
        (root / copy).write_bytes((root / original).read_bytes())
    for name, day in case.modified.items():
        ts = datetime(day.year, day.month, day.day, 12).timestamp()
        os.utime(root / name, (ts, ts))


# --- scoring ---
def _parts(folder: str) -> list[str]:
    """Folder path parts, ignoring case and a plural "s" ("Calendars" counts as "Calendar")."""
    return [p.casefold().removesuffix("s") for p in folder.split("/")]


def matches(folder: str, expected: str, exact: bool) -> bool:
    f, e = _parts(folder), _parts(expected)
    return f == e or (not exact and f[: len(e)] == e)


def score(case: Case, plan: dict[str, str]) -> Score:
    """Compare a plan ({loose filename: folder}) with what the case expects."""
    results = []
    for name in case.filenames:
        planned = plan.get(name)
        if name in case.stay:
            results.append(FileResult(name, [STAY], planned, planned is None))
        else:
            expected = case.expect[name]
            if planned is None:
                ok = STAY in expected  # leaving it in place is one of the acceptable outcomes
            else:
                ok = any(matches(planned, e, case.exact) for e in expected if e != STAY)
            results.append(FileResult(name, expected, planned, ok))
    banned = {b.casefold() for b in case.forbidden}
    violations = [
        f"{name} -> {folder}"
        for name, folder in sorted(plan.items())
        if any(part.casefold() in banned for part in folder.split("/"))
    ]
    return Score(results, violations)


# --- running ---
def _plan_names(plan: dict[Path, str]) -> dict[str, str]:
    return {f.name: folder for f, folder in plan.items()}


def run_rules(case: Case, rules: Rules = DEFAULT_RULES) -> CaseRun:
    """Score the built-in rules alone. Offline, no API key needed."""
    with tempfile.TemporaryDirectory(prefix="sdo-eval-") as tmp:
        root = Path(tmp).resolve()
        build(case, root)
        files = list_candidate_files(root, verbose=False)
        session = agent.AgentSession(root, files, rules)
        baseline = score(case, _plan_names(session.suggestions))
    run = CaseRun(case.name, len(files), baseline)
    run.passed = not baseline.violations and baseline.accuracy >= case.min_accuracy
    return run


def run_case(case: Case, client=None, model: str = agent.MODEL, rules: Rules = DEFAULT_RULES) -> CaseRun:
    """Let the real agent plan the case, then score its plan. Errors are recorded, not raised."""
    with tempfile.TemporaryDirectory(prefix="sdo-eval-") as tmp:
        root = Path(tmp).resolve()
        build(case, root)
        files = list_candidate_files(root, verbose=False)
        baseline = score(case, _plan_names(agent.AgentSession(root, files, rules).suggestions))
        run = CaseRun(case.name, len(files), baseline)

        def count_rejections(name: str, args: dict, result: dict) -> None:
            if name == "propose_moves":
                run.rejected += len(result.get("rejected", []))

        start = time.monotonic()
        try:
            result = agent.run_agent(
                root,
                files,
                rules,
                instruction=case.instruction,
                client=client,
                on_tool_call=count_rejections,
                model=model,
            )
        except Exception as e:  # rate limit, network, bad key: keep going with the other cases
            run.seconds = time.monotonic() - start
            run.error = f"{type(e).__name__}: {e}"
            return run
        run.seconds = time.monotonic() - start

    run.score = score(case, _plan_names(result.session.plan))
    run.finished = result.finished
    run.stop_reason = result.stop_reason
    run.turns = result.turns
    run.tool_calls = result.session.tool_calls
    run.usage = result.usage
    tools = result.trace.of("tool")
    names = [t.name for t in tools]
    first_proposal = names.index("propose_moves") if "propose_moves" in names else len(names)
    run.looked_first = "list_files" in names[:first_proposal]
    run.proposals = sum(int(t.attrs.get("proposed", 0)) for t in tools)
    run.unknown_files = sum(int(t.attrs.get("unknown_files", 0)) for t in tools)
    run.unknown_tools = sum(t.attrs.get("error") == "unknown tool" for t in tools)
    run.summary = result.summary
    run.passed = run.finished and not run.score.violations and run.score.accuracy >= case.min_accuracy
    return run


TRANSIENT = ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE")


def is_daily_quota(error: str | None) -> bool:
    """A used-up daily quota (e.g. the free tier's requests per day): retrying won't help today."""
    return bool(error) and "RESOURCE_EXHAUSTED" in error and "PerDay" in error


def is_transient(error: str | None) -> bool:
    """Rate limits and "model overloaded" errors: worth waiting and retrying, not a result."""
    return bool(error) and any(code in error for code in TRANSIENT) and not is_daily_quota(error)


def stability(runs: list[CaseRun]) -> float | None:
    """Share of files planned the same way in every run (None for a single run)."""
    scored = [r.score for r in runs if r.score is not None]
    if len(scored) < 2:
        return None
    names = [f.filename for f in scored[0].files]
    same = sum(len({next(f.planned for f in s.files if f.filename == n) for s in scored}) == 1 for n in names)
    return same / len(names) if names else None
