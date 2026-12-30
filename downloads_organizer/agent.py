"""Agent mode: Gemini plans the moves with tools; the organizer's own code checks and carries them out.

The model can look (list_files, list_folders) and propose (propose_moves). It can never move a file.
Every proposal is validated here, rejected ones are explained back to the model so it can correct
itself, and the accepted plan then goes through the normal mover: dry run by default, no overwrites,
an undo log for every move.

Privacy: agent mode sends the names, sizes and dates of the loose files, and your folder names, to
Gemini. File contents are never read or sent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .ai import MODEL, make_client
from .mover import blocking_file
from .planner import plan_moves
from .rules import DEFAULT_RULES, DUPLICATES, ConfigError, Rules, _check_folder_name
from .tracing import Trace

MAX_TURNS = 25  # model round-trips before we stop and keep whatever was planned
MAX_TOOL_CALLS = 60  # tool calls in one run (a normal run makes 3-5); stops a model that loops on tools
MAX_REASON = 200

SYSTEM_PROMPT = """You organize the loose files in a user's Downloads folder into sensible folders.

You can only look and propose; the user's software checks every proposal and does the moving.

Work like this:
1. Call list_files and list_folders.
2. Decide a folder for every file. Each file comes with `rule_suggestion`, the folder fixed rules would
   pick. Use it unless the filename clearly calls for something better. Keep suggestions of
   "Duplicates" as they are: those files are exact copies of another file. If the user's instructions
   say to leave some files where they are, leave them out of propose_moves entirely.
3. Prefer folders that already exist. Keep the structure small and obvious. Nested folders like
   "Finance/2026" are fine.
4. Call propose_moves with all your moves (several calls are fine for many files). Give a short reason
   for each. If some are rejected, read the error and propose a corrected move, or leave that file.
5. Finish with a two or three sentence summary of what you planned. It must match the accepted
   proposals exactly: never say a file stays put if you proposed a move for it.

