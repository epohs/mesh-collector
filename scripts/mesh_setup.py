#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#   "prompt-toolkit==3.0.53",  # imported directly, and its internals are relied on: see setup_question
#   "questionary==2.1.1",
#   "rich==15.0.0",
# ]
# ///
"""mesh_setup: install, configure and check MeshSuite on this machine.

  Set up            clone the collector and the readers you pick, install their packages, write their configs
  Add a component   the web dashboard, the console or transmit, beside what's installed
  Change settings   the radio link, the archive, the readers, transmit
  Deploy guide      systemd units and an nginx file filled in for this install, with the steps to install them
  Check             read-only: the checkouts, configs, permissions, and whether the node answers

Run it with no arguments; --help is the short guide. macOS and Linux, through uv, which brings the
Python and the three libraries above. It never writes to /etc, runs systemctl or sudo, or edits a
file git tracks.
"""

from __future__ import annotations

import sys

# Everything above the third-party imports has to parse on an old python3, so this can say what to
# do instead of failing with a traceback.
NEEDS_UV = """\
mesh_setup.py runs through uv, which brings the Python and libraries it needs:

  uv run scripts/mesh_setup.py

No uv yet? https://docs.astral.sh/uv/getting-started/installation/"""

if sys.platform not in ("darwin", "linux"):
  sys.exit("mesh_setup.py runs on macOS and Linux.")
if sys.version_info < (3, 13):
  sys.exit(NEEDS_UV)

import argparse
import difflib
import getpass
import grp
import json
import logging
import os
import platform
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import time
import tomllib
import traceback
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

try:
  import questionary
  from prompt_toolkit.completion import PathCompleter
  from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
  from prompt_toolkit.layout import FormattedTextControl, Window
  from prompt_toolkit.shortcuts import CompleteStyle
  from questionary import Choice, Separator
  from rich.console import Console
  from rich.markup import escape as esc
  from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
  from rich.text import Text
  from rich.theme import Theme
except ImportError:
  sys.exit(NEEDS_UV)

VERSION = "2.0.0"
PURPOSE = "your Meshtastic archive, its dashboard and console"



# ── Settings: edit to taste ───────────────────────────────────────────────────

CLONE_TIMEOUT = 300    # seconds for one git clone
SYNC_TIMEOUT = 1200    # one uv sync: the first can download Python and every package
PROBE_TIMEOUT = 30     # opening the radio link and reading the node's name
REACH_TIMEOUT = 5      # a TCP connect, tried before anything slower

# Logs, backups and the remembered layout. State rather than config: nothing here is a setting.
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "mesh-setup"
LOGS_SPACE = 5 * 10**6   # every run's log together; the oldest go first



# ── Constants ─────────────────────────────────────────────────────────────────

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform == "linux"
HAS_SYSTEMD = IS_LINUX and Path("/run/systemd/system").is_dir()   # sd_booted()'s own test
HOME = Path.home()

GITHUB = "https://github.com/epohs/"


@dataclass(frozen=True)
class Project:
  key: str
  name: str          # its pyproject name, and its folder's default name
  title: str         # what the menus call it
  package: str       # the folder its config.json lives in; mesh-link has none
  url: str
  extra: str = ""    # the extra that brings mesh-link in, for the two that can use it


PROJECTS = {
  "collector": Project("collector", "mesh-collector", "Collector", "mesh_collector",
                       GITHUB + "mesh-collector.git", extra="tx"),
  "mesh-link": Project("mesh-link", "mesh-link", "mesh-link", "", GITHUB + "mesh-link.git"),
  "rxonly": Project("rxonly", "RxOnly", "Web dashboard", "rxonly", GITHUB + "RxOnly.git"),
  "console": Project("console", "mesh-console", "Console", "mesh_console", GITHUB + "mesh-console.git",
                     extra="send"),
}
ORDER = tuple(PROJECTS)
READERS = ("rxonly", "console")

# These two find mesh-link at ../mesh-link, written into their pyproject.toml, and uv takes that from
# nowhere else (it refuses `[sources]` in a uv.toml). Every uv sync needs it there, extra or not. So
# when mesh-link lives somewhere else, a symlink by that name beside each points to it.
CONSUMERS = ("collector", "console")

# A system unit has no XDG_RUNTIME_DIR, so mesh-link's default would put the socket in the unit's
# private /tmp, out of every client's reach. The unit's RuntimeDirectory= makes this one instead.
DEPLOYED_SOCKET = "/run/mesh-collector/control.sock"
UNIT_DIR = Path("/etc/systemd/system")

# Never a place to install into in its own right.
NEVER_TOUCH = {
  Path(p).resolve()
  for p in ("/", "/Users", "/home", "/Volumes", "/media", "/mnt", "/System", "/Library", "/Applications",
            "/private", "/usr", "/var", "/etc", "/opt", "/bin", "/sbin", "/tmp", "/dev", "/run")
}

BACK = object()     # a step or task returns this when the user backs out
QUIT = object()     # the menu's Quit, which Esc also picks
RESCAN = object()
TYPED = object()
MISSING = object()  # a config key that isn't there


@dataclass
class Run:
  """What this run knows besides its options, in one place: main() starts it fresh."""
  task: str = ""                  # the task under way; the line above each question names it
  section: str = ""               # ... and the part of it the question is about
  dry_run: bool = False
  argv: list = field(default_factory=list)
  steps: tuple | None = None      # (done, of) while a plan is carried out, so a stop can say how far it got
  changed: bool = False           # a step finished this run, so a stop can't say nothing changed
  said: set = field(default_factory=set)   # hints given this run, which needn't come again
  log: Path | None = None
  failed: bool = False            # something went wrong (a red line): the run exits 1
  task_failed: bool = False       # ... in the task under way, so its last line isn't green

  def reset(self) -> None:
    self.__init__()


RUN = Run()
LOG = logging.getLogger("mesh-setup")
LOG.propagate = False
LOG.addHandler(logging.NullHandler())   # until start_log: nothing written, nothing printed
logging.raiseExceptions = False          # a log that can't be written never stops the run


class StepFailed(Exception):
  """A step of the plan couldn't be done; the message says why and what to do about it."""


class TemplateDrift(StepFailed):
  """A deploy template no longer has what the renderer replaces."""


class Interrupted(KeyboardInterrupt):
  """SIGTERM or SIGHUP, stopping the run the way Ctrl-C does."""

  def __init__(self, signum: int):
    super().__init__()
    self.signum = signum



# ── Terminal UI ───────────────────────────────────────────────────────────────
# A light take on clack: a left rail, ◆ for a question, ◇ once it's answered.

THEME = Theme({
  "rail": "bright_black",
  "hint": "bright_black",
  "accent": "cyan",
  "ok": "green",
  "warn": "yellow",
  "bad": "red",
  "strong": "bold",
  "version": "yellow",
  "heading": "bold blue",
  "term": "green",
})
console = Console(highlight=False, theme=THEME)
errors = Console(stderr=True, highlight=False, theme=THEME)  # warnings, failures, stops: past a > redirect

QSTYLE = questionary.Style([
  ("qmark", "fg:ansicyan bold"),
  ("question", "bold"),
  ("answer", "fg:ansicyan"),
  ("pointer", "fg:ansicyan bold"),
  ("highlighted", "fg:ansicyan"),
  ("selected", "fg:ansicyan"),
  ("instruction", "fg:ansibrightblack"),
  ("hint", "fg:ansibrightblack"),
  ("disabled", "fg:ansibrightblack"),
  ("text", ""),
  ("rail", "fg:ansibrightblack"),
  ("task", "fg:ansicyan bold"),
  ("subject", "bold"),
  ("pick", "fg:ansigreen"),            # an action that finishes what you're doing: save, go
  ("nav", "fg:ansiblue"),              # an action that moves around
  ("separator", "fg:ansibrightblack"),
  ("warn", "fg:ansiyellow"),           # an action that needs doing: an unfinished setup
])


def _line(mark: str, style: str, body: str | Text = "", to: Console | None = None) -> None:
  """One mark and its text. Long text wraps with the rail carried down, so the left edge stays unbroken."""
  to = to or console
  if not body:
    to.print(Text(mark, style=style))
    return
  text = body if isinstance(body, Text) else Text.from_markup(body)
  LOG.info("%s  %s", mark, text.plain)
  carry = Text(" " if mark == "└" else "│", style="rail")
  tint = "" if style == "rail" else style  # done, warnings and failures take their mark's color
  for number, line in enumerate(text.wrap(to, max(20, to.width - 3))):
    lead = Text(mark, style=style) if number == 0 else carry.copy()
    # assemble, not lead + line: + would carry the mark's style under the whole line
    to.print(Text.assemble(lead, "  ", line, style=tint), no_wrap=True, crop=False)


def say(body: str | Text = "") -> None:
  """│  text. Markup is allowed, so pass anything a user typed or a file held through esc()."""
  _line("│", "rail", body)


def done(body: str | Text) -> None:
  _line("◇", "ok", body)


def warn(body: str | Text) -> None:
  _line("▲", "warn", body, errors)


def fail(body: str | Text) -> None:
  """Something went wrong, said in red: the task's last line won't be green, and the run exits 1."""
  RUN.failed = RUN.task_failed = True
  _line("■", "bad", body, errors)


def outro(body: str, good: bool = True, to: Console | None = None) -> None:
  """A task's last line. After a failure in that task it's never green."""
  _line("└", "rail", f"[{'ok' if good and not RUN.task_failed else 'warn'}]{body}[/]", to)


def intro() -> None:
  console.print(Text.assemble(("┌", "rail"), "  ", ("MeshSuite setup", "bold"), ("  ·  ", "rail"), PURPOSE))
  say()


def once(hint: str) -> bool:
  """True the first time a run asks about `hint`: for advice that needn't come again."""
  if hint in RUN.said:
    return False
  RUN.said.add(hint)
  return True


def boxed(lines: list[Text], title: str = "") -> None:
  """A small box on the rail, for summaries, with a title in its top edge if given."""
  limit = max(20, console.width - 10)
  for line in lines:
    line.truncate(limit, overflow="ellipsis")
  width = max(max(line.cell_len for line in lines) + 2, len(title) + 4)
  top = f" {title} " + "─" * (width - len(title) - 2) if title else "─" * width
  say(Text("┌" + top + "┐", style="hint"))
  for line in lines:
    say(Text.assemble(("│ ", "hint"), line, " " * (width - 1 - line.cell_len), ("│", "hint")))
  say(Text("└" + "─" * width + "┘", style="hint"))


@contextmanager
def busy(label: str):
  """A spinner on the rail, with the time so far, for a step that can't say how far along it is."""
  with Progress(TextColumn("[rail]│[/] "), SpinnerColumn("dots", style="accent"), TextColumn(label),
                TimeElapsedColumn(), console=console, transient=True) as bar:
    bar.add_task("", total=None)
    yield



# ── Prompts ───────────────────────────────────────────────────────────────────
# Each prompt erases itself when answered and leaves one "◇ question  answer" line.

def _answered(message: str, answer: str) -> None:
  LOG.info("◇  %s  → %s", message, answer)
  console.print(Text.assemble(("◇", "ok"), "  ", (message, "hint"), "  ", (answer, "accent")))
  say()


def option(label: str, value, hint: str = "", *, width: int = 0, disabled: str | None = None,
           checked: bool = False) -> Choice:
  """A choice: its label, then a dim hint. A disabled one says why in place of the hint."""
  if disabled:
    return Choice(title=label.ljust(width), value=value, disabled=disabled)
  title = [("class:text", label.ljust(width))]
  if hint:
    title.append(("class:hint", "  " + hint))
  return Choice(title=title, value=value, checked=checked)


class StyledTitle(list):
  """A choice's styled title that remembers its plain label, which is what's echoed once it's picked."""

  def __init__(self, tokens: list[tuple[str, str]], label: str):
    super().__init__(tokens)
    self.label = label

  def __str__(self) -> str:
    return "".join(text for _, text in self)


def action_choice(label: str, value, icon: str, *, style: str = "nav", hint: str = "") -> Choice:
  """A choice that does something rather than naming something: an icon and a color of its own."""
  tokens = [(f"class:{style}", f"{icon} {label}")] + ([("class:hint", "  " + hint)] if hint else [])
  return Choice(title=StyledTitle(tokens, label), value=value)


def back(label: str = "Back") -> Choice:
  return action_choice(label, BACK, "←")


def divider() -> Separator:
  return Separator("─" * 13)


def group(heading: str = "") -> Separator:
  """A heading in a list, for the choices under it; without one, a plain line."""
  return Separator(f"{heading} " + "─" * max(3, 22 - len(heading)) if heading else "─" * 23)


def label_of(choice: Choice) -> str:
  title = choice.title
  if isinstance(title, StyledTitle):
    return title.label
  if isinstance(title, list):
    return title[0][1].strip()
  return str(title).strip()


def task_line() -> list[tuple[str, str]]:
  """The task under way, and the part of it the question is about: "Set up  ›  Radio link"."""
  if not RUN.task:
    return []
  tokens = [("class:rail", "│  "), ("class:task", RUN.task)]
  if RUN.section:
    tokens += [("class:rail", "  ›  "), ("class:subject", RUN.section)]
  return tokens


# Every question shows on the line above it what it's part of. Esc backs out of every question: a
# list picks its Back choice (Quit in the menu), a yes/no answers No or goes back where the caller
# asks, a typed field goes back. Option-arrows send Esc plus a key, so a lone Esc waits a moment for
# a second one, and those still move by word.
def setup_question(question, escape):
  app = question.application
  if line := task_line():
    app.layout.container.children.insert(0, Window(FormattedTextControl(line), dont_extend_height=True,
                                                   wrap_lines=True))
  bindings = KeyBindings()
  bindings.add("escape")(escape)
  bindings.add("escape", "enter")(lambda event: None)  # Option+Return: Meta+Enter would accept ""
  app.key_bindings = merge_key_bindings([app.key_bindings, bindings])
  app.ttimeoutlen = app.timeoutlen = 0.05
  return question


def ask_select(message: str, choices: list, default=None, *, echo: bool = True, on_escape=BACK,
               esc_hint: str = "Esc goes back"):
  """Pick one. Esc picks the choice whose value is `on_escape`, the Back choice unless said otherwise."""
  leaves = any(isinstance(c, Choice) and c.value is on_escape for c in choices)
  # The choice itself, not its value: a value read from a file is equal to one here but never the same
  # object, and questionary would match 0 to False.
  default = next((c for c in choices if isinstance(c, Choice) and not c.disabled and same_value(c.value, default)),
                 None) if default is not None else None
  question = questionary.select(
    message, choices=choices, default=default, qmark="◆ ", pointer="●", style=QSTYLE,
    instruction=esc_hint if leaves and esc_hint else " ", erase_when_done=True,
  )

  def escape(event) -> None:
    if leaves:
      event.app.exit(result=on_escape)

  value = setup_question(question, escape).unsafe_ask()
  picked = next(c for c in choices if isinstance(c, Choice) and c.value is value)  # 0 == False: by identity
  if echo and value is not BACK:
    _answered(message, label_of(picked))
  else:
    LOG.info("◇  %s  → %s", message, label_of(picked))
  return value


def same_value(value, other) -> bool:
  """The same object (the sentinels), or equal and of one type (so 0 isn't False)."""
  return value is other or (type(value) is type(other) and value == other)


