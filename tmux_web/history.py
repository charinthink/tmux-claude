"""Scrollback for tmux panes that keep none.

Claude Code redraws its screen in place, so tmux keeps no history for its panes. For a
watched session, `tmux pipe-pane` copies the pane's raw output to a log file. This module
replays that output into a small virtual screen and keeps the lines that scroll off the
top, so the session page can scroll back. Standard library only.
"""

import codecs
import os
import re
import shlex
import threading
import unicodedata
from collections import deque

MAX_LINES = 2000  # history lines kept per session
MAX_LOG_BYTES = 8 * 1024 * 1024  # the log is emptied once it grows past this
MAX_READ = 1024 * 1024  # at most this much of an old log is replayed in one update
CHUNK = 256 * 1024
MAX_PENDING = 1024  # longest unfinished escape sequence kept between reads

# A complete escape sequence: CSI, OSC (ended by BEL or ST), or a two-byte escape.
ESC_COMPLETE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-Z\\^_`a-z{|}~]"
)
TOKEN = re.compile(
    r"\x1b\[(?P<params>[0-?]*)[ -/]*(?P<final>[@-~])"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-Z\\^_`a-z{|}~]"
    r"|(?P<ctl>[\x00-\x1f\x7f])"
    r"|(?P<text>[^\x00-\x1f\x7f\x1b]+)"
)


def _split_pending(text):
    """Keep an escape sequence that is cut off at the end of this read for the next one."""
    start = text.rfind("\x1b")
    if start < 0 or ESC_COMPLETE.match(text, start):
        return text, ""
    return text[:start], text[start:]


def char_width(ch):
    if ch < "\x7f":
        return 1
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _row_text(row):
    return "".join(row).rstrip()


