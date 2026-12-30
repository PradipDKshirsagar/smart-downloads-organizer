"""A local web interface for the organizer: `downloads-organizer --ui`.

A small HTTP server (standard library only) listens on 127.0.0.1 and serves one page. Safety:

- Every API call must carry the random token from the URL the command prints, and the Host header
  must be this server, so other websites open in the browser can't drive it.
- The plan lives here on the server. The browser only says which planned moves to keep, so it can't
  add files or choose folders.
- Apply goes through the same mover as the CLI: no overwrites, an undo log for every move.
  Undo only reverts runs made from this window.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, agent, duplicates, paths
from .files import list_candidate_files
from .mover import execute, undo
from .planner import plan_moves
from .rules import DEFAULT_RULES, DUPLICATES, Rules, extension_of

TOKEN_HEADER = "X-Organizer-Token"
MAX_BODY = 256 * 1024
MAX_INSTRUCTION = 1000


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Job:
    """One planning run (rules or agent). Runs in a background thread; the page polls it."""

    id: str
    mode: str
    status: str = "running"  # running | done | error
    events: list[dict] = field(default_factory=list)
    error: str | None = None
    result: dict | None = None
    plan: dict[Path, str] = field(default_factory=dict)  # never taken from the browser
    applied: bool = False

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "mode": self.mode,
            "status": self.status,
            "events": list(self.events),
            "error": self.error,
            "result": self.result,
            "applied": self.applied,
        }


class App:
    def __init__(self, target: Path, rules: Rules = DEFAULT_RULES, client_factory=None) -> None:
        self.target = target
        self.rules = rules
        self.client_factory = client_factory  # tests pass a fake Gemini client
        self.lock = threading.Lock()  # one plan, apply or undo at a time
        self.jobs: dict[str, Job] = {}
        self.logs: list[Path] = []  # undo logs written from this window, newest last

    # --- read ---
    def state(self) -> dict:
        files = list_candidate_files(self.target, verbose=False)
        rows = []
        for f in files:
            try:
                stat = f.stat()
            except OSError:
                continue
            rows.append(
                {
                    "name": f.name,
                    "ext": extension_of(f).lstrip(".").upper()[:4],
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d"),
                }
            )
        folders = []
        for d in sorted(self.target.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                count = sum(1 for p in d.rglob("*") if p.is_file() and not p.name.startswith("."))
                folders.append({"name": d.name, "files": count})
        return {
            "version": __version__,
            "target": str(self.target),
            "name": self.target.name,
            "files": rows,
            "folders": folders,
            "ai_available": self.ai_available(),
            "can_undo": bool(self.logs),
        }

    def ai_available(self) -> bool:
        return self.client_factory is not None or bool(
            os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        )

    def job(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise ApiError(404, "no such plan")
        return job

    # --- plan ---
    def start_plan(self, mode: object, instruction: object) -> Job:
        if mode not in ("rules", "agent"):
            raise ApiError(400, "mode must be 'rules' or 'agent'")
        if not isinstance(instruction, str):
            instruction = ""
        if len(instruction) > MAX_INSTRUCTION:
            raise ApiError(400, f"instruction is longer than {MAX_INSTRUCTION} characters")
        if mode == "agent" and not self.ai_available():
            raise ApiError(400, "agent mode needs GEMINI_API_KEY set in the terminal that started the UI")
        if self.lock.locked():
            raise ApiError(409, "busy with another plan; try again in a moment")
        job = Job(id=uuid.uuid4().hex, mode=mode)
        self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job, instruction), daemon=True).start()
        return job

    def _run(self, job: Job, instruction: str) -> None:
        with self.lock:
            try:
                duplicates._hash_cache.clear()
                files = list_candidate_files(self.target, verbose=False)
                if job.mode == "rules":
                    self._plan_with_rules(job, files)
                else:
                    self._plan_with_agent(job, files, instruction)
                job.status = "done"
            except Exception as e:  # no key, network, quota, bad response
                job.error = str(e) or e.__class__.__name__
                job.status = "error"

    def _plan_with_rules(self, job: Job, files: list[Path]) -> None:
        job.events.append({"text": f"Checking {len(files)} file(s) against the rules", "ok": True})
        plan = plan_moves(files, use_ai=False, target=self.target, rules=self.rules)
        reasons = {f: self._rule_reason(f, folder) for f, folder in plan.items()}
        self._finish(job, files, plan, reasons, summary="", extra={})

    def _plan_with_agent(self, job: Job, files: list[Path], instruction: str) -> None:
        job.events.append({"text": f"Sending names, sizes and dates of {len(files)} file(s) to Gemini", "ok": True})
        client = self.client_factory() if self.client_factory else None
        result = agent.run_agent(
            self.target,
            files,
            self.rules,
            instruction=instruction,
            client=client,
            on_tool_call=lambda name, args, res: job.events.append(describe_tool_call(name, args, res)),
        )
        plan = result.session.plan
        reasons = {f: p.reason for f, p in result.session.proposals.items()}
        result.trace.save(paths.LOG_DIR / "traces")
        stats = result.trace.summary()
        extra = {
            "turns": result.turns,
            "tool_calls": result.session.tool_calls,
            "finished": result.finished,
            "stop_reason": result.stop_reason,
            "tokens": stats["total_tokens"],
            "seconds": stats["seconds"],
        }
        self._finish(job, files, plan, reasons, summary=result.summary, extra=extra)

    def _finish(self, job, files, plan, reasons, summary, extra) -> None:
        job.plan = plan
        moves = [
            {"file": f.name, "folder": folder, "reason": reasons.get(f, ""), "duplicate": folder == DUPLICATES}
            for f, folder in sorted(plan.items(), key=lambda kv: (kv[1], kv[0].name.lower()))
        ]
        job.result = {
            "moves": moves,
            "unplanned": [f.name for f in files if f not in plan],
            "summary": summary,
            **extra,
        }

    def _rule_reason(self, f: Path, folder: str) -> str:
        if folder == DUPLICATES:
            return "exact copy of another file"
        category = self.rules.category_for(f)
        if category is None:
            return "no rule matched"
        ext = "." + extension_of(f).lstrip(".")
        if folder != category:
            return f"{ext} files go to {category}; the name matched a subfolder rule"
        return f"{ext} files go to {category}"

    # --- act ---
    def apply(self, job_id: object, selected: object) -> dict:
        if not isinstance(job_id, str):
            raise ApiError(400, "missing plan id")
        job = self.job(job_id)
        if job.status != "done":
            raise ApiError(409, "this plan isn't ready")
        if job.applied:
            raise ApiError(409, "this plan was already applied; make a new one")
        if not isinstance(selected, list) or not all(isinstance(n, str) for n in selected):
            raise ApiError(400, "selected must be a list of file names")
        keep = set(selected)
        # only files that are still loose in the folder; anything moved or deleted since planning is skipped
        plan = {f: d for f, d in job.plan.items() if f.name in keep and f.is_file() and f.parent == self.target}
        if not plan:
            raise ApiError(400, "nothing selected to move")
        if not self.lock.acquire(blocking=False):
            raise ApiError(409, "busy; try again in a moment")
        try:
            duplicates._hash_cache.clear()
            result = execute(self.target, plan, apply=True)
            job.applied = True
            if result.log_path is not None:
                self.logs.append(result.log_path)
        finally:
            self.lock.release()
        return {
            "moved": [{"file": src.name, "to": str(dest.relative_to(self.target))} for src, dest in result.moved],
            "failed": result.failed,
            "log": str(result.log_path) if result.log_path else None,
        }

    def undo_last(self) -> dict:
        if not self.logs:
            raise ApiError(400, "nothing to undo from this window")
        if not self.lock.acquire(blocking=False):
            raise ApiError(409, "busy; try again in a moment")
        try:
            log = self.logs.pop()
            restored = undo(log)
        finally:
            self.lock.release()
        return {"restored": [p.name for p in restored], "log": str(log)}


def describe_tool_call(name: str, args: dict, result: dict) -> dict:
    """A one-line, human summary of an agent tool call for the page."""
    if name == "list_files":
        return {"text": f"list_files() → {result.get('count', 0)} file(s)", "ok": True}
    if name == "list_folders":
        return {"text": f"list_folders() → {len(result.get('folders', []))} folder(s)", "ok": True}
    if name == "propose_moves":
        if "error" in result:
            return {"text": f"propose_moves() → {result['error']}", "ok": False}
        moves = args.get("moves")
        accepted, rejected = result.get("accepted", []), result.get("rejected", [])
        event = {
            "text": f"propose_moves({len(moves) if isinstance(moves, list) else 0}) → "
            f"{len(accepted)} accepted, {len(rejected)} rejected",
            "ok": not rejected,
        }
        if rejected:
            event["details"] = [f"{r.get('filename')}: {r.get('error')}" for r in rejected][:10]
        return event
    return {"text": f"{name}() → unknown tool", "ok": False}


def page() -> bytes:
    return (resources.files("downloads_organizer") / "web" / "index.html").read_bytes()


class Handler(BaseHTTPRequestHandler):
    server: UIServer
    server_version = "downloads-organizer"

    def log_message(self, format, *args) -> None:  # keep the terminal for the organizer's own output
        pass

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        try:
            if self.headers.get("Host") not in self.server.allowed_hosts:
                raise ApiError(403, "unexpected Host header")
            path = urlsplit(self.path).path
            if method == "GET" and path == "/":
                self._send(200, page(), "text/html; charset=utf-8")
                return
            if not path.startswith("/api/"):
                raise ApiError(404, "not found")
            token = self.headers.get(TOKEN_HEADER, "")
            if not secrets.compare_digest(token, self.server.token):
                raise ApiError(403, "missing or wrong token; open the link the command printed")
            self._json(200, self._api(method, path))
        except ApiError as e:
            self._json(e.status, {"error": str(e)})
        except Exception as e:  # never leave the page hanging
            self._json(500, {"error": f"{e.__class__.__name__}: {e}"})

    def _api(self, method: str, path: str) -> dict:
        app = self.server.app
        if method == "GET" and path == "/api/state":
            return app.state()
        if method == "GET" and path.startswith("/api/jobs/"):
            return app.job(path.rsplit("/", 1)[-1]).to_json()
        if method == "POST":
            body = self._body()
            if path == "/api/plan":
                return app.start_plan(body.get("mode"), body.get("instruction", "")).to_json()
            if path == "/api/apply":
                return app.apply(body.get("job"), body.get("selected"))
            if path == "/api/undo":
                return app.undo_last()
        raise ApiError(404, "not found")

    def _body(self) -> dict:
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "expected application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError(413, "request too large")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "invalid JSON") from None
        if not isinstance(body, dict):
            raise ApiError(400, "expected a JSON object")
        return body

    def _json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app: App, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.app = app
        self.token = secrets.token_urlsafe(24)
        actual = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{actual}", f"localhost:{actual}"}
        self.url = f"http://127.0.0.1:{actual}/#token={self.token}"


def serve(target: Path, rules: Rules = DEFAULT_RULES, port: int = 0, open_browser: bool = True) -> None:
    try:
        server = UIServer(App(target, rules), port)
    except OSError as e:
        raise SystemExit(f"Couldn't start the UI on port {port}: {e}") from None
    print(
        f"Organizer UI for {target}\nOpen: {server.url}\nOnly this computer can reach it. Press Ctrl+C to stop.",
        flush=True,
    )
    if open_browser:
        webbrowser.open(server.url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped the UI.")
    finally:
        server.server_close()