def ask_checkbox(message: str, choices: list, *, at_least_one: bool = False, none_said: str = "none"):
  """Tick any number, or BACK."""
  question = questionary.checkbox(
    message, choices=choices, qmark="◆ ", pointer="●", style=QSTYLE, erase_when_done=True,
    instruction="Space ticks · Enter confirms · Esc goes back",
    validate=(lambda picked: bool(picked) or "Tick at least one with Space, or press Esc to go back.")
    if at_least_one else (lambda picked: True),
  )
  values = setup_question(question, lambda event: event.app.exit(result=BACK)).unsafe_ask()
  if values is BACK:
    LOG.info("◇  %s  → Esc, back", message)
    return BACK
  _answered(message, ", ".join(label_of(c) for c in choices if isinstance(c, Choice) and c.value in values)
            or none_said)
  return values


def ask_confirm(message: str, default: bool = True, *, on_escape=False):
  """Yes or No. Esc answers `on_escape`: No, unless the caller needs a way back (BACK)."""
  question = questionary.confirm(message, default=default, qmark="◆ ", style=QSTYLE, auto_enter=True,
                                 erase_when_done=True)
  answer = setup_question(question, lambda event: event.app.exit(result=on_escape)).unsafe_ask()
  if answer is BACK:
    LOG.info("◇  %s  → Esc, back", message)
  else:
    _answered(message, "Yes" if answer else "No")
  return answer


def ask_go(go: str):
  """"Go ahead?", the last question before anything changes: "go" or BACK. The first choice names it."""
  return ask_select("Go ahead?", [action_choice(go, "go", "✓", style="pick"), back()], default="go")


def typed_field(message: str, hint: str = "", **kwargs):
  """A typed answer, or BACK. Esc closes the suggestions first. The hint sits right after the question."""
  question = questionary.text(message, qmark="◆ ", style=QSTYLE, erase_when_done=True,
                              instruction=" · ".join(filter(None, [hint, "Esc goes back"])), **kwargs)

  def escape(event) -> None:
    if event.current_buffer.complete_state:
      event.current_buffer.cancel_completion()
    else:
      event.app.exit(result=BACK)

  answer = setup_question(question, escape).unsafe_ask()
  if answer is BACK:
    LOG.info("◇  %s  → Esc, back", message)
  return answer


def ask_text(message: str, default: str = "", hint: str = "", check: Callable[[str], str | None] | None = None):
  """Typed text, trimmed, or BACK. `check(text)` can return a reason to refuse it."""

  def validate(raw: str):
    if not raw.strip():
      return "Type something, or press Esc to go back."
    try:
      return (check(raw.strip()) if check else None) or True
    except OSError as error:   # a path the check looked at that can't be looked at
      return f"Can't look there: {error.strerror or error}."

  answer = typed_field(message, hint, default=default, validate=validate)
  if answer is BACK:
    return BACK
  _answered(message, answer.strip())
  return answer.strip()


def whole_number(raw: str) -> int | None:
  try:
    return int(raw.strip().replace(",", "").replace("_", ""))
  except ValueError:
    return None


def ask_int(message: str, default: int, low: int, high: int, hint: str = ""):
  """A whole number from `low` to `high`, or BACK. Thousands separators are fine."""

  def validate(raw: str):
    value = whole_number(raw)
    if value is None or not low <= value <= high:
      return f"Type a whole number from {low:,} to {high:,}."
    return True

  raw = typed_field(message, hint, default=str(default), validate=validate)
  if raw is BACK:
    return BACK
  value = whole_number(raw)
  _answered(message, f"{value:,}")
  return value


def clean_path(raw: str) -> Path:
  """Accept typed, pasted or dragged-in paths (Terminal escapes spaces when you drag a folder in).
  os.path's expanduser, since Path's raises on a "~" that names no home folder, and the field checks
  every keystroke."""
  text = raw.strip()
  if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
    text = text[1:-1]
  path = Path(os.path.expanduser(text))
  if not path.exists() and "\\" in text:
    path = Path(os.path.expanduser(re.sub(r"\\(.)", r"\1", text)))
  return Path(os.path.abspath(path))


def stray_tilde(raw: str) -> bool:
  """A "~" that names no home folder: "~V", a slip for "~/". It would make a folder named "~V" here."""
  text = raw.strip().strip("'\"")
  return text.startswith("~") and os.path.expanduser(text).startswith("~")


def ask_path(message: str, default: Path, check: Callable[[Path], str | None]):
  """A folder, typed with Tab completion, or BACK. `check(path)` can return a reason to refuse it."""

  def validate(raw: str):
    if not raw.strip():
      return "Type a folder, or press Tab for suggestions."
    if stray_tilde(raw):
      return "Start with ~/ for your home folder."
    try:
      return check(clean_path(raw)) or True
    except OSError as error:   # a folder this user can't look into
      return f"Can't look there: {error.strerror or error}."

  raw = typed_field(message, "Tab completes", default=tilde(default), validate=validate,
                    completer=PathCompleter(only_directories=True, expanduser=True),
                    complete_style=CompleteStyle.COLUMN)
  if raw is BACK:
    return BACK
  path = clean_path(raw)
  _answered(message, tilde(path))
  return path



# ── Small helpers ─────────────────────────────────────────────────────────────

def run(cmd: list[str], *, cwd: Path | None = None, timeout: float = 300) -> subprocess.CompletedProcess:
  """A command's result. Each has a time limit, so a hung clone or a wedged serial port can't hang
  the run. One that timed out or isn't installed reads as failed (124, 127), never as an exception."""
  started = time.monotonic()
  try:
    result = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            errors="replace", check=False, timeout=timeout)
  except subprocess.TimeoutExpired:
    result = subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]} timed out")
  except FileNotFoundError:
    result = subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]} isn't installed")
  log_command(result, time.monotonic() - started)
  return result


def log_command(result: subprocess.CompletedProcess, seconds: float) -> None:
  """A command in the log: what ran, how it ended, how long it took, and when it failed, the end of
  what it said."""
  LOG.info("$  %s  → %s in %.1fs", shlex.join(map(str, result.args)), result.returncode, seconds)
  if result.returncode != 0:
    for line in (result.stderr or result.stdout or "").strip().splitlines()[-12:]:
      LOG.info("   %s", line)


def last_words(result: subprocess.CompletedProcess) -> str:
  """The line of a failed command's output most likely to say why."""
  lines = [line.strip() for line in (result.stderr or result.stdout or "").strip().splitlines() if line.strip()]
  errors_said = [line for line in lines if line.lower().startswith(("error", "fatal"))]
  line = (errors_said or lines or ["no reason given"])[-1]
  return re.sub(r"^(error|fatal):\s*", "", line, flags=re.IGNORECASE)


def plural(count: int, word: str, many: str | None = None) -> str:
  return f"{count:,} {word if count == 1 else (many or word + 's')}"


def tilde(path) -> str:
  text, home = str(path), str(HOME)
  return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def term(command: str) -> str:
  """A command to type, in its own color."""
  return f"[term]{esc(command)}[/]"


def cd_and(path: Path, command: str) -> str:
  short = tilde(path)
  rest = short.removeprefix("~")
  # quoting would stop the shell expanding ~, so a path that needs quotes is given whole
  return f"cd {short if shlex.quote(rest) == rest else shlex.quote(str(path))} && {command}"


def seconds(span: float) -> str:
  return f"{span:.0f}s" if span < 60 else f"{int(span // 60)}m {int(span % 60):02d}s"


def nearest_existing(path: Path) -> Path | None:
  """The closest folder that's already there, when it can be written to: where a new one would be made."""
  for candidate in (path, *path.parents):
    if candidate.is_dir():
      return candidate if os.access(candidate, os.W_OK) else None
  return None


def install_hint(name: str) -> str:
  return ("brew install " if IS_MAC else "sudo apt install ") + name


def atomic_write(path: Path, text: str) -> None:
  """Written whole or not at all: a stop halfway leaves the old file, never half a new one."""
  path.parent.mkdir(parents=True, exist_ok=True)
  temp = path.with_name(f".{path.name}.tmp")
  temp.write_text(text, encoding="utf-8")
  os.replace(temp, path)


def user_exists(name: str) -> bool:
  try:
    pwd.getpwnam(name)
  except KeyError:
    return False
  return True


def group_exists(name: str) -> bool:
  try:
    grp.getgrnam(name)
  except KeyError:
    return False
  return True


def primary_group(user: str) -> str:
  try:
    return grp.getgrgid(pwd.getpwnam(user).pw_gid).gr_name
  except KeyError:
    return user


def in_group(user: str, group_name: str) -> bool | None:
  """Whether `user` belongs to `group_name`, as a member or by their primary group. None when either
  doesn't exist here."""
  try:
    entry, user_entry = grp.getgrnam(group_name), pwd.getpwnam(user)
  except KeyError:
    return None
  return user in entry.gr_mem or user_entry.pw_gid == entry.gr_gid


MAC_ADDRESS = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")


def bluetooth_state(address: str) -> tuple[bool, str]:
  """(fine, what was found) for this computer's Bluetooth, asked of BlueZ itself rather than inferred
  from group membership: Debian 13 lets every user reach BlueZ with no group, and an rfkill block
  (which once left a Pi's adapter off at every boot) is invisible to a group check. Read-only."""
  shown = run(["bluetoothctl", "show"], timeout=10)
  said = shown.stdout or ""
  if shown.returncode == 127:
    return False, "bluetoothctl isn't installed, so BlueZ probably isn't either: sudo apt install bluez."
  if shown.returncode != 0 or "Controller" not in said:
    return False, (f"BlueZ didn't describe an adapter ({last_words(shown)}). If this computer has one, "
                   "this user may need the bluetooth group: sudo usermod -aG bluetooth $USER.")
  if "off-blocked" in said:
    return False, ("Bluetooth is switched off by an rfkill block, which comes back every boot: "
                   "sudo rfkill unblock bluetooth. The collector's README has the fix without rfkill.")
  if "Powered: yes" not in said:
    return False, "The Bluetooth adapter is off: bluetoothctl power on."
  if not MAC_ADDRESS.match(address):
    return True, "Bluetooth is on."
  if "Paired: yes" not in run(["bluetoothctl", "info", address], timeout=10).stdout:
    return False, (f"Bluetooth is on, but {address} isn't paired with this computer. The collector's README "
                   "has the bluetoothctl steps.")
  return True, f"Bluetooth is on, and {address} is paired."



# ── Remembered state, and the run's log ───────────────────────────────────────

def state_file() -> Path:
  return STATE_DIR / "state.json"