class Screen:
    """Enough of a VT100/xterm screen to replay Claude Code's output."""

    def __init__(self, cols=80, rows=24):
        self.cols, self.rows = cols, rows
        self.history = deque(maxlen=MAX_LINES)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = ""
        self.alt = None  # (grid, row, col) of the main screen while the alternate one shows
        self.grid = self._blank()
        self.row = self.col = 0
        self.saved = (0, 0)

    def _blank_row(self):
        return [" "] * self.cols

    def _blank(self):
        return [self._blank_row() for _ in range(self.rows)]

    def resize(self, cols, rows):
        if (cols, rows) != (self.cols, self.rows):
            self.cols, self.rows = max(1, cols), max(1, rows)
            self.grid = self._blank()
            self.row = min(self.row, self.rows - 1)
            self.col = min(self.col, self.cols - 1)

    def feed(self, data):
        text, self.pending = _split_pending(self.pending + self.decoder.decode(data))
        if len(self.pending) > MAX_PENDING:
            self.pending = ""
        for m in TOKEN.finditer(text):
            if m.group("final"):
                self._csi(m.group("params"), m.group("final"))
            elif m.group("ctl"):
                self._control(m.group("ctl"))
            elif m.group("text"):
                self._write(m.group("text"))
            else:
                self._escape(m.group(0))

    def _write(self, s):
        for ch in s:
            width = char_width(ch)
            if width == 0:  # a combining mark belongs to the character before it
                if self.col > 0:
                    row = self.grid[self.row]
                    i = self.col - 1
                    while i > 0 and row[i] == "":  # second half of a wide character
                        i -= 1
                    row[i] += ch
                continue
            width = min(width, self.cols)
            if self.col + width > self.cols:
                self._linefeed()
                self.col = 0
            row = self.grid[self.row]
            row[self.col] = ch
            if width == 2:
                row[self.col + 1] = ""
            self.col += width

    def _control(self, c):
        if c == "\r":
            self.col = 0
        elif c in "\n\x0b\x0c":
            self._linefeed()
        elif c == "\b":
            self.col = max(0, self.col - 1)
        elif c == "\t":
            self.col = min(self.cols - 1, (self.col // 8 + 1) * 8)
        # BEL, SO, SI and the rest are ignored.

    def _linefeed(self):
        if self.row < self.rows - 1:
            self.row += 1
            return
        top = self.grid.pop(0)
        self.grid.append(self._blank_row())
        if self.alt is None:  # the main screen only; the alternate screen is not history
            self.history.append(_row_text(top))

    def _csi(self, params, final):
        private = params[:1] in ("?", "<", "=", ">")
        raw = params.lstrip("?<=>")
        nums = [int(p) if p.isdigit() else 0 for p in raw.split(";")] if raw else []

        def arg(i, default=1):
            value = nums[i] if i < len(nums) else 0
            return value or default

        if final == "A":
            self.row = max(0, self.row - arg(0))
        elif final == "B":
            self.row = min(self.rows - 1, self.row + arg(0))
        elif final == "C":
            self.col = min(self.cols - 1, self.col + arg(0))
        elif final == "D":
            self.col = max(0, self.col - arg(0))
        elif final == "E":
            self.row, self.col = min(self.rows - 1, self.row + arg(0)), 0
        elif final == "F":
            self.row, self.col = max(0, self.row - arg(0)), 0
        elif final == "G":
            self.col = min(self.cols - 1, arg(0) - 1)
        elif final == "d":
            self.row = min(self.rows - 1, arg(0) - 1)
        elif final in ("H", "f"):
            self.row = min(self.rows - 1, arg(0) - 1)
            self.col = min(self.cols - 1, arg(1) - 1)
        elif final == "J":
            self._erase_display(nums[0] if nums else 0)
        elif final == "K":
            self._erase_line(nums[0] if nums else 0)
        elif final in ("L", "M"):
            self._insert_delete_lines(final, arg(0))
        elif final in ("@", "P", "X"):
            self._edit_chars(final, arg(0))
        elif final == "s":
            self.saved = (self.row, self.col)
        elif final == "u":
            self.row, self.col = self.saved
        elif final in ("h", "l") and private:
            for n in nums:
                if n in (47, 1047, 1049):
                    if final == "h":
                        self._enter_alt()
                    else:
                        self._leave_alt()

    def _erase_line(self, mode):
        row = self.grid[self.row]
        if mode == 0:
            span = range(self.col, self.cols)
        elif mode == 1:
            span = range(0, min(self.col + 1, self.cols))
        else:
            span = range(self.cols)
        for i in span:
            row[i] = " "

    def _erase_display(self, mode):
        if mode == 3:
            return  # clears tmux's scrollback; the history kept here stays
        if mode == 2:
            for r in range(self.rows):
                self.grid[r] = self._blank_row()
            return
        if mode == 1:
            for r in range(self.row):
                self.grid[r] = self._blank_row()
            self._erase_line(1)
        else:
            self._erase_line(0)
            for r in range(self.row + 1, self.rows):
                self.grid[r] = self._blank_row()

    def _insert_delete_lines(self, final, n):
        for _ in range(min(n, self.rows - self.row)):
            if final == "L":
                self.grid.insert(self.row, self._blank_row())
                self.grid.pop()
            else:
                self.grid.pop(self.row)
                self.grid.append(self._blank_row())

    def _edit_chars(self, final, n):
        row = self.grid[self.row]
        col = min(self.col, self.cols - 1)
        n = min(n, self.cols - col)
        if final == "@":
            row[col:col] = [" "] * n
            del row[self.cols:]
        elif final == "P":
            del row[col:col + n]
            row.extend([" "] * n)
        else:
            row[col:col + n] = [" "] * n

    def _enter_alt(self):
        if self.alt is None:
            self.alt = (self.grid, self.row, self.col)
            self.grid = self._blank()
            self.row = self.col = 0

    def _leave_alt(self):
        if self.alt is not None:
            self.grid, self.row, self.col = self.alt
            self.alt = None

    def _escape(self, seq):
        if seq == "\x1b7":
            self.saved = (self.row, self.col)
        elif seq == "\x1b8":
            self.row, self.col = self.saved
        elif seq == "\x1bD":
            self._linefeed()
        elif seq == "\x1bE":
            self.col = 0
            self._linefeed()
        elif seq == "\x1bM":
            if self.row > 0:
                self.row -= 1
            else:
                self.grid.insert(0, self._blank_row())
                self.grid.pop()
        elif seq == "\x1bc":
            self.grid = self._blank()
            self.row = self.col = 0
            self.alt = None


def log_dir():
    """Where the logs go. TMUX_WEB_HISTORY_DIR overrides the default (the tests use it)."""
    return os.environ.get("TMUX_WEB_HISTORY_DIR") or os.path.expanduser(
        "~/.local/state/tmux-web/history"
    )


class _Watch:
    def __init__(self):
        self.offset = 0
        self.screen = Screen()


_lock = threading.Lock()
_watched = {}  # session name -> _Watch


def watch(name, run):
    """Start keeping the history of a session by piping its output to a log. Safe to repeat.

    run(*args) runs tmux and returns a CompletedProcess.
    """
    with _lock:
        _watched.setdefault(name, _Watch())
        os.makedirs(log_dir(), mode=0o700, exist_ok=True)
        # "pipe-pane -o" would close a pipe that is already open, so check first.
        pane = run("display-message", "-p", "-t", f"={name}:", "#{pane_pipe}")
        if pane.returncode == 0 and pane.stdout.strip() == "0":
            log = shlex.quote(os.path.join(log_dir(), f"{name}.log"))
            run("pipe-pane", "-t", f"={name}:", f"umask 077; exec cat >> {log}")


def update(name, run):
    """Replay the output written since the last call; return the history, oldest first."""
    with _lock:
        watched = _watched.get(name)
        if watched is None:
            return []
        size_out = run("display-message", "-p", "-t", f"={name}:", "#{pane_width} #{pane_height}")
        parts = size_out.stdout.split()
        if size_out.returncode == 0 and len(parts) == 2 and all(p.isdigit() for p in parts):
            watched.screen.resize(int(parts[0]), int(parts[1]))
        path = os.path.join(log_dir(), f"{name}.log")
        try:
            size = os.path.getsize(path)
        except OSError:
            return list(watched.screen.history)
        if size < watched.offset:  # the log was emptied
            watched.offset = 0
        if size - watched.offset > MAX_READ:  # far behind: replay only the newest part
            watched.offset = size - MAX_READ
        if size > watched.offset:
            with open(path, "rb") as f:
                f.seek(watched.offset)
                data = f.read(size - watched.offset)
            watched.offset += len(data)
            for start in range(0, len(data), CHUNK):
                watched.screen.feed(data[start:start + CHUNK])
        if size >= MAX_LOG_BYTES and watched.offset >= size:
            os.truncate(path, 0)  # the history is kept in memory; the file only has to stay small
            watched.offset = 0
        return list(watched.screen.history)
