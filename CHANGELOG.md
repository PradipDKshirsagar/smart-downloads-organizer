# Changelog

All notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/),
and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Added
- The evals workflow takes a `model` input and lists the models the key can use in the job summary.

### Fixed
- The evaluation stops as soon as a daily quota is used up (for example the free tier's requests
  per day), saying when it resets, instead of retrying every remaining case for a quarter of an hour.
  It exits with 2, so the workflow shows the run as not evaluated rather than as failing cases.
- The evals workflow shows progress live in the log instead of only at the end.

## [0.7.0] - 2026-12-30

### Added
- Tracing for agent runs: latency and tokens for every model turn, duration and outcome of every
  tool call. Runs end with their cost (`· 2,900 tokens · 4.1 s`) in the CLI and the UI, and save a
  trace in `~/.downloads-organizer/logs/traces/`. Traces hold counts, never file or folder names.
- `--trace-report [FILE]`: a per-turn breakdown of the last (or a given) agent run.
- Optional OpenTelemetry spans (`pip install ".[otel]"`, then run under `opentelemetry-instrument`).
- Evaluation: 15 more cases (25 in all) and new metrics from the trace: tool use (listed the files
  before proposing), hallucinated file names, and calls to tools that don't exist. Expectations can
  include `"(stay)"` when leaving a file in place is also fine.
- A 60-tool-call limit per agent run, alongside the 25-turn limit, so a model that loops on tools
  stops with a partial plan and a warning that names the limit it hit.
- An evaluation workflow on GitHub Actions (on demand and weekly, using a `GEMINI_API_KEY` secret):
  results in the job summary, the JSON report as an artifact.
- An agent-loop state diagram in the README, including the failure paths.

### Fixed
- The evaluation retries Gemini's `503 UNAVAILABLE` ("high demand") errors like rate limits,
  instead of counting them as failed runs.

## [0.6.0] - 2026-12-29

### Added
- An evaluation harness for agent mode (`python -m evals`). It scores the agent's plans on 10
  synthetic Downloads folders with known good outcomes, including instructions and prompt-injection
  attempts, against the built-in rules as a baseline. It reports accuracy, safety violations,
  rejected proposals, turns, tokens and time, with `--repeat` for consistency and `--rules-only` to
  run offline.
- The agent records the tokens Gemini reports for each run, and `run_agent` takes a `model` argument.