def load_state() -> dict:
  """What's remembered: where each project was installed. Only values of the shape this script writes
  are kept, so a damaged or hand-edited file is at worst forgotten."""
  try:
    state = json.loads(state_file().read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return {}
  layout = state.get("layout") if isinstance(state, dict) else None
  if not isinstance(layout, dict):
    return {}
  return {"layout": {key: path for key, path in layout.items() if key in PROJECTS and isinstance(path, str)}}


def save_state(state: dict, **changes) -> bool:
  """Remember these. False when the file couldn't be written: remembering is a convenience, so a run
  never fails over it."""
  state.update(changes)
  try:
    atomic_write(state_file(), json.dumps(state, indent=2) + "\n")
  except OSError:
    return False
  return True


def logs_folder() -> Path:
  return STATE_DIR / "logs"


def start_log(argv: list[str]) -> None:
  """This run's log: every line shown, every question and its answer, every command run and how it
  ended. The oldest logs are deleted to keep them all under LOGS_SPACE. One that can't be written
  never stops the run."""
  try:
    logs_folder().mkdir(parents=True, exist_ok=True)
    prune_logs(LOGS_SPACE // 5 * 4)
    path = logs_folder() / f"{datetime.now().strftime('%Y-%m-%d %H.%M.%S')}.log"  # local time: a name people read
    handler = logging.FileHandler(path, encoding="utf-8")
  except OSError:
    return
  handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
  stop_log()
  LOG.handlers[:] = [handler]
  LOG.setLevel(logging.DEBUG)
  RUN.log = path
  LOG.info("mesh_setup %s · %s · Python %s · %s · started %s", VERSION, " ".join(argv) or "no options",
           platform.python_version(), platform.platform(), datetime.now(UTC).isoformat(timespec="seconds"))


def stop_log() -> None:
  for handler in LOG.handlers:
    handler.close()
  LOG.handlers[:] = [logging.NullHandler()]
  RUN.log = None


def prune_logs(room: int) -> None:
  """Delete the oldest logs until the rest take `room` bytes at most. Their names are dated."""
  total = 0
  with suppress(OSError):
    for log in sorted(logs_folder().glob("*.log"), reverse=True):
      with suppress(OSError):
        total += log.stat().st_size
        if total > room:
          log.unlink()



# ── What's installed ──────────────────────────────────────────────────────────

# An earlier version of this script wrote this into a project whose mesh-link wasn't beside it. uv
# refuses `[sources]` in a uv.toml, so every uv sync in that project fails until it's gone.
OLD_OVERRIDE_MARK = "# Written by mesh_setup.py"


@dataclass
class Checkout:
  project: Project
  path: Path
  status: str = "missing"           # missing | empty (a folder with nothing in it) | here | other
  note: str = ""                    # for "other": what's there instead
  synced: bool = False              # its packages are installed (.venv)
  has_link: bool = False            # mesh-link is installed in its .venv: the transmit extra
  config: dict | None = None        # its config.json; {} when it has none yet, None when it can't be read
  config_problem: str = ""
  old_override: Path | None = None

  @property
  def here(self) -> bool:
    return self.status == "here"

  @property
  def free(self) -> bool:
    """Nothing in the way of cloning it here."""
    return self.status in ("missing", "empty")

  @property
  def config_path(self) -> Path:
    return self.path / self.project.package / "config.json"


def pyproject_name(path: Path) -> str | None:
  try:
    return tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
  except (OSError, ValueError, KeyError, TypeError):
    return None


def is_checkout(path: Path, key: str) -> bool:
  name = pyproject_name(path)
  return name is not None and name.lower() == PROJECTS[key].name.lower()


def read_config(path: Path) -> tuple[dict | None, str]:
  try:
    data = json.loads(path.read_text(encoding="utf-8"))
  except FileNotFoundError:
    return {}, ""
  except OSError as error:
    return None, error.strerror or str(error)
  except ValueError as error:
    return None, str(error)
  if not isinstance(data, dict):
    return None, "it isn't a JSON object"
  return data, ""


def look_at(project: Project, path: Path) -> Checkout:
  """What's at `path`, from `project`'s point of view."""
  checkout = Checkout(project, path)
  try:
    if not path.exists():
      return checkout
    if path.is_dir() and not any(path.iterdir()):
      checkout.status = "empty"
      return checkout
  except OSError as error:
    checkout.status, checkout.note = "other", f"unreadable ({error.strerror})"
    return checkout
  name = pyproject_name(path)
  if name is None or name.lower() != project.name.lower():
    checkout.status = "other"
    checkout.note = (f"a {name} checkout" if name else "a file" if path.is_file()
                     else "a folder with other things in it")
    return checkout
  checkout.status = "here"
  checkout.synced = (path / ".venv" / "bin" / "python").exists()
  checkout.has_link = any(path.glob(".venv/lib/python*/site-packages/mesh_link"))
  if project.package:
    checkout.config, checkout.config_problem = read_config(checkout.config_path)
  override = path / "uv.toml"
  with suppress(OSError):
    if override.is_file() and override.read_text(encoding="utf-8").startswith(OLD_OVERRIDE_MARK):
      checkout.old_override = override
  return checkout


@dataclass
class Suite:
  """The four checkouts as they are on disk: where each is, or where it would go."""
  checkouts: dict[str, Checkout]
  home: Path    # the folder the collector, the console and mesh-link share

  def __getitem__(self, key: str) -> Checkout:
    return self.checkouts[key]

  @property
  def installed(self) -> bool:
    return self["collector"].here

  @property
  def untouched(self) -> bool:
    """A collector cloned and never set up: no packages, no config, no guide. Set up starts from it."""
    collector = self["collector"]
    return collector.here and not collector.synced and collector.config == {} and not self.guide_dir().exists()

  @property
  def transmit(self) -> bool:
    return self["collector"].has_link

  def here(self) -> set[str]:
    return {key for key, checkout in self.checkouts.items() if checkout.here}

  def guide_dir(self) -> Path:
    return self["collector"].path / "scripts" / "deploy-guide"

  def deploy_answers(self) -> dict | None:
    """What the deploy guide was rendered from, or None when there's no guide."""
    data, _ = read_config(self.guide_dir() / "answers.json")
    if not data:
      return None
    kinds = {"system_user": str, "system_group": str, "domain_name": str, "behind_cloudflare": bool}
    return {key: value for key, value in data.items() if isinstance(value, kinds.get(key, type(None)))}


def default_home() -> Path:
  """Where a fresh install goes unless another folder is typed: here, unless here is the home folder."""
  with suppress(OSError):
    here = Path.cwd()
    return HOME / "MeshSuite" if here == HOME else here
  return HOME / "MeshSuite"


def link_spot(consumer: Path) -> Path:
  """Where a consumer's pyproject.toml looks for mesh-link."""
  return consumer.parent / "mesh-link"


def suite_at(home: Path, layout: dict, collector: Path | None = None) -> Suite:
  """The suite with its default folder at `home`. Each project is in its own folder there unless it
  was put somewhere else, which is remembered; mesh-link is wherever the collector's link to it points."""
  checkouts = {}
  for key, project in PROJECTS.items():
    if key == "collector" and collector:
      path = collector
    elif key == "mesh-link" and collector and link_spot(collector).is_symlink():
      path = Path(os.path.realpath(link_spot(collector)))
    else:
      path = home / project.name
    remembered = layout.get(key)
    if remembered and not is_checkout(path, key) and is_checkout(Path(remembered), key):
      path = Path(remembered)
    checkouts[key] = look_at(project, path)
  return Suite(checkouts, home)


def find_suite(state: dict) -> Suite:
  """The install this run works on: the collector checkout this script is in, the one here, or the
  one set up last; with none, where a new one would go."""
  layout = state.get("layout", {})
  candidates = [Path(__file__).resolve().parent.parent]
  with suppress(OSError):
    candidates += [Path.cwd(), Path.cwd() / "mesh-collector"]
  if layout.get("collector"):
    candidates.append(Path(layout["collector"]))
  collector = next((path for path in candidates if is_checkout(path, "collector")), None)
  if collector:
    return suite_at(collector.parent, layout, collector)
  return suite_at(default_home(), layout)


def unfinished(suite: Suite) -> list[str]:
  """What an earlier run left undone, or what's gone missing since: the menu's Finish setting up."""
  todo = []
  if not suite["mesh-link"].here:
    todo.append("mesh-link isn't installed, and the collector can't install its packages without it")
  for key in CONSUMERS:
    if suite[key].here and suite["mesh-link"].here and not is_checkout(link_spot(suite[key].path), "mesh-link"):
      todo.append(f"{PROJECTS[key].name} can't find mesh-link at {tilde(link_spot(suite[key].path))}")
  for key in ("collector", *READERS):
    checkout, name = suite[key], PROJECTS[key].name
    if not checkout.here:
      continue
    if checkout.old_override:
      todo.append(f"{name} has an old uv.toml that uv can't read")
    if not checkout.synced:
      todo.append(f"{name}'s packages aren't installed")
    elif PROJECTS[key].extra and suite.transmit and not checkout.has_link:
      todo.append(f"{name} hasn't got the transmit extra the collector has")
    if checkout.config == {}:
      todo.append(f"{name} has no config.json yet")
    elif checkout.config is None:
      todo.append(f"{name}'s config.json can't be read")
  return todo


def fit_path(path, room: int) -> str:
  """A path in `room` columns, cut from the left: the end of a path is the part that names it."""
  text = tilde(path)
  return text if len(text) <= room else "…" + text[-(room - 1):]


def show_suite(suite: Suite, title: str = "Installed") -> None:
  rows = []
  room = max(16, console.width - 46)
  for key in ("collector", *READERS):
    checkout, project = suite[key], PROJECTS[key]
    label = f"{project.title} ({project.name})"
    if checkout.here:
      problems = ([] if checkout.synced else ["packages not installed"]) + \
                 (["config.json unreadable"] if checkout.config is None else [])
      rows.append(Text.assemble(("✓ " if not problems else "▲ ", "ok" if not problems else "warn"),
                                label.ljust(30), (fit_path(checkout.path, room), "hint"),
                                ("  " + ", ".join(problems), "warn") if problems else ""))
    elif checkout.status == "other":
      rows.append(Text.assemble(("▲ ", "warn"), label.ljust(30),
                                (f"{fit_path(checkout.path, room)} is {checkout.note}", "warn")))
    else:
      rows.append(Text.assemble(("· ", "hint"), (label.ljust(30), "hint"), ("not installed", "hint")))
  if suite.installed:
    answers = answers_from(suite)
    rows.append(Text.assemble(("  ", ""), ("Radio link".ljust(30), "hint"),
                              link_summary(answers) if suite["collector"].config else ("not set up yet", "warn")))
    rows.append(Text.assemble(("  ", ""), ("Transmit".ljust(30), "hint"), transmit_summary(suite, answers)))
  boxed(rows, title=title)
  say()



# ── Answers ───────────────────────────────────────────────────────────────────
# The interview's answers live in one flat dict. Each comes from the config.json it ends up in, when
# there is one, so a second run starts from what's there.

DEFAULT_ANSWERS: dict[str, Any] = {
  "connection_mode": "serial",
  "serial_port": "/dev/ttyACM0",
  "tcp_host": "localhost",
  "tcp_port": 4403,
  "ble_address": "",
  "db_path": "data/db.sqlite",
  "primary_channel": 0,
  "additional_channels": [],
  "archive_dms": False,
  "max_messages": 1000,
  "max_direct_messages": 1000,
  "node_prune_days": 14,
  "enable_tx": False,
  "serve_dms": False,
  "console_show_dms": False,
  "enable_send": False,
}

# config.json key: (project, answer key)
CONFIG_ANSWERS = {
  "CONNECTION_MODE": ("collector", "connection_mode"),
  "SERIAL_PORT": ("collector", "serial_port"),
  "TCP_HOST": ("collector", "tcp_host"),
  "TCP_PORT": ("collector", "tcp_port"),
  "BLE_ADDRESS": ("collector", "ble_address"),
  "DB_PATH": ("collector", "db_path"),
  "PRIMARY_CHANNEL": ("collector", "primary_channel"),
  "LOG_CHANNEL_IDS": ("collector", "additional_channels"),
  "STORE_DIRECT_MESSAGES": ("collector", "archive_dms"),
  "MAX_MESSAGES": ("collector", "max_messages"),
  "MAX_DIRECT_MESSAGES": ("collector", "max_direct_messages"),
  "NODE_PRUNE_DAYS": ("collector", "node_prune_days"),
  "ENABLE_TX": ("collector", "enable_tx"),
  "SERVE_DIRECT_MESSAGES": ("rxonly", "serve_dms"),
  "SHOW_DIRECT_MESSAGES": ("console", "console_show_dms"),
  "ENABLE_SEND": ("console", "enable_send"),
}

CONNECTION_MODES = ("serial", "tcp", "ble")


def same_kind(value, default) -> bool:
  """Whether a value from a config file is the kind this setting takes. True is an int to Python, so
  bools and numbers are told apart by type."""
  if isinstance(default, list):
    return isinstance(value, list) and all(type(item) is int for item in value)
  return type(value) is type(default)


def answers_from(suite: Suite) -> dict:
  """The defaults, then whatever the configs on disk say. A value of the wrong kind (a hand edit) is
  left out, so the default stands in for it."""
  answers = dict(DEFAULT_ANSWERS)
  for config_key, (key, answer_key) in CONFIG_ANSWERS.items():
    config = suite[key].config or {}
    if config_key in config and same_kind(config[config_key], DEFAULT_ANSWERS[answer_key]):
      answers[answer_key] = config[config_key]
  if answers["connection_mode"] not in CONNECTION_MODES:
    answers["connection_mode"] = "serial"
  if not 1 <= answers["tcp_port"] <= 65535:
    answers["tcp_port"] = DEFAULT_ANSWERS["tcp_port"]
  collector = suite["collector"].path
  db_path = Path(os.path.expanduser(answers["db_path"]))
  if db_path.is_absolute() and db_path.is_relative_to(collector):
    answers["db_path"] = str(db_path.relative_to(collector))   # shown as it was likely typed
  answers.update(suite.deploy_answers() or {})
  return answers


def link_mode(answers: dict) -> str:
  return str(answers.get("connection_mode", "serial")).strip().lower()


def link_summary(answers: dict) -> str:
  mode = link_mode(answers)
  if mode == "tcp":
    return f"network · {host_port(answers['tcp_host'], answers['tcp_port'])}"
  if mode == "ble":
    return f"Bluetooth · {answers['ble_address'] or 'no address yet'}"
  return f"USB · {answers['serial_port']}"


def archive_summary(answers: dict) -> str:
  channels = [answers["primary_channel"], *answers["additional_channels"]]
  parts = [f"channel{'s' if len(channels) > 1 else ''} {', '.join(map(str, channels))}",
           "direct messages archived" if answers["archive_dms"] else "direct messages not archived",
           f"keeps {answers['max_messages']:,} messages",
           f"forgets nodes after {plural(answers['node_prune_days'], 'day')}"]
  return " · ".join(parts)


def dms_summary(shown: bool, answers: dict) -> str:
  if not answers["archive_dms"]:
    return "no direct messages archived"
  return "shows direct messages" if shown else "hides direct messages"


def transmit_summary(suite: Suite, answers: dict) -> str:
  if not suite.transmit:
    return "not installed"
  if not answers["enable_tx"]:
    return "installed, off"
  sends = suite["console"].here and answers["enable_send"]
  return "the collector transmits" + (" for the console" if sends else "")


def parse_host_port(raw: str, default_port: int = 4403) -> tuple[str, int] | None:
  """`host`, `host:port`, `[v6]:port` or a bare v6 address. None when it isn't one of those."""
  text = raw.strip()
  if match := re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::(\d+))?", text):
    host, port = match.group(1), match.group(2)
  elif text.count(":") == 1:
    host, port = text.split(":")
  elif text.count(":") > 1:
    host, port = text, None
  else:
    host, port = text, None
  if not host or not re.fullmatch(r"[A-Za-z0-9.:_-]+", host):
    return None
  if ":" not in host and not all(0 < len(label) <= 63 for label in host.rstrip(".").split(".")):
    return None   # an empty or overlong label, which socket can't even encode
  number = whole_number(port) if port is not None else default_port
  if number is None or not 1 <= number <= 65535:
    return None
  return host, number


def host_port(host: str, port: int) -> str:
  return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def clean_domain(raw: str) -> str:
  """A domain as people paste it: a scheme, a path or a trailing dot dropped."""
  text = re.sub(r"^[a-z]+://", "", raw.strip(), flags=re.IGNORECASE)
  return text.split("/")[0].rstrip(".").lower()


def domain_problem(raw: str) -> str | None:
  name = clean_domain(raw)
  label = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
  if not re.fullmatch(rf"{label}(\.{label})+", name):
    return "Just the name, like mesh.example.com."
  return None


def channel_list(raw: str) -> list[int] | None:
  """"1, 3" as [1, 3]: channel indexes 0–7, each once. None when that isn't what it says."""
  if not raw.strip() or raw.strip().lower() in ("none", "-"):
    return []
  found = []
  for part in re.split(r"[,\s]+", raw.strip()):
    if not part:
      continue
    number = whole_number(part)
    if number is None or not 0 <= number <= 7:
      return None
    if number not in found:
      found.append(number)
  return found



# ── Configs ───────────────────────────────────────────────────────────────────
#
# Write rule, the same for all three:
#   - A value that differs from the shipped default is written; one that matches is left out, so the
#     checkout's own default keeps applying.
#   - Computed values (DB_PATH, and CONTROL_SOCKET_PATH for a deployed transmitter) are always written.
#   - Keys this pass didn't ask about are kept as they are, so hand-set ones survive a re-run.
#
# Each builder returns the values to write and the keys this pass decides. A key it decides but leaves
# out is removed from the file, so answering No to something that was Yes takes effect.

COLLECTOR_DEFAULTS = {
  "CONNECTION_MODE": "serial",
  "SERIAL_PORT": "/dev/ttyACM0",
  "TCP_HOST": "localhost",
  "TCP_PORT": 4403,
  "PRIMARY_CHANNEL": 0,
  "LOG_CHANNEL_IDS": [],
  "STORE_DIRECT_MESSAGES": False,
  "MAX_MESSAGES": 1000,
  "MAX_DIRECT_MESSAGES": 1000,
  "NODE_PRUNE_DAYS": 14,
  "ENABLE_TX": False,
  "CONTROL_SOCKET_PATH": "",
}
RXONLY_DEFAULTS = {"SERVE_DIRECT_MESSAGES": False}
CONSOLE_DEFAULTS = {"SHOW_DIRECT_MESSAGES": False, "ENABLE_SEND": False, "CONTROL_SOCKET_PATH": ""}

TRANSPORT_KEYS = ("SERIAL_PORT", "TCP_HOST", "TCP_PORT", "BLE_ADDRESS")


def strip_defaults(values: dict, defaults: dict) -> dict:
  """Leave out what matches the shipped default. Compared as JSON, since True == 1 to Python."""
  return {key: value for key, value in values.items()
          if key not in defaults or json.dumps(value) != json.dumps(defaults[key])}


def absolute_db_path(answers: dict) -> str:
  """The archive's path, absolute, so the readers find it wherever they run from."""
  collector = answers["_layout"]["collector"]
  return str((Path(collector) / os.path.expanduser(answers["db_path"])).resolve())


def control_socket(answers: dict, sending: bool) -> str | None:
  """CONTROL_SOCKET_PATH, when this pass decides it: a deployed install's transmitter and sender meet
  in /run (see DEPLOYED_SOCKET). An install that isn't deployed doesn't decide it, so a path set by
  hand stays, and an unset one leaves both ends on mesh-link's own default, where they agree."""
  if not answers.get("_deploying"):
    return None
  return DEPLOYED_SOCKET if sending else ""


def collector_config(answers: dict) -> tuple[dict, set[str]]:
  scope = answers["_scope"]
  values: dict[str, Any] = {}
  if "link" in scope:
    # Only the active mode's settings are written. Carrying the other two modes' keys would put a
    # TCP_HOST nobody chose into a serial install's config.json, where the next reader of that file has
    # to work out whether it means anything.
    mode = link_mode(answers)
    values["CONNECTION_MODE"] = mode
    if mode == "tcp":
      values["TCP_HOST"], values["TCP_PORT"] = answers["tcp_host"], answers["tcp_port"]
    elif mode == "ble":
      # Written even though it has no usable default: ble mode without it does not start.
      values["BLE_ADDRESS"] = answers["ble_address"]
    else:
      values["SERIAL_PORT"] = answers["serial_port"]
  if "archive" in scope:
    values.update(
      DB_PATH=absolute_db_path(answers),
      PRIMARY_CHANNEL=answers["primary_channel"],
      LOG_CHANNEL_IDS=[c for c in answers["additional_channels"] if c != answers["primary_channel"]],
      STORE_DIRECT_MESSAGES=bool(answers["archive_dms"]),
      MAX_MESSAGES=answers["max_messages"],
      MAX_DIRECT_MESSAGES=answers["max_direct_messages"],
      NODE_PRUNE_DAYS=answers["node_prune_days"],
    )
  if "transmit" in scope:
    values["ENABLE_TX"] = bool(answers["enable_tx"])
  if (path := control_socket(answers, bool(answers["enable_tx"]))) is not None:
    values["CONTROL_SOCKET_PATH"] = path
  decided = set(values) | (set(TRANSPORT_KEYS) if "link" in scope else set())
  return strip_defaults(values, COLLECTOR_DEFAULTS), decided


def rxonly_config(answers: dict) -> tuple[dict, set[str]]:
  values: dict[str, Any] = {"DB_PATH": absolute_db_path(answers)}
  if answers["_scope"] & {"rxonly", "archive"}:
    # Off whenever the archive keeps none: the ones archived before that are still in it.
    values["SERVE_DIRECT_MESSAGES"] = bool(answers["serve_dms"] and answers["archive_dms"])
  return strip_defaults(values, RXONLY_DEFAULTS), set(values)


def console_config(answers: dict) -> tuple[dict, set[str]]:
  scope = answers["_scope"]
  values: dict[str, Any] = {"DB_PATH": absolute_db_path(answers)}
  if scope & {"console", "archive"}:
    values["SHOW_DIRECT_MESSAGES"] = bool(answers["console_show_dms"] and answers["archive_dms"])
  sending = bool(answers["enable_send"] and answers["enable_tx"])
  if "transmit" in scope:
    values["ENABLE_SEND"] = sending
  if (path := control_socket(answers, sending)) is not None:
    values["CONTROL_SOCKET_PATH"] = path
  return strip_defaults(values, CONSOLE_DEFAULTS), set(values)


CONFIG_BUILDERS = {"collector": collector_config, "rxonly": rxonly_config, "console": console_config}

# The question groups whose answers can change each project's config.json.
TOUCHES = {
  "collector": {"link", "archive", "transmit", "deploy"},
  "rxonly": {"archive", "rxonly"},
  "console": {"archive", "console", "transmit", "deploy"},
}


def merged(before: dict, written: dict, decided: set[str]) -> dict:
  """The file as it'll be: what this pass decided, and everything else as it was."""
  return {key: value for key, value in before.items() if key not in decided} | written



# ── Deploy templates ──────────────────────────────────────────────────────────
# Template substitution on the checkouts' shipped .example files. Each renderer checks the template
# still has what it replaces, and that nothing it should have replaced survived.

COLLECTOR_UNIT_MARKS = {"YOURUSERNAME", "YOURGROUP", "/path/to/mesh-collector", "After=network.target"}
WWW_UNIT_MARKS = {"YOURUSERNAME", "/path/to/RxOnly"}
NGINX_MARKS = {"rxonly.your-domain.com"}

# Lines in the collector unit that turn on its runtime directory, where a deployed socket lives.
TX_RUNTIME_LINES = ("# RuntimeDirectory=mesh-collector", "# RuntimeDirectoryMode=0700")
CLOUDFLARE_LINE = "#include cloudflare;"
PLACEHOLDERS = ("YOURUSERNAME", "YOURGROUP", "rxonly.your-domain.com", "/path/to/")


def check_marks(template: str, marks: set[str], name: str) -> None:
  missing = sorted(mark for mark in marks if mark not in template)
  if missing:
    raise TemplateDrift(f"The {name} template no longer has {', '.join(missing)}, so this copy of "
                        "mesh_setup.py is out of step with it. Update mesh-collector (git pull), then try again.")


def check_filled(text: str, name: str) -> None:
  # Comment lines can mention a placeholder in passing; only a live line still holding one is wrong.
  live = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
  if any(mark in line for line in live for mark in PLACEHOLDERS):
    raise TemplateDrift(f"Something in the {name} template wasn't filled in; it has changed since this "
                        "script was written. Update mesh-collector (git pull), then try again.")


def local_daemon(host: str) -> bool:
  return host in ("localhost", "127.0.0.1", "::1") or host == socket.gethostname()


def render_collector_unit(template: str, answers: dict) -> str:
  check_marks(template, COLLECTOR_UNIT_MARKS, "mesh-collector.service")
  text = (template.replace("YOURUSERNAME", answers["system_user"])
          .replace("YOURGROUP", answers["system_group"])
          .replace("/path/to/mesh-collector", str(answers["_layout"]["collector"])))
  # The two lines the unit's own comment asks for, for the modes that need one.
  mode = link_mode(answers)
  if mode == "tcp" and local_daemon(answers["tcp_host"]):
    text = text.replace("After=network.target", "After=network.target\nAfter=meshtasticd.service", 1)
  elif mode == "ble":
    text = text.replace("After=network.target", "After=network.target\nAfter=bluetooth.service", 1)
  if answers["enable_tx"]:
    for line in TX_RUNTIME_LINES:
      if line not in text:
        raise TemplateDrift(f"The mesh-collector.service template no longer has `{line}`. Update "
                            "mesh-collector (git pull), then try again.")
      text = text.replace(line, line.removeprefix("# "))   # the Environment= lines stay: config.json decides
  check_filled(text, "mesh-collector.service")
  return text


def render_www_unit(template: str, answers: dict) -> str:
  check_marks(template, WWW_UNIT_MARKS, "rxonly-www.service")
  text = template.replace("YOURUSERNAME", answers["system_user"]).replace(
    "/path/to/RxOnly", str(answers["_layout"]["rxonly"]))
  check_filled(text, "rxonly-www.service")
  return text


def render_nginx(template: str, answers: dict) -> str:
  check_marks(template, NGINX_MARKS | ({CLOUDFLARE_LINE} if answers["behind_cloudflare"] else set()), "nginx.conf")
  text = template.replace("rxonly.your-domain.com", answers["domain_name"])
  if answers["behind_cloudflare"]:
    text = text.replace(CLOUDFLARE_LINE, CLOUDFLARE_LINE.removeprefix("#"))
  check_filled(text, "nginx.conf")
  return text


def read_template(path: Path) -> str:
  try:
    return path.read_text(encoding="utf-8")
  except OSError as error:
    raise TemplateDrift(f"Can't read the template {tilde(path)}: {error.strerror or error}.") from error


def nginx_paths() -> tuple[Path, Path | None]:
  """Where a server block goes: Debian's sites-available, linked into sites-enabled, or conf.d."""
  if Path("/etc/nginx/sites-available").is_dir() or not Path("/etc/nginx/conf.d").is_dir():
    return Path("/etc/nginx/sites-available"), Path("/etc/nginx/sites-enabled")
  return Path("/etc/nginx/conf.d"), None


def deploy_keys(layout: dict) -> list[str]:
  return ["system_user", "system_group"] + (["domain_name", "behind_cloudflare"] if "rxonly" in layout else [])


def deploy_missing(answers: dict, layout: dict) -> list[str]:
  """The deploy answers rendering the guide needs and hasn't got: a hand-edited answers.json, say, or
  a dashboard added by a run that stopped before the guide."""
  return [key for key in deploy_keys(layout) if key not in answers or answers[key] == ""]


def deploy_record(answers: dict) -> dict:
  """What the guide was rendered from, kept beside it so it can be rendered again."""
  return {key: answers[key] for key in deploy_keys(answers["_layout"])}


def render_guide(answers: dict) -> dict[str, str]:
  """Every file of the deploy guide, by name."""
  layout = answers["_layout"]
  files = {"mesh-collector.service": render_collector_unit(
    read_template(layout["collector"] / "deploy" / "mesh-collector.service.example"), answers)}
  if "rxonly" in layout:
    templates = layout["rxonly"] / "deploy"
    files["rxonly-www.service"] = render_www_unit(read_template(templates / "rxonly-www.service.example"), answers)
    files["rxonly.nginx.conf"] = render_nginx(read_template(templates / "nginx.conf.example"), answers)
    files["gunicorn.conf.py"] = read_template(templates / "gunicorn.conf.py.example")   # no placeholders
  files["README.md"] = render_guide_readme(answers, nginx_paths())
  files["answers.json"] = json.dumps(deploy_record(answers), indent=2, sort_keys=True) + "\n"
  return files


def render_guide_readme(answers: dict, nginx: tuple[Path, Path | None]) -> str:
  """The deploy guide's README: the steps for this install, mentioning only what it chose."""
  layout = answers["_layout"]
  user, group_name, mode = answers["system_user"], answers["system_group"], link_mode(answers)
  has_rxonly, has_console = "rxonly" in layout, "console" in layout
  transmit, sending = bool(answers["enable_tx"]), has_console and bool(answers["enable_send"] and answers["enable_tx"])
  available, enabled = nginx
  domain = answers.get("domain_name", "")
  lines: list[str] = []
  add = lines.append

  def shell(*commands: str) -> None:
    add("")
    add("```sh")
    lines.extend(commands)
    add("```")
    add("")

  add("# MeshSuite deploy guide")
  add("")
  add("Rendered by `scripts/mesh_setup.py` for this machine. Everything here is generated: to change it, "
      "change the settings with the setup script and render the guide again, rather than editing these files.")
  add("")
  add("## What's here")
  add("")
  add(f"- `mesh-collector.service` goes in `{UNIT_DIR}/`.")
  if has_rxonly:
    add(f"- `rxonly-www.service` goes in `{UNIT_DIR}/`.")
    add(f"- `rxonly.nginx.conf` goes in `{available}/`" + (f", linked into `{enabled}/`." if enabled else "."))
    add(f"- `gunicorn.conf.py` is optional. To use it, copy it to `{layout['rxonly']}/` and switch the unit to "
        "`--config gunicorn.conf.py`, as the unit's own comment describes.")
  add("- `answers.json` is what this guide was rendered from. The setup script reads it to render the guide again.")
  add("")
  add("**Read every file before you install it.** These are the shipped templates with this install's "
      "values filled in, and the paths are this machine's.")
  add("")
  add("## Steps")
  add("")

  step = 1
  if mode == "tcp":
    add(f"{step}. **Check the daemon.** The collector reaches `meshtasticd` over TCP, at "
        f"`{answers['tcp_host']}:{answers['tcp_port']}`, so it needs no device permissions. Make sure the daemon is up:")
    shell("systemctl status meshtasticd")
  elif mode == "ble":
    add(f"{step}. **Check Bluetooth.** `{user}` has to be able to reach BlueZ. Debian 13 allows every user, "
        "so this should describe an adapter with `Powered: yes`:")
    shell(f"sudo -u {user} bluetoothctl show")
    add(f"   If it fails, add `{user}` to `bluetooth`, then log out and back in. `PowerState: off-blocked` "
        "is an rfkill block instead: `sudo rfkill unblock bluetooth`.")
    add("   Pair the node before the first run: the collector can't answer a PIN prompt. The collector's "
        "README has the bluetoothctl steps.")
    add("")
  else:
    add(f"{step}. **Check permissions.** `{user}` has to be able to open `{answers['serial_port']}`, which "
        "takes the `dialout` group:")
    shell(f"id -nG {user}")
    add("   If `dialout` isn't listed, add it, then log out and back in:")
    shell(f"sudo usermod -aG dialout {user}")
  step += 1

  add(f"{step}. **Install the units.**")
  units = ["mesh-collector.service"] + (["rxonly-www.service"] if has_rxonly else [])
  shell(*(f"sudo cp {unit} {UNIT_DIR}/" for unit in units), "sudo systemctl daemon-reload")
  step += 1

  add(f"{step}. **Start the collector.** It has to run once before either reader starts: the readers open the "
      "archive read-only, and the file doesn't exist until the collector makes it.")
  shell("sudo systemctl enable --now mesh-collector", "journalctl -u mesh-collector -f")
  step += 1

  if has_rxonly:
    add(f"{step}. **Start the dashboard.**")
    shell("sudo systemctl enable --now rxonly-www")
    step += 1

    add(f"{step}. **Get a certificate before turning the site on.** The server block points at "
        f"`/etc/letsencrypt/live/{domain}/`, which doesn't exist until certbot makes it, and nginx won't start "
        "with a certificate it can't find. With the site still off, nginx's default page answers certbot's check:")
    shell(f"sudo certbot certonly --nginx -d {domain}")
    step += 1

    if answers.get("behind_cloudflare"):
      add(f"{step}. **Fetch Cloudflare's addresses.** The server block now includes `/etc/nginx/cloudflare`, "
          "which this script writes. Run it once now, then from cron (RxOnly's `deploy/README.md` explains why):")
      shell(f"sudo {layout['rxonly']}/deploy/cloudflare-sync-ips.sh")
      step += 1

    add(f"{step}. **Turn the site on.**")
    commands = [f"sudo cp rxonly.nginx.conf {available}/"]
    if enabled:
      commands.append(f"sudo ln -s {available}/rxonly.nginx.conf {enabled}/")
    shell(*commands, "sudo nginx -t", "sudo systemctl reload nginx")
    add(f"   Then open https://{domain}/.")
    add("")
    step += 1

  if has_console:
    add(f"{step}. **Open the console**, as `{user}`:")
    shell(f"cd {layout['console']} && uv run scripts/run_console.py")
    add("   Its log viewer reads the collector's journal, which takes `systemd-journal` or `adm`. If it shows "
        "nothing, check with `id -nG` and add one: `sudo usermod -aG systemd-journal " + user + "`.")
    add("")
    step += 1

  if transmit:
    add("## Transmit")
    add("")
    add(f"The collector listens on `{DEPLOYED_SOCKET}`, made by the unit's `RuntimeDirectory=`. "
        f"The socket is created mode 0600 and owned by `{user}`, and **its permissions are the whole "
        "authorization model: whoever can write to it can transmit on your radio.**")
    if sending:
      add(f"The console's config points at the same path, so run the console as `{user}`.")
    add("")

  add("## Keep in mind")
  add("")
  add("A log captured with `TIDY_LOGS=false` holds the radio's private key and channel keys. Treat any "
      "such log as a secret.")
  add("")
  add("## Undo")
  add("")
  add("To remove what this guide had you install:")
  undo = ["sudo systemctl disable --now mesh-collector"]
  if has_rxonly:
    undo += ["sudo systemctl disable --now rxonly-www"]
  undo += [f"sudo rm {UNIT_DIR}/{unit}" for unit in units]
  if has_rxonly:
    undo += ([f"sudo rm {enabled}/rxonly.nginx.conf"] if enabled else []) + [f"sudo rm {available}/rxonly.nginx.conf",
                                                                            "sudo systemctl reload nginx"]
  shell(*undo, "sudo systemctl daemon-reload")
  return "\n".join(lines).rstrip() + "\n"



# ── The plan ──────────────────────────────────────────────────────────────────
# Every task asks first and changes nothing until "Go ahead?". What it would change is worked out as a
# Plan, shown in full, and carried out step by step; each step is safe to run again, so a run that
# stops partway is finished by running setup again.

@dataclass
class ConfigChange:
  checkout: Checkout
  before: dict
  after: dict
  unreadable: bool = False      # the file there now couldn't be read, so it's replaced (and backed up)

  def rows(self) -> list[tuple[str, str, str]]:
    """(mark, key, what happens to it), for each key that changes."""
    rows = []
    for key in sorted(self.before.keys() | self.after.keys()):
      old, new = self.before.get(key, MISSING), self.after.get(key, MISSING)
      if old is not MISSING and new is not MISSING and json.dumps(old) == json.dumps(new):
        continue
      if old is MISSING:
        rows.append(("+", key, shown(new)))
      elif new is MISSING:
        rows.append(("−", key, f"was {shown(old)}; back to the default"))
      else:
        rows.append(("✎", key, f"{shown(old)} → {shown(new)}"))
    return rows


def shown(value) -> str:
  return json.dumps(value, ensure_ascii=False)


@dataclass
class Plan:
  clones: list[Checkout] = field(default_factory=list)
  links: list[tuple[Path, Path, str]] = field(default_factory=list)   # (link, mesh-link, the consumer's name)
  removals: list[Path] = field(default_factory=list)       # an earlier setup's uv.toml
  syncs: list[tuple[Checkout, str]] = field(default_factory=list)  # (checkout, extra)
  configs: list[ConfigChange] = field(default_factory=list)
  guide: dict[str, str] | None = None     # the guide's files, when they change
  guide_later: bool = False               # rendered when it's carried out: from templates the clones bring
  guide_wants: list[str] = field(default_factory=list)   # deploy answers it needs and hasn't got

  def __bool__(self) -> bool:
    return bool(self.clones or self.links or self.removals or self.syncs or self.configs or self.guide
                or self.guide_later)


@dataclass
class Setup:
  """What one pass decides: what the install will hold, which questions it asks, and their answers."""
  suite: Suite
  answers: dict
  adding: set[str] = field(default_factory=set)    # projects this pass clones
  scope: set[str] = field(default_factory=set)     # question groups: link, archive, rxonly, console, transmit, deploy
  transmit: bool = False                           # the collector and console get mesh-link (their extras)
  deploying: bool = False                          # a deploy guide is, or will be, rendered
  places: dict[str, Path] = field(default_factory=dict)  # where a project being added goes, if not the default
  fresh: bool = False                              # a first install: what's picked is the whole of it
  adopted: Path | None = None                      # the untouched collector clone a first install starts from
  confirmed: bool = False                          # "Go ahead?" was answered

  @property
  def selections(self) -> set[str]:
    picked = set(self.adding) if self.fresh else self.suite.here() | self.adding
    return picked | {"mesh-link"} if "collector" in picked else picked   # the collector can't install without it

  def layout(self) -> dict[str, Path]:
    places = {}
    for key in ORDER:
      if key in self.selections:
        checkout = self.suite[key]
        if key == "collector" and self.adopted:
          places[key] = self.adopted
        elif key in self.places:
          places[key] = self.places[key]
        elif checkout.here and not self.fresh:
          places[key] = checkout.path
        else:
          places[key] = self.suite.home / PROJECTS[key].name
    return places

  def guide_dir(self) -> Path:
    return self.layout()["collector"] / "scripts" / "deploy-guide"


def make_plan(setup: Setup) -> Plan:
  suite, answers = setup.suite, setup.answers
  layout = setup.layout()
  answers.update(_layout=layout, _scope=set(setup.scope), _deploying=setup.deploying)
  plan = Plan()
  # What's at each chosen place now, which for a project already installed is its checkout.
  there = {key: suite[key] if suite[key].here and suite[key].path == place else look_at(PROJECTS[key], place)
           for key, place in layout.items()}

  for key in ORDER:
    if key in there and not there[key].here:
      plan.clones.append(there[key])
  cloning = {checkout.project.key for checkout in plan.clones}

  spots: dict[Path, list[str]] = {}   # one link serves both when they share a folder
  for key in CONSUMERS:
    if key in setup.selections:
      spot = link_spot(layout[key])
      if os.path.realpath(spot) != os.path.realpath(layout["mesh-link"]):
        spots.setdefault(spot, []).append(PROJECTS[key].name)
  plan.links = [(spot, layout["mesh-link"], " and ".join(names)) for spot, names in spots.items()]
  linking = {name for names in spots.values() for name in names}

  for key in ("collector", *READERS):
    if key not in there:
      continue
    checkout = there[key]
    extra = PROJECTS[key].extra if setup.transmit else ""
    if checkout.old_override:
      plan.removals.append(checkout.old_override)
    if (key in cloning or not checkout.synced or checkout.old_override or PROJECTS[key].name in linking
        or (extra and not checkout.has_link)):
      plan.syncs.append((checkout, extra))

  for key, build in CONFIG_BUILDERS.items():
    if key not in there:
      continue
    checkout = there[key]
    if not (key in setup.adding or TOUCHES[key] & setup.scope or checkout.config == {}):
      continue
    unreadable = checkout.here and checkout.config is None
    written, decided = build(answers)
    before = checkout.config or {}
    after = merged(before, written, decided)
    if unreadable or after != before or not checkout.config_path.exists():
      plan.configs.append(ConfigChange(checkout, before, after, unreadable=unreadable))

  if setup.deploying and ("deploy" in setup.scope or suite.deploy_answers() is not None):
    plan.guide_wants = deploy_missing(answers, layout)
  if setup.deploying and not plan.guide_wants and ("deploy" in setup.scope or suite.deploy_answers() is not None):
    try:
      if cloning & {"collector", "rxonly"}:
        raise TemplateDrift("the templates come with the clones")
      files = render_guide(answers)
    except TemplateDrift:
      plan.guide_later = True   # rendered when carried out, where a template that's wrong says so
    else:
      if files != existing_guide(setup.guide_dir()):
        plan.guide = files
  return plan


def existing_guide(folder: Path) -> dict[str, str]:
  files = {}
  with suppress(OSError):
    for path in folder.iterdir():
      if path.is_file():
        with suppress(OSError, UnicodeDecodeError):
          files[path.name] = path.read_text(encoding="utf-8")
  return files


def show_plan(plan: Plan, setup: Setup) -> None:
  say("[strong]Here's the plan[/]")
  for checkout in plan.clones:
    say(f"[accent]↓[/] Clone {checkout.project.name} into {esc(tilde(checkout.path))}")
  for spot, target, name in plan.links:
    looks = "look" if " and " in name else "looks"
    say(f"[accent]→[/] Link {esc(tilde(spot))} to {esc(tilde(target))}  [hint]{name} {looks} for mesh-link there[/]")
  for path in plan.removals:
    say(f"[bad]−[/] Remove {esc(tilde(path))}  [hint]an earlier setup's file, which uv can't read[/]")
  for checkout, extra in plan.syncs:
    command = "uv sync --locked" + (f" --extra {extra}" if extra else "")
    say(f"[accent]↻[/] Install {checkout.project.name}'s packages  [hint]{command}[/]")
  for change in plan.configs:
    path = change.checkout.config_path
    say(f"[accent]✎[/] {'Write' if not path.exists() else 'Update'} {esc(tilde(path))}"
        + ("  [warn]can't be read now, so it's replaced[/]" if change.unreadable else ""))
    for mark, key, what in change.rows():
      style = {"+": "ok", "−": "bad"}.get(mark, "accent")
      say(f"    [{style}]{mark}[/] {key}  [hint]{esc(what)}[/]")
  if plan.guide or plan.guide_later:
    say(f"[accent]+[/] Render the deploy guide in {esc(tilde(setup.guide_dir()))}")
  if plan.guide_wants:
    say("[warn]▲[/] The deploy guide isn't rendered again: it needs an answer it hasn't got "
        f"([hint]{', '.join(plan.guide_wants)}[/]). Deploy guide in the menu asks for it.")
  if plan.removals or any(change.checkout.config_path.exists() for change in plan.configs) or \
      ((plan.guide or plan.guide_later) and setup.guide_dir().exists()):
    say(f"[hint]What it replaces is backed up first, in {esc(tilde(STATE_DIR / 'backups'))}.[/]")
  say()


class Backups:
  """This run's backup folder, made the first time something is backed up."""

  def __init__(self):
    self.folder = STATE_DIR / "backups" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    self.used = False

  def keep(self, path: Path, name: str) -> None:
    target = self.folder / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
      shutil.copytree(path, target, dirs_exist_ok=True)
    else:
      shutil.copy2(path, target)
    self.used = True


def git_trouble(result: subprocess.CompletedProcess) -> str:
  said = (result.stderr or "").lower()
  if result.returncode == 124:
    return f"it took longer than {CLONE_TIMEOUT // 60} minutes. Check the connection, then try again"
  if result.returncode == 127:
    return f"git isn't installed: {install_hint('git')}"
  if "could not resolve host" in said or "unable to access" in said or "could not connect" in said:
    return "github.com can't be reached. Check the internet connection, then try again"
  if "not found" in said:
    return "GitHub has no such repository"
  return last_words(result)


def clone(checkout: Checkout) -> str:
  """Cloned beside its place, then moved in: a clone cut short never looks like a checkout."""
  project, dest = checkout.project, checkout.path
  partial = dest.with_name(f".{dest.name}.partial")
  shutil.rmtree(partial, ignore_errors=True)   # what a stopped run left
  try:
    dest.parent.mkdir(parents=True, exist_ok=True)
  except OSError as error:
    raise StepFailed(f"Can't make {tilde(dest.parent)}: {error.strerror}.") from error
  result = run(["git", "clone", "--quiet", project.url, str(partial)], timeout=CLONE_TIMEOUT)
  if result.returncode != 0:
    shutil.rmtree(partial, ignore_errors=True)
    raise StepFailed(f"Couldn't clone {project.name}: {git_trouble(result)}.")
  try:
    if dest.is_dir():
      dest.rmdir()   # empty when planned; if something's arrived since, this refuses
    partial.rename(dest)
  except OSError as error:
    shutil.rmtree(partial, ignore_errors=True)
    raise StepFailed(f"Couldn't put {project.name} in {tilde(dest)}: {error.strerror}.") from error
  return f"Cloned {project.name} into {tilde(dest)}"


def stale_lock(result: subprocess.CompletedProcess) -> bool:
  said = (result.stderr or "").lower()
  return "lockfile" in said and "needs to be updated" in said


def sync(checkout: Checkout, extra: str) -> str:
  """--locked: install exactly what the checkout's uv.lock says, and never rewrite it, since it's tracked.
  A lock that's only behind its pyproject.toml (a version bump nobody relocked) is used as it is."""
  extras = [f"--extra={extra}"] if extra else []
  name, started = checkout.project.name, time.monotonic()
  result = run(["uv", "sync", "--locked", *extras], cwd=checkout.path, timeout=SYNC_TIMEOUT)
  behind = stale_lock(result)
  if behind:
    result = run(["uv", "sync", "--frozen", *extras], cwd=checkout.path, timeout=SYNC_TIMEOUT)
  if result.returncode == 124:
    raise StepFailed(f"Installing {name}'s packages took longer than {SYNC_TIMEOUT // 60} minutes. Check the "
                     "connection, then run setup again: it picks up where it stopped.")
  if result.returncode != 0:
    said = last_words(result)
    if "mesh-link" in said and "not found" in said.lower():
      said = f"it looks for mesh-link at {tilde(link_spot(checkout.path))}, and it isn't there"
    elif "network" in said.lower() or "connect" in said.lower() or "dns" in said.lower():
      said = "the packages couldn't be downloaded. Check the connection, then try again"
    raise StepFailed(f"Couldn't install {name}'s packages: {said}.")
  note = " · its uv.lock is behind its pyproject.toml, so the lock was used as it is" if behind else ""
  return (f"Installed {name}'s packages" + (f" with {extra}" if extra else "")
          + f" · {seconds(time.monotonic() - started)}{note}")


def write_config(change: ConfigChange, backups: Backups) -> str:
  path = change.checkout.config_path
  try:
    if path.exists():
      backups.keep(path, f"{change.checkout.project.name}/{change.checkout.project.package}/config.json")
    atomic_write(path, json.dumps(change.after, indent=2, sort_keys=True) + "\n")
  except OSError as error:
    raise StepFailed(f"Couldn't write {tilde(path)}: {error.strerror}.") from error
  count = len(change.rows())
  return f"Wrote {tilde(path)}" + (f" · {plural(count, 'setting')}" if count else "")


def link_mesh_link(spot: Path, target: Path, name: str) -> str:
  """A symlink where `name` looks for mesh-link. Only a symlink is ever replaced: a link holds nothing."""
  try:
    if spot.is_symlink():
      spot.unlink()
    elif spot.exists():
      raise StepFailed(f"{tilde(spot)} is in the way: {name} looks for mesh-link there. Move it aside, then "
                       "run setup again.")
    spot.parent.mkdir(parents=True, exist_ok=True)
    spot.symlink_to(target, target_is_directory=True)
  except OSError as error:
    raise StepFailed(f"Couldn't link {tilde(spot)} to {tilde(target)}: {error.strerror}.") from error
  return f"Linked {tilde(spot)} to {tilde(target)}"


def remove_override(path: Path, backups: Backups) -> str:
  try:
    backups.keep(path, f"{path.parent.name}/uv.toml")
    path.unlink()
  except OSError as error:
    raise StepFailed(f"Couldn't remove {tilde(path)}: {error.strerror}.") from error
  return f"Removed {tilde(path)}"


def write_guide(files: dict[str, str], folder: Path, backups: Backups) -> str:
  """Rendered beside the old guide, then swapped in, so a stop never leaves half of one."""
  fresh = folder.with_name(folder.name + ".new")
  try:
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir(parents=True)
    for name, text in files.items():
      (fresh / name).write_text(text, encoding="utf-8")
    if folder.exists():
      backups.keep(folder, "deploy-guide")
      shutil.rmtree(folder)
    fresh.rename(folder)
  except OSError as error:
    raise StepFailed(f"Couldn't write the deploy guide in {tilde(folder)}: {error.strerror}.") from error
  return f"Rendered the deploy guide in {tilde(folder)}"


def carry_out(plan: Plan, setup: Setup, state: dict) -> bool:
  """Every step of the plan, in order. On a failure the rest aren't started, and it says so."""
  backups = Backups()
  steps: list[tuple[str, Callable[[], str]]] = []
  for checkout in plan.clones:
    steps.append((f"Cloning {checkout.project.name}…", lambda c=checkout: clone(c)))
  for spot, target, name in plan.links:
    steps.append((f"Linking mesh-link for {name}…", lambda s=spot, t=target, n=name: link_mesh_link(s, t, n)))
  for path in plan.removals:
    steps.append((f"Removing {tilde(path)}…", lambda p=path: remove_override(p, backups)))
  for checkout, extra in plan.syncs:
    steps.append((f"Installing {checkout.project.name}'s packages…", lambda c=checkout, e=extra: sync(c, e)))
  for change in plan.configs:
    steps.append((f"Writing {change.checkout.project.package}/config.json…", lambda c=change: write_config(c, backups)))
  if plan.guide or plan.guide_later:
    steps.append(("Rendering the deploy guide…",
                  lambda: write_guide(plan.guide or render_guide(setup.answers), setup.guide_dir(), backups)))

  for number, (label, act) in enumerate(steps):
    RUN.steps = (number, len(steps))
    try:
      with busy(label):
        said = act()
    except StepFailed as error:
      fail(esc(str(error)))
      say(f"{number} of {plural(len(steps), 'step')} done. Once that's fixed, run setup again: what's done is "
          "skipped.")
      RUN.steps = None
      remember(setup, state)
      return False
    RUN.changed = True
    done(esc(said))
  RUN.steps = None
  if backups.used:
    say(f"[hint]Backups of what was replaced: {esc(tilde(backups.folder))}[/]")
  remember(setup, state)
  return True


def remember(setup: Setup, state: dict) -> None:
  layout = {key: str(path) for key, path in setup.layout().items() if is_checkout(path, key)}
  if layout:
    save_state(state, layout=layout)



# ── The questions ─────────────────────────────────────────────────────────────
# Each question is a Step: it asks, stores its answer, and returns BACK when Esc is pressed, which
# goes back to the question before it. A step whose `when` is false is skipped both ways.

@dataclass
class Step:
  ask: Callable[[Setup], Any]
  when: Callable[[Setup], bool] = lambda setup: True


def walk(steps: list[Step], setup: Setup) -> bool:
  """Ask each step in turn. False when the first is backed out of; the answers are then as they were."""
  before = dict(setup.answers)
  asked: list[int] = []
  index, returning = 0, False
  while index < len(steps):
    # A step gone back to was asked before, so it's asked again even if answering it is what turned
    # its `when` off (a deploy question asked only while its answer was missing).
    if returning or steps[index].when(setup):
      returning = False
      if steps[index].ask(setup) is BACK:
        if not asked:
          setup.answers.clear()
          setup.answers.update(before)
          return False
        index, returning = asked.pop(), True
        continue
      asked.append(index)
    index += 1
  return True


def part(name: str) -> None:
  RUN.section = name


def ask_components(setup: Setup):
  part("What to install")
  say("The collector is always part of it: it listens to your node and keeps the archive.")
  picked = ask_checkbox("What else?", [
    option("Web dashboard", "rxonly", "RxOnly: the archive as a web page", width=14,
           checked="rxonly" in setup.adding),
    option("Console", "console", "mesh-console: read the mesh in a terminal, over SSH too", width=14,
           checked="console" in setup.adding),
    option("Transmit", "transmit", "send messages through the node, from the console", width=14,
           checked=setup.transmit),
  ], none_said="just the collector")
  if picked is BACK:
    return BACK
  setup.adding = {"collector", "mesh-link"} | {key for key in picked if key in PROJECTS}
  setup.transmit = "transmit" in picked
  if not setup.transmit:   # a Yes given before it was unticked mustn't be written for a collector without it
    setup.answers.update(enable_tx=False, enable_send=False)


def folder_problem(path: Path) -> str | None:
  """Why a folder can't be installed into, or None."""
  if path.is_file():
    return "That's a file. Pick a folder."
  if path.resolve() in NEVER_TOUCH:
    return "Pick a folder inside this one."
  if not path.exists() and nearest_existing(path) is None:
    return "Can't make a folder there."
  if path.exists() and not os.access(path, os.W_OK):
    return "You can't write to that folder."
  return None


def ask_home(setup: Setup):
  part("Where")
  if setup.adopted and once("adopted"):
    say(f"The collector stays where you cloned it, in {esc(tilde(setup.adopted))}. The rest go in this folder.")
  path = ask_path("Where should MeshSuite go?", setup.suite.home, folder_problem)
  if path is BACK:
    return BACK
  if path != setup.suite.home:
    setup.suite, setup.places = suite_at(path, {}), {}


def place_problem(key: str, path: Path, setup: Setup) -> str | None:
  """Why `key` can't go at `path`, or None. A checkout of the same project already there is used as
  it is, except a collector: that's an install of its own, changed by running setup from it."""
  project = PROJECTS[key]
  if path.is_file():
    return "That's a file. Pick a folder."
  if path.resolve() in NEVER_TOUCH or path == HOME:
    return "Pick a folder inside this one."
  if not path.exists() and nearest_existing(path.parent) is None:
    return "Can't make a folder there."
  checkout = look_at(project, path)
  if checkout.status == "other":
    return f"That's {checkout.note}. Pick another folder, or move it aside."
  if key == "collector" and checkout.here:
    return f"There's a collector there already. To change it, run uv run {tilde(path / 'scripts' / 'mesh_setup.py')}"
  layout = setup.layout()
  for other, place in layout.items():
    if other != key and place == path:
      return f"That's where {PROJECTS[other].name} goes."
  # The consumers look for mesh-link beside them; where it isn't, setup links it there.
  consumers = [key] if key in CONSUMERS else [k for k in CONSUMERS if k in layout] if key == "mesh-link" else []
  target = path if key == "mesh-link" else layout.get("mesh-link")
  for consumer in consumers if target else []:
    spot = link_spot(path if consumer == key else layout[consumer])
    if os.path.realpath(spot) == os.path.realpath(target) or spot.is_symlink() or not spot.exists():
      continue   # already right, or free for a link (a link holds nothing, so one in the way is replaced)
    if key == "collector" and is_checkout(spot, "mesh-link"):
      continue   # mesh-link is asked about next, and starts from this one
    return (f"{PROJECTS[consumer].name} looks for mesh-link at {tilde(spot)}, and something else is there. "
            "Pick another folder, or move that aside.")
  return None


def placed(setup: Setup) -> list[str]:
  """The projects a first install asks a place for: not an adopted collector, which stays put."""
  return [key for key in ORDER if key in setup.adding and not (key == "collector" and setup.adopted)]


def default_places_problem(setup: Setup) -> str | None:
  for key in placed(setup):
    if problem := place_problem(key, setup.suite.home / PROJECTS[key].name, setup):
      return f"{PROJECTS[key].name}: {problem[0].lower()}{problem[1:]}"
  return None


def ask_layout(setup: Setup):
  part("Where")
  names = [PROJECTS[key].name for key in placed(setup)]
  blocked = default_places_problem(Setup(setup.suite, setup.answers, adding=setup.adding, fresh=True,
                                         adopted=setup.adopted))
  picked = ask_select("A folder for each, in there?", [
    option("Yes", "default", ", ".join(names), width=12, disabled=blocked),
    option("Choose each one", "custom", "for a part you keep somewhere else", width=12),
    divider(), back(),
  ], default="custom" if setup.places or blocked else "default")
  if picked is BACK:
    return BACK
  if picked == "default":
    setup.places = {}
  else:
    setup.places = {key: setup.places.get(key, setup.suite.home / PROJECTS[key].name) for key in placed(setup)}


def ask_place(key: str) -> Callable[[Setup], Any]:
  def ask(setup: Setup):
    part("Where")
    project = PROJECTS[key]
    default = setup.places.get(key, setup.suite.home / project.name)
    if key == "mesh-link" and once("mesh-link link"):
      say("The collector and console look for mesh-link beside them. Put it elsewhere and setup links it there.")
    path = ask_path(f"Where should {project.name} go?", default, lambda p: place_problem(key, p, setup))
    if path is BACK:
      return BACK
    setup.places[key] = path
    if key == "collector" and is_checkout(link_spot(path), "mesh-link"):
      setup.places["mesh-link"] = link_spot(path)
  return ask


def choosing_places(setup: Setup) -> bool:
  return bool(setup.places)


def ask_mode(setup: Setup):
  part("Radio link")
  picked = ask_select("How does the collector reach your node?", [
    option("USB cable", "serial", "the node is plugged into this computer", width=10),
    option("Network", "tcp", "meshtasticd, here or on another machine, or a node on Wi-Fi", width=10),
    option("Bluetooth", "ble", "a node paired with this computer", width=10),
    divider(), back(),
  ], default=link_mode(setup.answers))
  if picked is BACK:
    return BACK
  setup.answers["connection_mode"] = picked


def serial_ports() -> list[tuple[str, str]]:
  """The serial devices a node could be, as (path, hint). On Linux the by-id names come first: they
  name the device rather than the order it was plugged in, so a service keeps finding it."""
  found: list[tuple[str, str]] = []
  if IS_LINUX:
    by_id = Path("/dev/serial/by-id")
    with suppress(OSError):
      for link in sorted(by_id.iterdir()) if by_id.is_dir() else []:
        found.append((str(link), f"{link.resolve().name} · keeps this name after a reboot"))
    for pattern in ("ttyACM*", "ttyUSB*"):
      found += [(str(device), "can change after a reboot") for device in sorted(Path("/dev").glob(pattern))]
  else:
    for pattern in ("cu.usbmodem*", "cu.usbserial*", "cu.SLAB_USBtoUART*", "cu.wchusbserial*"):
      found += [(str(device), "") for device in sorted(Path("/dev").glob(pattern))]
  return found


def ask_serial(setup: Setup):
  part("Radio link")
  while True:
    ports = serial_ports()
    current = setup.answers["serial_port"]
    choices = [option(path, path, hint) for path, hint in ports]
    if current and all(path != current for path, _ in ports):
      choices.insert(0, option(current, current, "not plugged in now"))
    if not ports:
      say("No serial devices found. Plug the node in, then Rescan, or keep the port it'll be on.")
    choices += [divider(), action_choice("Rescan", RESCAN, "↻"), action_choice("Type a path…", TYPED, "✎"), back()]
    default = current if current and (not ports or any(path == current for path, _ in ports)) else \
      (ports[0][0] if ports else RESCAN)
    picked = ask_select("Which port is the node on?", choices, default=default)
    if picked is RESCAN:
      continue
    if picked is TYPED:
      typed = ask_text("The node's serial port", current, "like /dev/ttyACM0")
      if typed is BACK:
        continue
      picked = typed
    if picked is BACK:
      return BACK
    setup.answers["serial_port"] = picked
    return None


def ask_tcp(setup: Setup):
  part("Radio link")
  current = host_port(setup.answers["tcp_host"], setup.answers["tcp_port"])
  typed = ask_text("Where's meshtasticd, or the node?", current, "host:port, or just a host for port 4403",
                   check=lambda raw: None if parse_host_port(raw) else "Like localhost:4403 or 192.168.1.20.")
  if typed is BACK:
    return BACK
  setup.answers["tcp_host"], setup.answers["tcp_port"] = parse_host_port(typed)


def ask_ble(setup: Setup):
  part("Radio link")
  say("Pair this computer with the node first: the collector can't answer a PIN prompt.")
  typed = ask_text("The node's Bluetooth address or name", setup.answers["ble_address"],
                   "meshtastic --ble-scan lists them")
  if typed is BACK:
    return BACK
  setup.answers["ble_address"] = typed


def ask_archive(setup: Setup):
  part("Archive")
  say(esc(archive_summary(setup.answers).capitalize()) + ".")
  picked = ask_select("Keep these archive settings?", [
    option("Keep them", "keep"), option("Change them", "change"), divider(), back(),
  ], default="change" if setup.answers.get("_archive_custom") else "keep")
  if picked is BACK:
    return BACK
  setup.answers["_archive_custom"] = picked == "change"


def custom_archive(setup: Setup) -> bool:
  return "archive" in setup.scope and bool(setup.answers.get("_archive_custom"))


def ask_primary_channel(setup: Setup):
  part("Archive")
  value = ask_int("Primary channel", setup.answers["primary_channel"], 0, 7, "0 unless you've moved it")
  if value is BACK:
    return BACK
  setup.answers["primary_channel"] = value


def ask_more_channels(setup: Setup):
  part("Archive")
  current = ", ".join(map(str, setup.answers["additional_channels"])) or "none"
  typed = ask_text("Other channels to archive", current, "indexes 1–7, comma-separated, or none",
                   check=lambda raw: None if channel_list(raw) is not None else "Channel numbers 0–7, like 1, 3.")
  if typed is BACK:
    return BACK
  setup.answers["additional_channels"] = channel_list(typed)


def ask_archive_dms(setup: Setup):
  part("Archive")
  answer = ask_confirm("Archive direct messages too?", setup.answers["archive_dms"], on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.answers["archive_dms"] = answer


def ask_max_messages(setup: Setup):
  part("Archive")
  value = ask_int("Channel messages to keep", setup.answers["max_messages"], 1, 10_000_000, "the oldest go first")
  if value is BACK:
    return BACK
  setup.answers["max_messages"] = value


def ask_max_dms(setup: Setup):
  part("Archive")
  value = ask_int("Direct messages to keep", setup.answers["max_direct_messages"], 1, 10_000_000)
  if value is BACK:
    return BACK
  setup.answers["max_direct_messages"] = value


def ask_prune_days(setup: Setup):
  part("Archive")
  value = ask_int("Forget nodes not heard from in how many days?", setup.answers["node_prune_days"], 1, 3650)
  if value is BACK:
    return BACK
  setup.answers["node_prune_days"] = value


def db_path_problem(raw: str, setup: Setup) -> str | None:
  collector = setup.layout().get("collector", setup.suite["collector"].path)
  path = Path(collector) / os.path.expanduser(raw)
  if path.is_dir():
    return "That's a folder. Name the file, like data/db.sqlite."
  if not path.parent.exists() and nearest_existing(path.parent) is None and path.is_absolute() and \
      not Path(collector) in path.parents:
    return "Can't make a folder there."
  return None


def ask_db_path(setup: Setup):
  part("Archive")
  typed = ask_text("Where should the archive file go?", setup.answers["db_path"],
                   "relative to mesh-collector, or a full path", check=lambda raw: db_path_problem(raw, setup))
  if typed is BACK:
    return BACK
  setup.answers["db_path"] = typed


def ask_serve_dms(setup: Setup):
  part("Web dashboard")
  say("[warn]The dashboard is a web page: anyone who can open it reads what it shows.[/]")
  answer = ask_confirm("Show direct messages on the dashboard?", setup.answers["serve_dms"], on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.answers["serve_dms"] = answer


def ask_console_dms(setup: Setup):
  part("Console")
  answer = ask_confirm("Show direct messages in the console?", setup.answers["console_show_dms"], on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.answers["console_show_dms"] = answer


def ask_enable_tx(setup: Setup):
  part("Transmit")
  if once("socket warning"):
    say("Transmit works through a control socket. [strong]Whoever can write to it can transmit on your radio[/]: "
        "it's created mode 0600, for the collector's user alone.")
  answer = ask_confirm("Let the collector transmit?", setup.answers["enable_tx"], on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.answers["enable_tx"] = answer


def ask_enable_send(setup: Setup):
  part("Transmit")
  answer = ask_confirm("Let the console send messages?", setup.answers["enable_send"], on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.answers["enable_send"] = answer


def ask_deploy(setup: Setup):
  part("Service")
  say("A deploy guide is systemd units and an nginx file filled in for this install, with the steps to "
      "install them. Setup writes it; you run the steps.")
  answer = ask_confirm("Run it as a service, started at boot?", setup.deploying, on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.deploying = answer


def ask_user(setup: Setup):
  part("Service")
  typed = ask_text("Which user should the services run as?", setup.answers.get("system_user") or getpass.getuser(),
                   check=lambda raw: None if user_exists(raw) else f"There's no user called {raw} here.")
  if typed is BACK:
    return BACK
  if typed != setup.answers.get("system_user"):
    setup.answers.pop("system_group", None)   # a new user's own group is the better guess
  setup.answers["system_user"] = typed


def ask_group(setup: Setup):
  part("Service")
  typed = ask_text("And which group?", setup.answers.get("system_group") or primary_group(setup.answers["system_user"]),
                   check=lambda raw: None if group_exists(raw) else f"There's no group called {raw} here.")
  if typed is BACK:
    return BACK
  setup.answers["system_group"] = typed


def ask_domain(setup: Setup):
  part("Service")
  typed = ask_text("What domain will the dashboard be at?", setup.answers.get("domain_name", ""),
                   "like mesh.example.com", check=domain_problem)
  if typed is BACK:
    return BACK
  setup.answers["domain_name"] = clean_domain(typed)


def ask_cloudflare(setup: Setup):
  part("Service")
  answer = ask_confirm("Is it behind Cloudflare's proxy?", setup.answers.get("behind_cloudflare", False),
                       on_escape=BACK)
  if answer is BACK:
    return BACK
  setup.answers["behind_cloudflare"] = answer


def review(setup: Setup):
  """The last step: the plan, then "Go ahead?". Back from there goes back to the questions."""
  part("")
  plan = make_plan(setup)
  if not plan:
    setup.confirmed = True
    return None
  show_plan(plan, setup)
  if RUN.dry_run:
    return None
  if ask_go(GO_LABELS.get(RUN.task, "Do it")) is BACK:
    return BACK
  setup.confirmed = True


GO_LABELS = {"Set up": "Set it up", "Add a component": "Add it", "Deploy guide": "Render it",
             "Finish setting up": "Finish it"}


def asking(group_name: str, setup: Setup) -> bool:
  return group_name in setup.scope


def has(key: str) -> Callable[[Setup], bool]:
  return lambda setup: key in setup.selections


LINK_STEPS = [
  Step(ask_mode, lambda s: asking("link", s)),
  Step(ask_serial, lambda s: asking("link", s) and link_mode(s.answers) == "serial"),
  Step(ask_tcp, lambda s: asking("link", s) and link_mode(s.answers) == "tcp"),
  Step(ask_ble, lambda s: asking("link", s) and link_mode(s.answers) == "ble"),
]
ARCHIVE_STEPS = [
  Step(ask_archive, lambda s: asking("archive", s)),
  Step(ask_primary_channel, custom_archive),
  Step(ask_more_channels, custom_archive),
  Step(ask_archive_dms, custom_archive),
  Step(ask_max_messages, custom_archive),
  Step(ask_max_dms, lambda s: custom_archive(s) and s.answers["archive_dms"]),
  Step(ask_prune_days, custom_archive),
  Step(ask_db_path, custom_archive),
]
RXONLY_STEPS = [Step(ask_serve_dms, lambda s: asking("rxonly", s) and has("rxonly")(s) and s.answers["archive_dms"])]
CONSOLE_STEPS = [Step(ask_console_dms,
                      lambda s: asking("console", s) and has("console")(s) and s.answers["archive_dms"])]
TRANSMIT_STEPS = [
  Step(ask_enable_tx, lambda s: asking("transmit", s) and s.transmit),
  Step(ask_enable_send, lambda s: asking("transmit", s) and s.transmit and has("console")(s) and s.answers["enable_tx"]),
]
def deploy_asks(key: str, rxonly: bool = False) -> Callable[[Setup], bool]:
  """A deploy question is asked when the guide is what this pass is about, or when re-rendering it
  needs an answer it hasn't got (the dashboard just added, say)."""
  return lambda s: (s.deploying and (not rxonly or has("rxonly")(s))
                    and (asking("deploy", s) or key not in s.answers))


DEPLOY_STEPS = [
  Step(ask_user, deploy_asks("system_user")),
  Step(ask_group, deploy_asks("system_group")),
  Step(ask_domain, deploy_asks("domain_name", rxonly=True)),
  Step(ask_cloudflare, deploy_asks("behind_cloudflare", rxonly=True)),
]
GROUP_STEPS = {"link": LINK_STEPS, "archive": ARCHIVE_STEPS, "rxonly": RXONLY_STEPS, "console": CONSOLE_STEPS,
               "transmit": TRANSMIT_STEPS, "deploy": DEPLOY_STEPS}



# ── Talking to the node ───────────────────────────────────────────────────────
# Run with the collector's own Python, which has the meshtastic library. It opens the link, reads the
# node's name, and closes it; nothing goes out over the air. Its settings arrive as JSON in argv, not
# pasted into the source.

PROBE_SOURCE = r'''
import json
import socket
import sys

args = json.loads(sys.argv[1])


def answer(**fields):
  print(json.dumps(fields), flush=True)


try:
  if args["mode"] == "tcp":
    # bounded first: the library's own connect has no time limit
    socket.create_connection((args["host"], args["port"]), timeout=args["reach"]).close()
    from meshtastic.tcp_interface import TCPInterface
    link = TCPInterface(hostname=args["host"], portNumber=args["port"])
  else:
    from meshtastic.serial_interface import SerialInterface
    link = SerialInterface(devPath=args["port"])
except ImportError as error:
  answer(ok=False, why="library", detail=str(error))
except OSError as error:
  answer(ok=False, why="unreachable", detail=str(error))
except Exception as error:
  answer(ok=False, why="other", detail=f"{type(error).__name__}: {error}")
else:
  try:
    metadata = getattr(link, "metadata", None)
    answer(ok=True, long=link.getLongName() or "", short=link.getShortName() or "",
           firmware=getattr(metadata, "firmware_version", "") or "")
  finally:
    link.close()
'''


def probe(suite: Suite, answers: dict) -> tuple[bool, str]:
  """(answered, what to say): the node's name, or why it didn't answer and what to try."""
  python = suite["collector"].path / ".venv" / "bin" / "python"
  mode = link_mode(answers)
  where = host_port(answers["tcp_host"], answers["tcp_port"]) if mode == "tcp" else answers["serial_port"]
  settings = {"mode": mode, "host": answers["tcp_host"], "port": answers["tcp_port"] if mode == "tcp" else where,
              "reach": REACH_TIMEOUT}
  result = run([str(python), "-c", PROBE_SOURCE, json.dumps(settings)], timeout=PROBE_TIMEOUT)
  if result.returncode == 124:
    return False, (f"The node didn't answer within {PROBE_TIMEOUT} seconds. Is it on, and running Meshtastic "
                   "firmware?")
  said = None
  for line in reversed(result.stdout.strip().splitlines()):
    with suppress(ValueError):
      said = json.loads(line)
      break
  if not isinstance(said, dict):
    return False, f"The check stopped without an answer: {last_words(result)}."
  if said.get("ok"):
    name = said.get("long") or "unnamed"
    extra = " · ".join(filter(None, [said.get("short"), said.get("firmware") and f"firmware {said['firmware']}"]))
    return True, f"Your node answered: {name}" + (f" ({extra})" if extra else "")
  detail = str(said.get("detail", ""))
  lowered = detail.lower()
  if said.get("why") == "library":
    return False, "The collector's packages are missing meshtastic. Finish setting up reinstalls them."
  if mode == "tcp":
    if "refused" in lowered:
      return False, f"Nothing is listening at {where}. Is meshtasticd running? (systemctl status meshtasticd)"
    if "timed out" in lowered:
      return False, f"No answer from {where} within {REACH_TIMEOUT} seconds. Is the address right?"
    if "name" in lowered and ("known" in lowered or "resolve" in lowered or "servname" in lowered):
      return False, f"{answers['tcp_host']} can't be found on the network."
  else:
    if "permission" in lowered:
      return False, (f"You can't open {where}." + (f" It takes the dialout group: sudo usermod -aG dialout "
                                                   f"{getpass.getuser()}, then log out and back in." if IS_LINUX else ""))
    if "busy" in lowered or "lock" in lowered:
      return False, (f"Something else has {where} open, maybe a running collector "
                     "(systemctl status mesh-collector). Stop it, then check again.")
    if "no such file" in lowered or "could not open" in lowered:
      return False, f"{where} isn't there. Is the node plugged in?"
  return False, f"The node didn't answer: {detail or 'no reason given'}."


def offer_probe(suite: Suite, answers: dict) -> None:
  """Offer to check the radio link, when there's a collector to check it with."""
  if not suite["collector"].synced:
    return
  mode = link_mode(answers)
  if mode == "ble":
    say("To check a Bluetooth link: [term]meshtastic --ble-scan[/], then "
        f"[term]meshtastic --ble {esc(answers['ble_address'] or '<address>')} --info[/].")
    say()
    return
  say("Checking opens the link, reads the node's name and closes it. Nothing goes out over the air.")
  if not ask_confirm("Check the radio link now?", True):
    return
  with busy("Talking to the node…"):
    answered, said = probe(suite, answers)
  (done if answered else warn)(esc(said))
  say()



# ── Check ─────────────────────────────────────────────────────────────────────
# Read-only: it reads files, groups and sockets, and runs nothing that changes anything.

def checks(suite: Suite, answers: dict) -> tuple[list[tuple[bool, str]], bool]:
  """(fine, what was found) for each check, and whether the radio link is worth trying."""
  found: list[tuple[bool, str]] = []
  reachable = True
  add = lambda fine, text: found.append((fine, text))
  record = suite.deploy_answers()
  user = (record or {}).get("system_user") or getpass.getuser()

  for key in ("collector", "mesh-link", *READERS):
    checkout, name = suite[key], PROJECTS[key].name
    if checkout.status == "other":
      add(False, f"{tilde(checkout.path)} is {checkout.note}, not {name}.")
    if not checkout.here:
      continue
    if key != "mesh-link":
      if checkout.synced:
        add(True, f"{name}'s packages are installed.")
      else:
        add(False, f"{name}'s packages aren't installed. Finish setting up installs them.")
      if checkout.config is None:
        add(False, f"{tilde(checkout.config_path)} can't be read: {checkout.config_problem}.")
      elif not checkout.config:
        add(False, f"{name} has no config.json. Finish setting up writes one.")
    if checkout.old_override:
      add(False, f"{tilde(checkout.old_override)} is from an earlier setup, and uv can't read it. Finish "
                 "setting up removes it.")
  if not suite["mesh-link"].here:
    add(False, "mesh-link isn't installed, and the collector and console need it to install their packages. "
               "Finish setting up clones it.")
  for key in CONSUMERS:
    if suite[key].here and suite["mesh-link"].here:
      spot = link_spot(suite[key].path)
      if is_checkout(spot, "mesh-link"):
        add(True, f"{PROJECTS[key].name} finds mesh-link at {tilde(spot)}.")
      else:
        add(False, f"{PROJECTS[key].name} looks for mesh-link at {tilde(spot)}, and it isn't there. Finish "
                   "setting up links it.")

  collector_config_now = suite["collector"].config or {}
  archive = Path(os.path.expanduser(collector_config_now.get("DB_PATH", "data/db.sqlite")))
  archive = archive if archive.is_absolute() else (suite["collector"].path / archive)
  archive = archive.resolve()
  for key in READERS:
    reader = suite[key]
    if not reader.here or not reader.config:
      continue
    reads = reader.config.get("DB_PATH", "")
    if reads and Path(os.path.expanduser(reads)).resolve() != archive:
      add(False, f"{PROJECTS[key].title} reads {tilde(reads)}, but the collector writes {tilde(archive)}. "
                 "Change settings › Archive puts them back together.")
    elif reads:
      add(True, f"{PROJECTS[key].title} reads the collector's archive.")
  if archive.exists():
    add(True, f"The archive is there: {tilde(archive)}.")
  else:
    add(True, f"The archive isn't made yet; the collector makes {tilde(archive)} the first time it runs.")

  tx, send = collector_config_now.get("ENABLE_TX") is True, (suite["console"].config or {}).get("ENABLE_SEND") is True
  if tx and not suite["collector"].has_link:
    add(False, "The collector is set to transmit, but mesh-link isn't installed in it, so it won't start. "
               "Add a component › Transmit installs it.")
  if send and not tx:
    add(False, "The console is set to send, but the collector doesn't transmit, so sending will fail. "
               "Change settings › Transmit.")

  mode = link_mode(answers)
  if mode == "serial":
    port = Path(answers["serial_port"])
    if not port.exists():
      reachable = False
      add(False, f"{port} isn't there. Is the node plugged in? Change settings › Radio link lists what is.")
    elif IS_LINUX:
      with suppress(OSError, KeyError):
        needed = grp.getgrgid(port.stat().st_gid).gr_name
        member = in_group(user, needed)
        if member is False:
          add(False, f"{user} isn't in {needed}, so the collector can't open {port}: "
                     f"sudo usermod -aG {needed} {user}, then log out and back in.")
        elif member and user == getpass.getuser() and port.stat().st_gid not in os.getgroups():
          add(False, f"You're in {needed} now, but this login started before that. Log out and back in.")
        else:
          add(True, f"{port} is there, and {user} can open it.")
    else:
      add(True, f"{port} is there.")
  elif mode == "tcp":
    host, port_number = answers["tcp_host"], answers["tcp_port"]
    where = host_port(host, port_number)
    try:
      socket.create_connection((host, port_number), timeout=REACH_TIMEOUT).close()
      add(True, f"Something is listening at {where}.")
    except OSError as error:
      reachable = False
      add(False, f"Nothing answered at {where} ({error.strerror or error}). Is meshtasticd running?")
    except (ValueError, OverflowError):   # a hand-edited host or port that can't be one
      reachable = False
      add(False, f"{where} isn't an address that can be reached. Change settings › Radio link.")
  elif mode == "ble" and IS_LINUX:
    fine, text = bluetooth_state(answers["ble_address"])
    reachable = reachable and fine
    add(fine, text)

  if IS_LINUX and suite["console"].here and in_group(getpass.getuser(), "systemd-journal") is False \
      and in_group(getpass.getuser(), "adm") is False:
    add(False, "The console's log viewer reads the collector's journal, which takes systemd-journal or adm: "
               f"sudo usermod -aG systemd-journal {getpass.getuser()}.")

  if record is not None:
    guide = existing_guide(suite.guide_dir())
    available, _ = nginx_paths()
    for name, installed in (("mesh-collector.service", UNIT_DIR / "mesh-collector.service"),
                            ("rxonly-www.service", UNIT_DIR / "rxonly-www.service"),
                            ("rxonly.nginx.conf", available / "rxonly.nginx.conf")):
      if name not in guide:
        continue
      try:
        same = installed.read_text(encoding="utf-8") == guide[name]
      except FileNotFoundError:
        add(False, f"{name} isn't installed yet; the deploy guide's README has the steps.")
        continue
      except OSError:
        continue
      add(same, f"{installed} matches the deploy guide." if same else
          f"{installed} differs from the deploy guide's copy. Copy it again (README step 2), or render the "
          "guide again if the installed one is right.")
  return found, reachable



# ── Tasks ─────────────────────────────────────────────────────────────────────
# Each returns BACK when the user backs out before anything changed, or None once it has closed its
# block with └.

INSTALL_STEPS = [
  Step(ask_components), Step(ask_home), Step(ask_layout),
  *(Step(ask_place(key), lambda s, k=key: choosing_places(s) and k in placed(s)) for key in ORDER),
  *LINK_STEPS, *ARCHIVE_STEPS, *RXONLY_STEPS, *CONSOLE_STEPS, *TRANSMIT_STEPS,
  Step(ask_deploy, lambda s: HAS_SYSTEMD), *DEPLOY_STEPS, Step(review),
]


def fresh_setup(state: dict) -> Setup:
  suite = find_suite(state)
  answers = answers_from(suite)
  ports = serial_ports()
  if ports and not any(path == answers["serial_port"] for path, _ in ports):
    answers["serial_port"] = ports[0][0]
  return Setup(suite, answers, adding={"collector", "mesh-link"}, fresh=True,
               scope={"link", "archive", "rxonly", "console", "transmit", "deploy"}, deploying=HAS_SYSTEMD,
               adopted=suite["collector"].path if suite.untouched else None)


def task_install(state: dict):
  setup = fresh_setup(state)
  if not walk(INSTALL_STEPS, setup):
    return BACK
  return finish_task(setup, state, probe_after=True)


def finish_task(setup: Setup, state: dict, *, probe_after: bool = False):
  """After review: the dry run's last line, or carry out the plan and say what's next."""
  if RUN.dry_run:
    outro("Preview only: nothing was changed.")
    return None
  plan = make_plan(setup)
  if not plan:
    outro("Nothing to change: it's all as you chose.")
    return None
  if not carry_out(plan, setup, state):
    outro("Stopped.", good=False)
    return None
  say()
  suite = find_suite(state)
  show_suite(suite, "MeshSuite now")
  if probe_after:
    offer_probe(suite, setup.answers)
  if RUN.task == "Change settings":
    restart_hint(plan, setup)
  else:
    next_steps(suite, setup)
  outro(DONE_LINES.get(RUN.task, "Done."))
  return None


SERVICES = {"collector": "mesh-collector", "rxonly": "rxonly-www"}


def restart_hint(plan: Plan, setup: Setup) -> None:
  """Each process reads its config.json when it starts, so a running one keeps the old settings."""
  changed = [change.checkout.project.key for change in plan.configs]
  if setup.deploying:
    units = [SERVICES[key] for key in changed if key in SERVICES]
    if units:
      say(f"Restart the services to pick these up: {term('sudo systemctl restart ' + ' '.join(units))}")
    if "console" in changed:
      say("Reopen the console to pick its settings up.")
  elif changed:
    say("Restart what's running to pick these up: each reads its settings when it starts.")


DONE_LINES = {"Set up": "MeshSuite is set up.", "Add a component": "Added.", "Change settings": "Saved.",
              "Deploy guide": "The deploy guide is ready.", "Finish setting up": "Setup is finished."}


def next_steps(suite: Suite, setup: Setup) -> None:
  collector = suite["collector"].path
  if setup.deploying and suite.guide_dir().exists():
    say(f"Next, the deploy guide has the steps to install the services: {term(tilde(suite.guide_dir() / 'README.md'))}")
  elif suite.installed:
    say("To start it, each in a terminal of its own:")
    say(f"  {term(cd_and(collector, 'uv run scripts/run_collector.py'))}")
    if suite["console"].here:
      say(f"  {term(cd_and(suite['console'].path, 'uv run scripts/run_console.py'))}")
    if suite["rxonly"].here:
      say(f"  {term(cd_and(suite['rxonly'].path, 'uv run flask --app rxonly.web run'))}  [hint]then http://127.0.0.1:5000[/]")
    if suite["console"].here or suite["rxonly"].here:
      say("[hint]The collector goes first: the readers open the archive it makes.[/]")
  say(f"[hint]To change settings or add more later: uv run {esc(tilde(collector / 'scripts' / 'mesh_setup.py'))}[/]")


def addable(suite: Suite) -> list:
  choices = []
  hints = {"rxonly": "RxOnly: the archive as a web page", "console": "mesh-console: read the mesh in a terminal"}
  for key in READERS:
    if not suite[key].here:
      choices.append(option(PROJECTS[key].title, key, hints[key], width=14))
  if not suite.transmit:
    choices.append(option("Transmit", "transmit", "send messages through the node, from the console", width=14))
  return choices


def task_add(state: dict):
  suite = find_suite(state)
  choices = addable(suite)
  if not choices:
    say("Everything's installed already.")
    return BACK
  setup = Setup(suite, answers_from(suite), transmit=suite.transmit, deploying=suite.deploy_answers() is not None)

  def ask_what(s: Setup):
    part("")
    picked = ask_checkbox("What do you want to add?", choices, at_least_one=True)
    if picked is BACK:
      return BACK
    s.adding = {key for key in picked if key in PROJECTS}
    s.transmit = suite.transmit or "transmit" in picked
    s.scope = ({"rxonly"} if "rxonly" in s.adding else set()) | ({"console"} if "console" in s.adding else set())
    if "transmit" in picked or ("console" in s.adding and s.transmit):
      s.scope.add("transmit")

  steps = [Step(ask_what), *(Step(ask_place(key), lambda s, k=key: k in s.adding) for key in READERS),
           *RXONLY_STEPS, *CONSOLE_STEPS, *TRANSMIT_STEPS, *DEPLOY_STEPS, Step(review)]
  if not walk(steps, setup):
    return BACK
  return finish_task(setup, state)


SETTING_GROUPS = (("link", "Radio link"), ("archive", "Archive"), ("rxonly", "Web dashboard"), ("console", "Console"),
                  ("transmit", "Transmit"))


def group_hint(key: str, setup: Setup) -> str:
  answers = setup.answers
  return {
    "link": lambda: link_summary(answers),
    "archive": lambda: archive_summary(answers),
    "rxonly": lambda: dms_summary(answers["serve_dms"], answers),
    "console": lambda: dms_summary(answers["console_show_dms"], answers),
    "transmit": lambda: ("transmits" if answers["enable_tx"] else "off")
                        + (" · the console sends" if setup.suite["console"].here and answers["enable_tx"]
                           and answers["enable_send"] else ""),
  }[key]()


def task_settings(state: dict):
  suite = find_suite(state)
  setup = Setup(suite, answers_from(suite), transmit=suite.transmit, deploying=suite.deploy_answers() is not None)
  offered = [(key, title) for key, title in SETTING_GROUPS
             if key in ("link", "archive") or (key == "transmit" and suite.transmit) or suite[key].here]
  while True:
    part("")
    plan = make_plan(setup)
    pending = sum(len(change.rows()) for change in plan.configs)
    choices = []
    if pending:
      choices.append(action_choice(f"Save {plural(pending, 'change')}", "save", "✓", style="pick"))
    choices += [option(title, key, group_hint(key, setup), width=14) for key, title in offered]
    choices += [divider(), back()]
    picked = ask_select("What do you want to change?", choices, default="save" if pending else None, echo=False)
    if picked is BACK:
      if pending and not ask_confirm(f"Discard {plural(pending, 'change')}?", False):
        continue
      return BACK
    if picked == "save":
      show_plan(plan, setup)
      if RUN.dry_run:
        outro("Preview only: nothing was changed.")
        return None
      if ask_go("Save them") is BACK:
        continue
      return finish_task(setup, state, probe_after=link_summary(setup.answers) != link_summary(answers_from(suite)))
    scope_before = set(setup.scope)
    setup.scope.add(picked)
    if not walk(GROUP_STEPS[picked], setup):
      setup.scope = scope_before


def task_guide(state: dict):
  suite = find_suite(state)
  if not HAS_SYSTEMD:
    say("This computer has no systemd. Run setup on the Linux machine the services will run on.")
    return BACK
  setup = Setup(suite, answers_from(suite), transmit=suite.transmit, deploying=True, scope={"deploy"})
  if not walk([*DEPLOY_STEPS, Step(review)], setup):
    return BACK
  return finish_task(setup, state)


def task_finish(state: dict):
  suite = find_suite(state)
  setup = Setup(suite, answers_from(suite), transmit=suite.transmit, deploying=suite.deploy_answers() is not None)
  if not suite["mesh-link"].here:
    setup.adding.add("mesh-link")
  for key in ("collector", *READERS):
    if suite[key].here and not suite[key].config:
      setup.scope |= {"collector": {"link", "archive", "transmit"}, "rxonly": {"rxonly"},
                      "console": {"console", "transmit"}}[key]
  for line in unfinished(suite):
    say(f"[warn]▲[/] {esc(line)}.")
  say()
  steps = [*LINK_STEPS, *ARCHIVE_STEPS, *RXONLY_STEPS, *CONSOLE_STEPS, *TRANSMIT_STEPS, *DEPLOY_STEPS, Step(review)]
  if not walk(steps, setup):
    return BACK
  return finish_task(setup, state)


def task_check(state: dict):
  suite = find_suite(state)
  if not suite.installed:
    fail("There's no MeshSuite here to check. Run setup with no options to install it.")
    return None
  answers = answers_from(suite)
  with busy("Looking things over…"):
    found, reachable = checks(suite, answers)
  for fine, text in found:
    (done if fine else warn)(esc(text))
  say()
  if reachable:
    offer_probe(suite, answers)
  problems = sum(1 for fine, _ in found if not fine)
  RUN.failed = RUN.failed or bool(problems)   # a check that finds something exits 1, as a failed one does
  outro(f"{plural(len(found), 'check')}, all fine." if not problems else
        f"{plural(len(found), 'check')} · {problems} to look at.", good=not problems)
  return None


TASKS = {"install": task_install, "add": task_add, "settings": task_settings, "guide": task_guide,
         "check": task_check, "finish": task_finish}
TASK_TITLES = {"install": "Set up", "add": "Add a component", "settings": "Change settings", "guide": "Deploy guide",
               "check": "Check", "finish": "Finish setting up"}
TASK_HINTS = {
  "add": "the web dashboard, the console or transmit",
  "settings": "radio link, archive, readers, transmit",
  "guide": "systemd and nginx files, and the steps",
  "check": "read-only: configs, permissions, the node",
}


def run_task(name: str, state: dict):
  RUN.task, RUN.section, RUN.task_failed = TASK_TITLES[name], "", False
  try:
    return TASKS[name](state)
  finally:
    RUN.task = RUN.section = ""



# ── Menu, help and the command line ───────────────────────────────────────────

def menu(state: dict) -> None:
  """The menu, until Quit: a task that finishes, or is backed out of, comes back to it."""
  show_suite(find_suite(state))
  while True:
    suite = find_suite(state)
    todo = unfinished(suite)
    choices = []
    if todo:
      choices.append(action_choice("Finish setting up", "finish", "▲", style="warn", hint=todo[0]))
    choices += [
      group("Set up"),
      option("Add a component", "add", TASK_HINTS["add"], width=17,
             disabled=None if addable(suite) else "everything's installed"),
      option("Change settings", "settings", TASK_HINTS["settings"], width=17),
      option("Deploy guide", "guide", TASK_HINTS["guide"], width=17,
             disabled=None if HAS_SYSTEMD else "needs a Linux machine with systemd"),
      group("Look"),
      option("Check", "check", TASK_HINTS["check"], width=17),
      group(),
      option("Help", "help", "what each task does, and the keys", width=17),
      option("Quit", QUIT, width=17),
    ]
    picked = ask_select("What do you want to do?", choices, on_escape=QUIT, esc_hint="", echo=False)
    if picked is QUIT:
      outro("Bye.")
      return
    if picked == "help":
      help_page()
      continue
    if run_task(picked, state) is BACK:
      say()
    else:   # the task closed its block with └; the menu opens the next one
      console.print()
      intro()


def help_page() -> None:
  say("[accent][bold]Help[/][/]")
  say()
  for key, hint in TASK_HINTS.items():
    say(f"  [term]{TASK_TITLES[key]:<17}[/]{esc(hint)}")
  say()
  say("[heading]Keys[/]")
  say("  ↑ ↓ moves · Enter picks · Space ticks a box · Tab completes a folder · Esc goes back a step")
  say()
  say("[heading]Where things go[/]")
  say("  Each project's settings are its own config.json: mesh_collector/, rxonly/ and mesh_console/ in the "
      "checkouts. A key setup doesn't ask about is left as it is.")
  say(f"  Backups of anything replaced, and a log of each run: {esc(tilde(STATE_DIR))}")
  say("  The deploy guide: mesh-collector/scripts/deploy-guide/")
  say()
  say("[heading]What it never does[/]")
  say("  Write to /etc, run systemctl or sudo, or edit a file git tracks. The deploy guide has the steps to "
      "install the services, for you to run.")
  say()


def print_help() -> None:
  """--help: the overview and every flag on one screen."""
  console.print(f"[bold]MeshSuite setup[/] [version]v{VERSION}[/]")
  console.print("Installs, configures and checks MeshSuite on this machine: the collector that archives your "
                "Meshtastic node, and the web dashboard and console that read it.")
  console.print()
  console.print("[heading]Tasks[/]  [hint]one at a time; with none, a first run sets up and later ones show a menu[/]")
  for key, hint in TASK_HINTS.items():
    console.print(f"  [term]--{key:<11}[/][bold]{TASK_TITLES[key]:<18}[/]{hint}")
  console.print()
  console.print("[heading]Options[/]")
  console.print("  [term]--dry-run      [/]ask everything and show the plan, but change nothing")
  console.print("  [term]-h, --help     [/]this screen")
  console.print("  [term]-V, --version  [/]the version")
  console.print()
  console.print("It never writes to /etc, runs systemctl or sudo, or edits a file git tracks.")
  console.print(f"[hint]Backups and logs: {tilde(STATE_DIR)}[/]")
  console.print("[hint]Exit codes: 0 done, 1 something failed or Check found something, 2 usage or no terminal,"
                " 130 cancelled.[/]")


def build_parser() -> argparse.ArgumentParser:
  # no abbreviations: a new option could change what a shortened one means
  parser = argparse.ArgumentParser(prog="mesh_setup.py", add_help=False, exit_on_error=False, allow_abbrev=False)
  one_of = parser.add_mutually_exclusive_group()
  for name in TASK_HINTS:
    one_of.add_argument(f"--{name}", dest="action", action="store_const", const=name)
  one_of.add_argument("-h", "--help", dest="action", action="store_const", const="help")
  one_of.add_argument("-V", "--version", dest="action", action="store_const", const="version")
  parser.add_argument("--dry-run", action="store_true")
  return parser


def parse_args(argv: list[str]) -> tuple[str | None, bool]:
  """(task, dry run). -h or --help anywhere shows help, whatever else is there."""
  if {"-h", "--help"} & set(argv):
    return "help", False
  parser = build_parser()
  args, extra = parser.parse_known_args(argv)
  if extra:
    raise argparse.ArgumentError(None, unknown_words(extra, parser))
  return args.action, args.dry_run


def unknown_words(extra: list[str], parser: argparse.ArgumentParser) -> str:
  options = [flag for action in parser._actions for flag in action.option_strings]  # argparse has no public list
  for word in extra:
    if word.startswith("-"):
      close = difflib.get_close_matches(word.split("=")[0], options, n=1)
      return f"There's no {word} option." + (f" Did you mean {close[0]}?" if close else "")
  return "It takes no paths or names: it asks for what it needs."


def missing_tools() -> list[str]:
  return [name for name in ("git", "uv") if shutil.which(name) is None]


def stop_on_signal(signum, frame) -> None:
  raise Interrupted(signum)


def main(argv: list[str] | None = None) -> int:
  RUN.reset()
  argv = sys.argv[1:] if argv is None else argv
  try:
    action, dry_run = parse_args(argv)
  except argparse.ArgumentError as error:
    errors.print(f"[bad]{esc(str(error))}[/]")
    errors.print("[hint]mesh_setup.py --help lists the options.[/]")
    return 2
  if action == "help":
    print_help()
    return 0
  if action == "version":
    print(f"mesh_setup {VERSION}")
    return 0
  if not all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout)):
    print_help()
    errors.print("[warn]Setup asks questions as it goes, so run it in a terminal.[/]")
    return 2

  RUN.argv, RUN.dry_run = argv, dry_run
  state = load_state()
  start_log(argv)
  intro()
  for sig in (signal.SIGTERM, signal.SIGHUP):  # stop as Ctrl-C does, so the cleanup on the way out runs
    signal.signal(sig, stop_on_signal)
  try:
    if missing := missing_tools():
      for name in missing:
        fail(f"{name} isn't installed, and setup needs it: " +
             ("https://docs.astral.sh/uv/getting-started/installation/" if name == "uv" else install_hint(name)))
      outro("Stopped.", good=False)
      return 1
    if os.geteuid() == 0:
      warn("You're running setup as root, so everything it makes would be root's. Run it as the user the "
           "services will run as.")
      if not ask_confirm("Carry on as root anyway?", False):
        outro("Nothing changed.")
        return 0
    if dry_run:
      say("[hint]A dry run: it asks everything and shows the plan, and changes nothing.[/]")
      say()
    suite = find_suite(state)
    if action:
      if run_task(action, state) is BACK:
        outro("Nothing changed.")
    elif not suite.installed or suite.untouched:
      if run_task("install", state) is BACK:
        outro("Nothing changed.")
    else:
      menu(state)
    return 1 if RUN.failed else 0
  except (KeyboardInterrupt, EOFError) as stop:  # EOFError: Ctrl-D in an empty field
    errors.print()
    signum = getattr(stop, "signum", signal.SIGINT)
    return stopped("Cancelled." if signum == signal.SIGINT else f"Stopped by {signal.Signals(signum).name}.",
                   128 + signum)
  except OSError as error:
    fail(esc(f"{error.strerror or error}: {error.filename or ''}".rstrip(": ")))
    return stopped("Stopped.", 1)
  except Exception:  # the last resort: a bug is shown and logged, then the run stops as any other does
    traceback.print_exc()
    LOG.exception("a bug")
    fail("That's a bug in mesh_setup.py; the details are above.")
    return stopped("Stopped.", 1)
  finally:
    stop_log()


def stopped(message: str, code: int) -> int:
  """How every interrupted run ends: how far it got, and where the log is."""
  if RUN.steps:
    finished, total = RUN.steps
    _line("│", "rail", f"{finished} of {plural(total, 'step')} done before it stopped. Run setup again to finish: "
          "what's done is skipped, and nothing is left half-written.", errors)
  elif not RUN.changed:
    _line("│", "rail", "Nothing was changed.", errors)
  if RUN.log:
    _line("│", "rail", f"[hint]What happened is in {esc(tilde(RUN.log))}[/]", errors)
  outro(message, good=False, to=errors)
  return code


if __name__ == "__main__":
  sys.exit(main())
