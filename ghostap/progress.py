"""Terminal progress, in the style of the old Metasploit console.

    [*] bringing up the acCess point... / 4s      a capital letter sweeps through the text
    [+] Bringing up the access point... complete
    [-] Looking for a known WiFi network... none in range

Purely cosmetic, and only ever used when a person is watching a real terminal. Boot,
failover, the admin page and anything redirected to a file never load this module and keep
their plain log lines.

Two rules, because a live test cuts the very SSH session it is being watched through:

  * Drawing never blocks and never raises. Output goes through our own non-blocking handle
    on the terminal. If the far end has gone away, text is dropped and the work carries on.
  * The drawing thread never receives signals. The controller holds SIGINT and SIGTERM back
    during cleanup by masking them in the main thread. Any other thread left unmasked would
    receive them instead and defeat that.
"""
from __future__ import annotations

import logging
import os
import re
import select
import signal
import threading
import time

FRAME = 0.1              # seconds per letter
SHOW_SECONDS_AFTER = 3   # don't bother with a clock on quick steps
PATIENCE = 0.5           # longest a finished line may wait for a slow terminal
SPINNER = "|/-\\"
BLUE, GREEN, RED, YELLOW = "34", "32", "31", "33"
BRIGHT_BLUE = "94"

# The GhostAP wordmark, drawn by hand. The "A" leans one column left on every row, and that
# is where the blue starts: after AP_COLUMN characters on the first row, one fewer on each row below.
WORDMARK = r'''
 d@@@@@@@@@@@  @@|                              [@@        /@@@     |@@@@@@@@o,
@@@'`````````  @@hnnnno.   ,onnnnno,  ,nnnnnnn nd@@nnn    /@@\@\    |@@     \VA
@@@    mmmmmm  @@P^^^*@@o :@@     @@: @@"""""" ""@@"""   /@@  \@\   |@@     /AV
@@@    @@@@@@  @@|    @@@ |@@     @@| '@@@@@@,  |@@     /@@,,,,\@\  |@@@@@@@@P'
@@@,,,,,,,;@@  @@|    @@@ :@@     @@:       @@  :@@    /@@@@@@@@@@\ |@@
 *@@@@@@@@@@'  @@|    @@@  "@@@@@@@"  @@@@@@@P   "@@@ /@@'      \@@ |@@
'''.strip("\n").split("\n")
WORDMARK_WIDTH = max(map(len, WORDMARK))
AP_COLUMN = 59
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def wanted(stream, env=None) -> bool:
    """Is a person watching this stream on a terminal that can redraw a line?"""
    env = os.environ if env is None else env
    try:
        return stream.isatty() and env.get("TERM", "dumb") != "dumb"
    except (AttributeError, ValueError):
        return False


def sweep(text: str, tick: int) -> str:
    """`text` with one letter capitalised. The capital moves one letter per tick and only
    lands on lowercase letters, so it never seems to pause on a space or a full stop."""
    text = text[:1].lower() + text[1:]
    spots = [i for i, ch in enumerate(text) if ch.islower() and len(ch.upper()) == 1]
    if not spots:
        return text
    i = spots[tick % len(spots)]
    return text[:i] + text[i].upper() + text[i + 1:]


def wordmark(columns: int, color: bool = True) -> str:
    """The wordmark with a blue AP, or just the name where the art would wrap."""
    if columns < WORDMARK_WIDTH:
        rows, cut = ["GhostAP"], len("Ghost")
    else:
        rows, cut = WORDMARK, AP_COLUMN
    if not color:
        return "\n".join(rows)
    return "\n".join(f"{row[:cut - i]}\x1b[{BRIGHT_BLUE}m{row[cut - i:]}\x1b[0m"
                     for i, row in enumerate(rows))


class Step:
    """One line of work. Leaving the `with` block finishes it: [+] normally, [-] if fail()
    was called or an exception is on its way out."""

    def __init__(self, ui: "Console", text: str):
        self.ui, self.text = ui, _CONTROL.sub(" ", text)
        self.result, self.ok = "complete", True

    def done(self, result: str) -> None:
        self.result, self.ok = result, True

    def fail(self, result: str) -> None:
        self.result, self.ok = result, False

    def __enter__(self) -> "Step":
        try:
            self.ui._begin(self)
        except BaseException:       # a signal landed here: don't leave the line spinning
            self.ui._halt()
            raise
        return self

    def __exit__(self, kind, exc, tb) -> bool:
        if kind is not None:
            stopped = kind is KeyboardInterrupt or kind.__name__ == "Interrupted"
            self.fail("interrupted" if stopped else "failed")
        self.ui._end(self)
        return False


