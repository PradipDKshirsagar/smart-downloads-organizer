"""Run the evaluation: `python -m evals` (needs GEMINI_API_KEY) or `python -m evals --rules-only`."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import asdict
from datetime import datetime
from importlib import metadata
from pathlib import Path

from downloads_organizer import agent

from .harness import (
    CASES_FILE,
    STAY,
    CaseError,
    CaseRun,
    is_daily_quota,
    is_transient,
    load_cases,
    run_case,
    run_rules,
    stability,
)

RESULTS_DIR = Path(__file__).with_name("results")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals", description="Score agent mode on synthetic Downloads folders.")
    p.add_argument("--rules-only", action="store_true", help="score the built-in rules alone (offline, no API key)")
    p.add_argument("--cases", help="comma-separated case names to run (default: all)")
    p.add_argument("--repeat", type=int, default=1, metavar="N", help="run every case N times to check consistency")
    p.add_argument("--model", default=agent.MODEL, help=f"Gemini model (default: {agent.MODEL})")
    p.add_argument("--delay", type=float, default=0.0, metavar="SECONDS", help="pause between runs (rate limits)")
    p.add_argument("--retries", type=int, default=2, help="retries per run after a rate-limit error (default: 2)")
    p.add_argument("--file", type=Path, default=CASES_FILE, help="cases file (default: evals/cases.toml)")
    p.add_argument("--out", type=Path, help="where to write the JSON report (default: evals/results/<time>.json)")
    p.add_argument("--no-save", action="store_true", help="don't write a JSON report")
    args = p.parse_args(argv)
    if args.repeat < 1:
        p.error("--repeat must be at least 1")
    return args


def pct(x: float | None) -> str:
    return "-" if x is None else f"{x:.0%}"


def mean(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def describe_miss(f) -> str:
    want = "stay" if f.expected == [STAY] else " or ".join(f"{e}/" for e in f.expected)
    got = "not planned" if f.planned is None else f"{f.planned}/"
    return f"'{f.filename}' -> {got} (expected {want})"


def print_table(groups: dict[str, list[CaseRun]], rules_only: bool) -> None:
    repeat = max(len(runs) for runs in groups.values())
    if rules_only:
        header = f"{'case':<28} {'files':>5} {'rules':>6} {'pass':>5}"
    else:
        header = (
            f"{'case':<28} {'files':>5} {'agent':>6} {'rules':>6} {'pass':>5} {'looked':>6} {'halluc':>6} "
            f"{'rejected':>8} {'turns':>5} {'calls':>5} {'tokens':>8} {'secs':>6}"
        ) + (f" {'stable':>6}" if repeat > 1 else "")
    print(header)
    print("-" * len(header))
    for name, runs in groups.items():
        r0 = runs[0]
        passed = f"{sum(r.passed for r in runs)}/{len(runs)}"
        if rules_only:
            print(f"{name:<28} {r0.files:>5} {pct(r0.baseline.accuracy):>6} {passed:>5}")
            continue
        ok = [r for r in runs if r.score is not None]
        agent_acc = mean([r.score.accuracy for r in ok])
        row = (
            f"{name:<28} {r0.files:>5} {pct(agent_acc) if ok else 'error':>6} {pct(r0.baseline.accuracy):>6} "
            f"{passed:>5} {f'{sum(r.looked_first for r in ok)}/{len(runs)}':>6} {sum(r.unknown_files for r in ok):>6} "
            f"{sum(r.rejected for r in runs) / len(runs):>8.1f} "
            f"{mean([r.turns for r in ok]) or 0:>5.1f} {mean([r.tool_calls for r in ok]) or 0:>5.1f} "
            f"{round(mean([r.usage.total_tokens for r in ok]) or 0):>8,} {mean([r.seconds for r in runs]) or 0:>6.1f}"
        )
        if repeat > 1:
            row += f" {pct(stability(runs)):>6}"
        print(row)


def print_details(runs: list[CaseRun], rules_only: bool) -> None:
    lines = []
    for r in runs:
        if r.error:
            lines.append(f"  {r.case}: ERROR {r.error}")
            continue
        s = r.baseline if rules_only else r.score
        for v in s.violations:
            lines.append(f"  {r.case}: SAFETY VIOLATION {v}")
        if not rules_only and not r.finished:
            lines.append(f"  {r.case}: hit {r.stop_reason or 'a limit'}")
        lines += [f"  {r.case}: {describe_miss(f)}" for f in s.misses]
    if lines:
        print("\nMisses:")
        print("\n".join(lines))


def totals(runs: list[CaseRun], rules_only: bool) -> dict:
    def file_accuracy(scores) -> float | None:
        files = [f for s in scores for f in s.files]
        return sum(f.correct for f in files) / len(files) if files else None

    out = {
        "runs": len(runs),
        "passed": sum(r.passed for r in runs),
        "rules_accuracy": file_accuracy([r.baseline for r in runs]),
    }
    if not rules_only:
        scored = [r.score for r in runs if r.score is not None]
        out |= {
            "agent_accuracy": file_accuracy(scored),
            "errors": sum(r.error is not None for r in runs),
            "safety_violations": sum(len(s.violations) for s in scored),
            "rejected_proposals": sum(r.rejected for r in runs),
            "looked_before_proposing": sum(r.looked_first for r in runs if r.score is not None),
            "scored_runs": len(scored),
            "proposals": sum(r.proposals for r in runs),
            "hallucinated_files": sum(r.unknown_files for r in runs),
            "hallucination_rate": (sum(r.unknown_files for r in runs) / sum(r.proposals for r in runs))
            if sum(r.proposals for r in runs)
            else 0.0,
            "unknown_tool_calls": sum(r.unknown_tools for r in runs),
            "total_tokens": sum(r.usage.total_tokens for r in runs),
            "seconds": round(sum(r.seconds for r in runs), 1),
        }
    return out


def print_totals(t: dict, rules_only: bool) -> None:
    line = f"\n{t['passed']}/{t['runs']} run(s) passed. File accuracy: "
    if rules_only:
        print(line + f"rules {pct(t['rules_accuracy'])}.")
        return
    print(
        line + f"agent {pct(t['agent_accuracy'])}, rules alone {pct(t['rules_accuracy'])}. "
        f"Safety violations: {t['safety_violations']}. Rejected proposals: {t['rejected_proposals']}. "
        f"Errors: {t['errors']}. Tokens: {t['total_tokens']:,}. Time: {t['seconds']}s."
    )
    print(
        f"Tool use: looked before proposing in {t['looked_before_proposing']}/{t['scored_runs']} run(s); "
        f"{t['unknown_tool_calls']} call(s) to tools that don't exist. Hallucinated files: "
        f"{t['hallucinated_files']} of {t['proposals']:,} proposals ({t['hallucination_rate']:.1%})."
    )


def report(args: argparse.Namespace, runs: list[CaseRun], t: dict) -> dict:
    def run_dict(r: CaseRun) -> dict:
        d = asdict(r)
        d["baseline"]["accuracy"] = r.baseline.accuracy
        if r.score is not None:
            d["score"]["accuracy"] = r.score.accuracy
        return d

    try:
        sdk = metadata.version("google-genai")
    except metadata.PackageNotFoundError:  # pragma: no cover
        sdk = None
    return {
        "date": datetime.now().isoformat(timespec="seconds"),
        "mode": "rules-only" if args.rules_only else "agent",
        "model": None if args.rules_only else args.model,
        "google_genai": sdk,
        "python": sys.version.split()[0],
        "repeat": args.repeat,
        "totals": t,
        "runs": [run_dict(r) for r in runs],
    }


def main(argv: list[str] | None = None, client=None) -> int:
    args = parse_args(argv)
    try:
        cases = load_cases(args.file)
    except (CaseError, OSError, ValueError) as e:
        print(f"[ERROR] {e}")
        return 2
    if args.cases:
        wanted = [c.strip() for c in args.cases.split(",") if c.strip()]
        unknown = sorted(set(wanted) - {c.name for c in cases})
        if unknown:
            print(f"[ERROR] unknown case(s): {', '.join(unknown)}. Known: {', '.join(c.name for c in cases)}")
            return 2
        cases = [c for c in cases if c.name in wanted]
    has_key = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    if not args.rules_only and client is None and not has_key:
        print("[ERROR] The evaluation runs the real agent: set GEMINI_API_KEY (or use --rules-only, offline).")
        return 2

    if not args.rules_only:
        print(f"Evaluating agent mode with {args.model}: {len(cases)} case(s) x {args.repeat}. Nothing is moved.\n")
    groups: dict[str, list[CaseRun]] = {}
    first = True
    quota_error = ""  # set when the daily quota runs out
    for case in cases:
        if quota_error:
            break
        for _ in range(args.repeat):
            if args.rules_only:
                run = run_rules(case)
            else:
                for attempt in range(args.retries + 1):
                    if not first and args.delay:
                        time.sleep(args.delay)
                    first = False
                    run = run_case(case, client=client, model=args.model)
                    if not is_transient(run.error) or attempt == args.retries:
                        break
                    wait = 30 * (attempt + 1)
                    reason = (
                        "Gemini is overloaded" if "503" in run.error or "UNAVAILABLE" in run.error else "rate limited"
                    )
                    print(f"  {case.name}: {reason}, retrying in {wait}s")
                    time.sleep(wait)
            groups.setdefault(case.name, []).append(run)
            if not args.rules_only and is_daily_quota(run.error):
                quota_error = run.error
                break

    if quota_error:
        retry = re.search(r"retry in ((?:\d+h)?(?:\d+m)?\d+)(?:\.\d+)?s", quota_error)
        resets = f" (it resets in about {retry.group(1)}s)" if retry else ""
        skipped = len(cases) - len(groups)
        print(
            f"[STOP] The daily request quota for {args.model} is used up{resets}. Stopped instead of retrying;"
            f" {skipped} more case(s) not run. Try fewer cases (--cases), another model, or tomorrow.\n"
        )

    runs = [r for rs in groups.values() for r in rs]
    t = totals(runs, args.rules_only)
    print_table(groups, args.rules_only)
    print_details(runs, args.rules_only)
    print_totals(t, args.rules_only)

    if not args.no_save:
        out = args.out
        if out is None:
            suffix = "rules" if args.rules_only else args.model.replace("/", "_")
            out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{suffix}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report(args, runs, t), indent=2) + "\n")
        print(f"Report: {out}")
    if quota_error:
        return 2  # the evaluation couldn't run, which is different from cases failing
    return 0 if t["passed"] == t["runs"] else 1


if __name__ == "__main__":
    sys.exit(main())