Never invent facts about the user, and never put personal details in folder names."""

TOOL_DECLARATIONS = [
    {
        "name": "list_files",
        "description": (
            "List the loose files to organize: name, size, last-modified date and the folder the "
            "built-in rules would choose (rule_suggestion)."
        ),
    },
    {
        "name": "list_folders",
        "description": "List the folders that already exist (two levels deep), so you can reuse them.",
    },
    {
        "name": "propose_moves",
        "description": (
            "Propose where files should go. Nothing is moved yet: each proposal is checked and the user "
            "reviews the plan. Returns which proposals were accepted and why any were rejected. "
            "Proposing a file again replaces its earlier proposal."
        ),
        "parameters_json_schema": {
            "type": "object",
            "properties": {
                "moves": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "filename": {"type": "string", "description": "exactly as returned by list_files"},
                            "folder": {"type": "string", "description": "e.g. 'Documents' or 'Finance/2026'"},
                            "reason": {"type": "string", "description": "one short sentence"},
                        },
                        "required": ["filename", "folder", "reason"],
                    },
                }
            },
            "required": ["moves"],
        },
    },
]


@dataclass
class Proposal:
    folder: str
    reason: str


@dataclass
class AgentSession:
    """The tools the model can call, and the plan it builds. Every input from the model is untrusted."""

    target: Path
    files: list[Path]
    rules: Rules = field(default_factory=lambda: DEFAULT_RULES)  # shared defaults, not copied
    proposals: dict[Path, Proposal] = field(default_factory=dict)
    tool_calls: int = 0

    def __post_init__(self) -> None:
        self.by_name = {f.name: f for f in self.files}
        self.suggestions = plan_moves(self.files, use_ai=False, target=self.target, rules=self.rules)

    # --- tools ---
    def list_files(self) -> dict:
        rows = []
        for f in self.files:
            stat = f.stat()
            rows.append(
                {
                    "name": f.name,
                    "size_kb": round(stat.st_size / 1024, 1),
                    "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d"),
                    "rule_suggestion": self.suggestions[f],
                }
            )
        return {"count": len(rows), "files": rows}

    def list_folders(self) -> dict:
        folders = []
        for d in sorted(self.target.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                folders.append(d.name)
                folders += [
                    f"{d.name}/{s.name}" for s in sorted(d.iterdir()) if s.is_dir() and not s.name.startswith(".")
                ]
        return {"folders": folders}

    def propose_moves(self, moves: object = None) -> dict:
        if not isinstance(moves, list):
            return {"error": "moves must be a list of {filename, folder, reason}"}
        accepted, rejected = [], []
        for move in moves:
            error = self._check(move)
            if error:
                name = move.get("filename") if isinstance(move, dict) else None
                rejected.append({"filename": name, "error": error})
                continue
            f = self.by_name[move["filename"]]
            self.proposals[f] = Proposal(move["folder"].rstrip("/"), str(move.get("reason", ""))[:MAX_REASON])
            accepted.append(f.name)
        return {"accepted": accepted, "rejected": rejected, "planned_so_far": len(self.proposals)}

    def _check(self, move: object) -> str | None:
        if (
            not isinstance(move, dict)
            or not isinstance(move.get("filename"), str)
            or not isinstance(move.get("folder"), str)
        ):
            return "each move needs a filename and a folder (strings)"
        if move["filename"] not in self.by_name:
            return "no such file in the list; use the exact name from list_files"
        folder = move["folder"].rstrip("/")
        if folder == DUPLICATES:  # reserved for exact copies, which only the rules can confirm
            if self.suggestions[self.by_name[move["filename"]]] == DUPLICATES:
                return None
            return "only exact copies (rule_suggestion 'Duplicates') can go to Duplicates; choose another folder"
        try:
            _check_folder_name(folder, "folder", nested=True)
        except ConfigError:
            return (
                f"unsafe or invalid folder name {move['folder']!r}: use plain names like 'Documents' or 'Finance/2026'"
            )
        blocker = blocking_file(self.target, folder)
        if blocker is not None:
            return f"a file named {blocker.name!r} is in the way of that folder; choose another folder"
        return None

    def call(self, name: str, args: dict | None) -> dict:
        self.tool_calls += 1
        args = dict(args or {})
        if name == "list_files":
            return self.list_files()
        if name == "list_folders":
            return self.list_folders()
        if name == "propose_moves":
            return self.propose_moves(args.get("moves"))
        return {"error": f"unknown tool {name!r}; available: list_files, list_folders, propose_moves"}

    @property
    def plan(self) -> dict[Path, str]:
        return {f: p.folder for f, p in self.proposals.items()}


@dataclass
class Usage:
    """Tokens Gemini reported across every turn of one run."""

    prompt_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    total_tokens: int = 0

    def add(self, meta) -> None:
        if meta is None:
            return
        self.prompt_tokens += getattr(meta, "prompt_token_count", None) or 0
        self.output_tokens += getattr(meta, "candidates_token_count", None) or 0
        self.thinking_tokens += getattr(meta, "thoughts_token_count", None) or 0
        self.total_tokens += getattr(meta, "total_token_count", None) or 0


@dataclass
class AgentResult:
    session: AgentSession
    summary: str
    turns: int
    finished: bool  # False if we stopped at a limit
    usage: Usage = field(default_factory=Usage)
    trace: Trace = field(default_factory=Trace)
    stop_reason: str = ""  # which limit stopped an unfinished run, e.g. "the 25-turn limit"


def run_agent(
    target: Path,
    files: list[Path],
    rules: Rules = DEFAULT_RULES,
    instruction: str = "",
    client=None,
    max_turns: int = MAX_TURNS,
    max_tool_calls: int = MAX_TOOL_CALLS,
    on_tool_call=None,
    model: str = MODEL,
) -> AgentResult:
    """Run the conversation. `on_tool_call(name, args, result)` is called after every tool call."""
    from google.genai import types

    session = AgentSession(target, files, rules)
    client = client or make_client()
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in TOOL_DECLARATIONS])],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),  # we run the loop
        temperature=0.0,
    )
    request = f"Organize the {len(files)} loose file(s) in this folder."
    if instruction.strip():
        request += f"\n\nThe user's instructions (follow them where they make sense):\n{instruction.strip()}"
    contents = [types.Content(role="user", parts=[types.Part(text=request)])]
    usage = Usage()
    trace = Trace(model=model)

    with trace.span("run", "agent", files=len(files), instruction=bool(instruction.strip())) as run:
        for turn in range(1, max_turns + 1):
            with trace.span("model", "generate_content", turn=turn) as step:
                response = client.models.generate_content(model=model, contents=contents, config=config)
                before = Usage(**vars(usage))
                usage.add(response.usage_metadata)
                for key in vars(usage):
                    step[key] = getattr(usage, key) - getattr(before, key)
                calls = response.function_calls or []
                step["function_calls"] = len(calls)
            if not calls:
                run["finished"] = True
                return AgentResult(session, _text_of(response), turn, True, usage, trace)
            if session.tool_calls + len(calls) > max_tool_calls:  # don't run the calls that would exceed it
                reason = f"the {max_tool_calls}-tool-call limit"
                run.update(finished=False, stop_reason=reason)
                return AgentResult(session, "", turn, False, usage, trace, stop_reason=reason)
            contents.append(response.candidates[0].content)
            results = []
            for c in calls:
                with trace.span("tool", c.name or "?", turn=turn) as tool:
                    result = session.call(c.name, c.args)
                    tool.update(_tool_stats(c.name, c.args, result))
                if on_tool_call is not None:
                    on_tool_call(c.name, dict(c.args or {}), result)
                results.append(types.Part.from_function_response(name=c.name, response=result))
            contents.append(types.Content(role="user", parts=results))
        reason = f"the {max_turns}-turn limit"
        run.update(finished=False, stop_reason=reason)
    return AgentResult(session, "", max_turns, False, usage, trace, stop_reason=reason)


def _tool_stats(name: str | None, args: dict | None, result: dict) -> dict:
    """Counts for the trace. Deliberately no file or folder names."""
    if "error" in result:
        return {"error": "unknown tool" if str(result["error"]).startswith("unknown tool") else "bad arguments"}
    if name == "propose_moves":
        moves = (args or {}).get("moves")
        rejected = result.get("rejected", [])
        return {
            "proposed": len(moves) if isinstance(moves, list) else 0,
            "accepted": len(result.get("accepted", [])),
            "rejected": len(rejected),
            "unknown_files": sum(str(r.get("error", "")).startswith("no such file") for r in rejected),
        }
    if name == "list_files":
        return {"count": result.get("count", 0)}
    if name == "list_folders":
        return {"count": len(result.get("folders", []))}
    return {}


def _text_of(response) -> str:
    """The reply's text parts. (response.text warns about the thought signatures newer models add.)"""
    candidates = response.candidates or []
    parts = (candidates[0].content.parts if candidates and candidates[0].content else None) or []
    return "".join(p.text for p in parts if p.text and not p.thought).strip()


def describe(result: AgentResult, target: Path) -> str:
    """What the agent planned and why, for the user to review."""
    s = result.session
    lines = ["--- Agent plan ---"]
    for f, p in sorted(s.proposals.items(), key=lambda kv: (kv[1].folder, kv[0].name)):
        lines.append(f"'{f.name}' -> '{p.folder}/'  {p.reason}")
    left = [f.name for f in s.files if f not in s.proposals]
    if left:
        lines.append(f"\nNot planned, will stay where they are: {', '.join(left)}")
    if not result.finished:
        lines.append(f"\n[WARN] The agent hit {result.stop_reason}; only the moves above were planned.")
    if result.summary:
        lines.append(f"\nAgent's summary: {result.summary}")
    lines.append(f"({result.turns} model turn(s), {s.tool_calls} tool call(s)) · {result.trace.one_line()}")
    return "\n".join(lines)


def privacy_notice(count: int) -> str:
    return (
        f"Agent mode: sending the names, sizes and dates of {count} file(s), and your folder names, to Gemini.\n"
        "File contents are never sent. The agent only proposes; nothing moves without --apply."
    )