class Console:
    def __init__(self, stream, env=None):
        env = os.environ if env is None else env
        self.color = not env.get("NO_COLOR")
        # A separate handle, so that making it non-blocking doesn't affect the shell's own.
        self.fd = os.open(os.ttyname(stream.fileno()),
                          os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
        self.patience = PATIENCE
        self.lock = threading.RLock()
        self.active: Step | None = None
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.started = 0.0
        self.tick = 0

    # ---- what callers use ----

    def step(self, text: str) -> Step:
        return Step(self, text)

    def line(self, mark: str, color: str, text: str) -> None:
        """A permanent line. If a step is being drawn, it goes above it."""
        with self.lock:
            self._write(f"\r\x1b[K{self._tag(mark, color)} {text}\n", self.patience)

    def banner(self) -> None:
        with self.lock:
            self._write(f"\n{wordmark(self._columns(), self.color)}\n\n", self.patience)

    def close(self) -> None:
        self._halt()
        with self.lock:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None

    # ---- drawing ----

    def _begin(self, step: Step) -> None:
        self._halt()
        self.active, self.started, self.tick = step, time.monotonic(), 0
        self.stop = threading.Event()
        self._draw()
        thread = threading.Thread(target=self._animate, args=(self.stop,), daemon=True)
        # A new thread inherits the signal mask, so mask first: no gap for one to slip into.
        old = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
        try:
            thread.start()
            self.thread = thread
        except RuntimeError:        # out of threads: the line just stands still
            self.thread = None
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)

    def _end(self, step: Step) -> None:
        self._halt()
        mark, color = ("+", GREEN) if step.ok else ("-", RED)
        self.line(mark, color, f"{step.text}... {step.result}")

    def _halt(self) -> None:
        self.stop.set()
        try:
            if self.thread is not None:
                self.thread.join()
        finally:
            self.thread = self.active = None

    def _animate(self, stop: threading.Event) -> None:
        while not stop.wait(FRAME):
            self.tick += 1
            self._draw()

    def _draw(self) -> None:
        with self.lock:
            if self.active is None or self.fd is None:
                return
            elapsed = int(time.monotonic() - self.started)
            tail = f"... {SPINNER[self.tick % len(SPINNER)]}"
            if elapsed >= SHOW_SECONDS_AFTER:
                tail += f" {elapsed}s"
            # A line that wraps can't be redrawn in place, and phone terminals are narrow.
            room = max(self._columns() - 1 - len("[*] ") - len(tail), 0)
            text = sweep(self.active.text[:room], self.tick)
            self._write(f"\r\x1b[K{self._tag('*', BLUE)} {text}{tail}", 0)

    def _columns(self) -> int:
        try:
            return os.get_terminal_size(self.fd).columns or 80
        except OSError:
            return 80

    def _tag(self, mark: str, color: str) -> str:
        return f"\x1b[1;{color}m[{mark}]\x1b[0m" if self.color else f"[{mark}]"

    def _write(self, text: str, patience: float) -> None:
        """Best effort, bounded in time. Losing decoration is fine; stalling a network
        switch because nobody is reading the terminal is not."""
        data = text.encode(errors="replace")
        deadline = time.monotonic() + patience
        while data and self.fd is not None:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    if patience:
                        self.patience = 0   # nobody is reading: don't wait again ...
                    return
                select.select([], [self.fd], [], left)
            except OSError:                 # the terminal is gone for good
                os.close(self.fd)
                self.fd = None
                return
        self.patience = PATIENCE            # ... until something gets through


class LogHandler(logging.Handler):
    """Log records for someone watching a terminal: the commands being run are left out
    (the log file has them, and so does --verbose), and so is routine detail while a step
    is already saying what's going on. Warnings and errors always show."""

    def __init__(self, ui: Console):
        super().__init__()
        self.ui = ui

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
            if record.levelno >= logging.ERROR:
                self.ui.line("-", RED, text)
            elif record.levelno >= logging.WARNING:
                self.ui.line("!", YELLOW, text)
            elif self.ui.active is None and not text.startswith("$ "):
                self.ui.line("*", BLUE, text)
        except Exception:       # noqa: BLE001 - decoration must never break the work
            self.handleError(record)
