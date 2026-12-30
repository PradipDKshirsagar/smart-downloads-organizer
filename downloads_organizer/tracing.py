"""Traces of agent runs: how long each model turn and tool call took, and what it cost in tokens.

A trace holds timings, token counts, tool names and counts (files listed, proposals accepted or
rejected). It never holds file names, folder names or your instruction, so traces are safe to share.

Traces are saved as JSON Lines in ~/.downloads-organizer/logs/traces/; `downloads-organizer
--trace-report` prints the latest one as a table. If OpenTelemetry is installed, every span is also
sent to it (run under `opentelemetry-instrument`, or configure an SDK yourself, to export them).
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

try:  # optional: emit OpenTelemetry spans when the API is installed (no-op without an SDK)
    from opentelemetry import trace as _otel

    _TRACER = _otel.get_tracer("downloads_organizer")
except ImportError:  # pragma: no cover - depends on the environment
    _TRACER = None

TOKEN_KEYS = ("prompt_tokens", "output_tokens", "thinking_tokens", "total_tokens")


@dataclass
class Span:
    kind: str  # "run", "model" or "tool"
    name: str
    start: float  # seconds since the run started
    seconds: float
    attrs: dict = field(default_factory=dict)


@dataclass
class Trace:
    model: str = ""
    started_at: float = field(default_factory=time.time)
    spans: list[Span] = field(default_factory=list)

    @contextmanager
    def span(self, kind: str, name: str, **attrs):
        """Time a block. The block can add numbers or short strings to the yielded dict."""
        t0 = time.perf_counter()
        offset = time.time() - self.started_at
        values = dict(attrs)
        otel = _TRACER.start_as_current_span(f"{kind}.{name}") if _TRACER else None
        span = otel.__enter__() if otel else None
        try:
            yield values
        finally:
            seconds = time.perf_counter() - t0
            self.spans.append(Span(kind, name, round(offset, 4), round(seconds, 4), values))
            if span is not None:
                span.set_attributes(
                    {f"organizer.{k}": v for k, v in values.items() if isinstance(v, (int, float, str, bool))}
                )
                otel.__exit__(None, None, None)

    # --- summaries ---
    def of(self, kind: str) -> list[Span]:
        return [s for s in self.spans if s.kind == kind]

    def summary(self) -> dict:
        model, tools, runs = self.of("model"), self.of("tool"), self.of("run")
        out = {
            "model": self.model,
            "started": datetime.fromtimestamp(self.started_at).isoformat(timespec="seconds"),
            "turns": len(model),
            "tool_calls": len(tools),
            "seconds": round(runs[-1].seconds if runs else sum(s.seconds for s in model + tools), 3),
            "model_seconds": round(sum(s.seconds for s in model), 3),
            "tool_seconds": round(sum(s.seconds for s in tools), 3),
        }
        for key in TOKEN_KEYS:
            out[key] = sum(int(s.attrs.get(key, 0)) for s in model)
        if runs:
            out.update({k: v for k, v in runs[-1].attrs.items() if k not in out})
        return out

    def one_line(self) -> str:
        s = self.summary()
        parts = [f"{s['seconds']:.1f} s"]
        if s["total_tokens"]:
            parts.insert(0, f"{s['total_tokens']:,} tokens")
        return " · ".join(parts)

    # --- files ---
    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(self.started_at).strftime("%Y%m%d-%H%M%S")
        path = directory / f"agent-{stamp}.jsonl"
        n = 1
        while path.exists():
            n += 1
            path = directory / f"agent-{stamp}-{n}.jsonl"
        lines = [json.dumps({"type": "summary", **self.summary()})]
        lines += [json.dumps({"type": "span", **asdict(s)}) for s in self.spans]
        path.write_text("\n".join(lines) + "\n")
        return path


def load(path: Path) -> tuple[dict, list[Span]]:
    summary, spans = {}, []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        kind = row.pop("type", None)
        if kind == "summary":
            summary = row
        elif kind == "span":
            spans.append(Span(**row))
    return summary, spans


def latest(directory: Path) -> Path | None:
    found = sorted(directory.glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime) if directory.is_dir() else []
    return found[-1] if found else None


def _tool_result(s: Span) -> str:
    a = s.attrs
    if "error" in a:
        return str(a["error"])
    if s.name == "propose_moves":
        return f"{a.get('proposed', 0)} proposed: {a.get('accepted', 0)} accepted, {a.get('rejected', 0)} rejected"
    if "count" in a:
        return f"{a['count']} {'file' if s.name == 'list_files' else 'folder'}(s)"
    return ""


def report(summary: dict, spans: list[Span]) -> str:
    """A readable breakdown: one row per model turn, with its tool calls under it."""
    rows = [
        f"Agent run {summary.get('started', '?')} · {summary.get('model', '?')} · {summary.get('files', '?')} file(s)",
        "",
        f"{'step':<34}{'time':>9}  {'tokens in / out / thinking':>28}  result",
        "-" * 100,
    ]
    for s in spans:
        if s.kind == "model":
            a = s.attrs
            calls = a.get("function_calls", 0)
            step = f"{a.get('turn', '?'):>2}  model -> " + (f"{calls} tool call(s)" if calls else "final answer")
            tokens = f"{a.get('prompt_tokens', 0):,} / {a.get('output_tokens', 0):,} / {a.get('thinking_tokens', 0):,}"
            rows.append(f"{step:<34}{s.seconds:>8.2f}s  {tokens:>28}")
        elif s.kind == "tool":
            rows.append(f"{'      ' + s.name:<34}{s.seconds:>8.3f}s  {'':>28}  {_tool_result(s)}")
    rows.append("-" * 100)
    share = summary.get("model_seconds", 0) / summary["seconds"] if summary.get("seconds") else 0
    rows.append(
        f"Total {summary.get('seconds', 0):.2f}s ({share:.0%} waiting for the model, tools "
        f"{summary.get('tool_seconds', 0):.3f}s) · {summary.get('turns', 0)} turn(s), "
        f"{summary.get('tool_calls', 0)} tool call(s)"
    )
    rows.append(
        f"Tokens {summary.get('total_tokens', 0):,} (prompt {summary.get('prompt_tokens', 0):,}, "
        f"output {summary.get('output_tokens', 0):,}, thinking {summary.get('thinking_tokens', 0):,})"
        + ("" if summary.get("finished", True) else f" · stopped at {summary.get('stop_reason', 'a limit')}")
    )
    return "\n".join(rows)
