"""Smart Downloads Organizer: sort a messy Downloads folder safely.

Modules, in the order a run uses them:
  rules       categories, subfolder rules, config file
  files       which files to look at
  duplicates  exact-copy detection
  ai          Gemini, for files the rules can't place
  planner     decide where every file goes
  mover       move files, undo log, undo
  report      read-only space report
  cleanup     move duplicates to the Trash
  agent       --agent: Gemini plans with tools, code checks every proposal
  watcher     --watch: sort new downloads once they finish
  launchagent start the watcher at login (macOS)
  ui          --ui: the app-like interface, served locally to your browser
  cli         the downloads-organizer command
"""

__version__ = "0.6.0"