### Fixed
- Found by the evaluation: the agent sometimes moved files the instruction said to leave alone (and
  its summary said it hadn't). The prompt now says how to leave files out, and that the summary must
  match the accepted proposals. The plan you review always came from code, not from the summary.
- No more "non-text parts in the response: ['thought_signature']" warnings with newer Gemini models.

### Changed
- Requires Python 3.10 or newer (3.9 reached end of life in October 2025 and was no longer tested).
- Works with google-genai 2.x and 3.x (3.x needs Python 3.11+). The Gemini API version is pinned to
  `v1beta`, the endpoint the tool was tested on, because google-genai 3.x changed its default to `v1`.
- CI uses `actions/checkout` and `actions/setup-python` v7 (Node 24).

### Documentation
- README leads with the AI agent. New [docs/agent-design.md](docs/agent-design.md): architecture, the
  agent loop, tool design, guardrails with their tests, the prompt-injection threat model and testing.

## [0.5.0] - 2026-12-29

### Added
- `--ui`: an app-like interface in your browser, served locally on `127.0.0.1` with a per-launch
  token. Plan with the rules or the agent (tool calls shown live), untick moves you don't want,
  then Apply and Undo. The plan stays on the server; Apply goes through the normal mover with an
  undo log. Standard library only, no new dependencies.
- `--agent [INSTRUCTION]`: an opt-in AI agent mode. Gemini plans the moves with three tools
  (`list_files`, `list_folders`, `propose_moves`), optionally following a plain-English instruction.
  It can only propose: code checks every proposal, explains rejections back to the agent, shows the
  plan with reasons, and moves only with `--apply`, through the normal mover with an undo log.
  Stops after 25 model turns. Sends file names, sizes and dates (never contents) to Gemini.
- Folder names proposed by the agent can be nested, like `Finance/2026`. `Duplicates` is accepted
  only for files the rules found to be exact copies.

### Documentation
- README: a demo GIF and screenshot of the interface, an Agent mode section with its tools,
  guardrails and what is sent to Gemini, and how the guardrails limit prompt injection through filenames.

## [0.4.0] - 2026-12-26

### Added
- `--watch`: keep running and sort each new download a few seconds after it finishes (`--settle`
  to change the wait). Unfinished `.crdownload` / `.part` files are ignored, files that were already
  there are never touched, and each batch gets its own undo log. Without `--apply` it only reports.
- `--install-watcher` / `--uninstall-watcher` (macOS): run `--watch --apply --no-ai` in the
  background from every login, using a LaunchAgent, with output in `~/.downloads-organizer/watcher.log`.

### Documentation
- README explains how to install pipx, update with `pipx reinstall` and remove with `pipx uninstall`,
  and lists `--version`.

## [0.3.0] - 2026-12-26

### Added
- `downloads-organizer` command, installable with `pipx install git+https://github.com/PradipDKshirsagar/smart-downloads-organizer.git`.
  Also runs as `python -m downloads_organizer`, and `--version` prints the version.
- `--trash-duplicates`: lists exact copies and the file it keeps, asks, then moves the copies to the
  system Trash so Finder's *Put Back* still works. Each pair is checked again just before trashing.
- Custom rules from `~/.downloads-organizer/config.toml` or `--config FILE`: add categories, move
  extensions, define subfolder rules. Mistakes stop the run before anything moves.
  See `config.example.toml`.
- CI runs ruff lint and format checks, and a smoke test of the installed command.

### Changed
- With no folder given, the organizer now previews `~/Downloads` (still a dry run without `--apply`).
- Undo logs are written to `~/.downloads-organizer/logs/` instead of the project folder.
  Older logs still work with `--undo`.
- The code is now a package (`downloads_organizer/`) with one module per job instead of a single
  `organizer.py`. Behaviour is unchanged.
- `requirements.txt` is replaced by the dependencies in `pyproject.toml`.

## [0.2.0] - 2026-12-26 (not tagged)

### Added
- Duplicate detection: exact copies go to `Duplicates/`, including copies of already-sorted files
  under a different name. Only files of equal size are compared.
- `--report [N]`: space by file type and by folder, the largest and oldest files, and duplicates,
  across the whole folder. Moves nothing.
- Smart subfolders such as `Images/Screenshots`, `Videos/Recordings` and
  `Documents/Invoices & Receipts`, with `--flat` to turn them off.
- Undo removes the folders it emptied.

### Fixed
- The undo log is written as each file moves, so a run that crashes halfway can still be undone.
- A file named like a category folder (for example a file called `Other`) no longer crashes the run.
  Files that can't be moved are reported and skipped.

## [0.1.0] - 2026-12-26 (not tagged)

### Added
- Sorting by extension, with Gemini used only for files the rules can't place (filenames only).
- Dry run by default, `--apply` to move files, an undo log and `--undo`.
- Never overwrites: name clashes become `name (1).ext`. Skips hidden files and unfinished downloads.
- Unit tests and GitHub Actions CI.

[0.7.0]: https://github.com/PradipDKshirsagar/smart-downloads-organizer/releases/tag/v0.7.0
[0.6.0]: https://github.com/PradipDKshirsagar/smart-downloads-organizer/releases/tag/v0.6.0
[0.5.0]: https://github.com/PradipDKshirsagar/smart-downloads-organizer/releases/tag/v0.5.0
[0.4.0]: https://github.com/PradipDKshirsagar/smart-downloads-organizer/releases/tag/v0.4.0
[0.3.0]: https://github.com/PradipDKshirsagar/smart-downloads-organizer/releases/tag/v0.3.0
