"""Scrollback kept from pane output (tmux_web.history), with and without tmux."""

import http.client
import json
import os
import subprocess
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

from tmux_web import history, server
from test_running import TEST_TOKEN, TmuxServerCase

SESSION = "run_test_hist"


def rows(screen):
    return ["".join(row).rstrip() for row in screen.grid]


class ScreenTest(unittest.TestCase):
    def test_lines_that_scroll_off_go_to_history(self):
        s = history.Screen(10, 3)
        s.feed(b"a\r\nb\r\nc\r\nd\r\n")
        self.assertEqual(list(s.history), ["a", "b"])
        self.assertEqual(rows(s), ["c", "d", ""])

    def test_clear_screen_keeps_history(self):
        s = history.Screen(10, 3)
        s.feed(b"x\r\ny\r\nz\r\nw\r\n\x1b[2J\x1b[3J")
        self.assertEqual(list(s.history), ["x", "y"])
        self.assertEqual(rows(s), ["", "", ""])

    def test_redraw_in_place_adds_no_history(self):
        s = history.Screen(10, 3)
        s.feed(b"line A\r\n\x1b[1A\x1b[2Kredraw")
        self.assertEqual(list(s.history), [])
        self.assertEqual(rows(s)[0], "redraw")

    def test_escape_split_across_reads(self):
        s = history.Screen(10, 3)
        s.feed(b"abc\r\x1b[")
        s.feed(b"2Kxy")
        self.assertEqual(rows(s)[0], "xy")

    def test_wide_and_combining_characters(self):
        s = history.Screen(10, 3)
        s.feed("ก่a中x".encode("utf-8"))
        self.assertEqual(rows(s)[0], "ก่a中x")
        self.assertEqual(s.grid[0][2], "中")
        self.assertEqual(s.grid[0][3], "")
        self.assertEqual(s.grid[0][4], "x")

    def test_alternate_screen_is_not_history(self):
        s = history.Screen(10, 3)
        s.feed(b"main\r\n\x1b[?1049halt1\r\nalt2\r\nalt3\r\nalt4\r\n\x1b[?1049l")
        self.assertEqual(list(s.history), [])
        self.assertEqual(rows(s)[0], "main")

    def test_history_is_capped(self):
        s = history.Screen(10, 3)
        s.feed("".join(f"l{i}\r\n" for i in range(history.MAX_LINES + 500)).encode())
        self.assertEqual(len(s.history), history.MAX_LINES)
        self.assertEqual(s.history[-1], f"l{history.MAX_LINES + 499 - 2}")


class HistoryTmuxTest(TmuxServerCase):
    """A session prints 60 lines, then clears the screen the way Claude Code does."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, TMUX_WEB_HISTORY_DIR=os.path.join(self.tmp, "history"))
        env.start()
        self.addCleanup(env.stop)
        self.gate = os.path.join(self.tmp, "gate")
        script = os.path.join(self.tmp, "print.sh")
        with open(script, "w") as f:
            f.write(
                f"while [ ! -f {self.gate} ]; do sleep 0.05; done\n"
                "i=1\n"
                "while [ $i -le 60 ]; do echo line$i; i=$((i+1)); done\n"
                "printf '\\033[2J\\033[3J'\n"
                "sleep 60\n"
            )
        self.start_session(SESSION, f"sh {script}")

    def wait_for_history(self, wanted="line37", timeout=10):
        deadline = time.time() + timeout
        lines = []
        while time.time() < deadline:
            lines = history.update(SESSION, server.tmux)
            if wanted in lines:
                break
            time.sleep(0.2)
        return lines

    def test_history_survives_clear_that_tmux_forgets(self):
        history.watch(SESSION, server.tmux)
        open(self.gate, "w").close()
        lines = self.wait_for_history()
        tmux_history = subprocess.run(
            ["tmux", "display-message", "-p", "-t", f"={SESSION}:", "#{history_size}"],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(tmux_history, "0")  # tmux kept nothing, so the log is the only copy
        self.assertEqual(lines[0], "line1")
        self.assertEqual(lines[-1], "line37")
        self.assertNotIn("line38", lines)

    def test_watch_does_not_restart_an_open_pipe(self):
        history.watch(SESSION, server.tmux)
        history.watch(SESSION, server.tmux)
        pipe = subprocess.run(
            ["tmux", "display-message", "-p", "-t", f"={SESSION}:", "#{pane_pipe}"],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(pipe, "1")

    def test_live_view_shows_history_above_the_screen(self):
        self.start_server()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", "/session?" + urlencode({"name": SESSION, "key": TEST_TOKEN}))
        self.assertEqual(connection.getresponse().read()[:0], b"")
        open(self.gate, "w").close()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", "/stream?" + urlencode({"name": SESSION, "key": TEST_TOKEN}))
        response = connection.getresponse()
        text, deadline = "", time.time() + 20
        while time.time() < deadline:
            line = response.readline().decode("utf-8", "replace")
            if line.startswith("data: "):
                text = json.loads(line[len("data: "):])
                if "line37" in text.split("\n") and "line60" not in text:
                    break
        shown = text.split("\n")
        self.assertEqual(shown[0], "line1")
        self.assertIn("line37", shown)
        self.assertNotIn("line38", shown)


if __name__ == "__main__":
    unittest.main()
