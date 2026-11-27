"""Tests for the Running tag. The live check uses only run_test_* tmux sessions."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

from tmux_web import server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOOTER = "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt · ← for agents"
IDLE_SCREEN = "❯ \n" + "─" * 40 + "\n  ⏵⏵ auto mode on (shift+tab to cycle)"
TEST_TOKEN = "running-test-token"


class IsBusyTest(unittest.TestCase):
    def test_shell_is_not_busy(self):
        self.assertFalse(server.is_busy("zsh", FOOTER))

    def test_other_command_is_busy(self):
        self.assertTrue(server.is_busy("cat", ""))

    def test_claude_with_footer_is_busy(self):
        self.assertTrue(server.is_busy("claude", "output\n" + FOOTER + "\n\n\n"))

    def test_claude_idle_prompt_is_not_busy(self):
        self.assertFalse(server.is_busy("claude", IDLE_SCREEN))

    def test_version_command_with_footer_is_busy(self):
        self.assertTrue(server.is_busy("2.1.332", FOOTER))

    def test_footer_above_last_15_lines_is_ignored(self):
        self.assertFalse(server.is_busy("claude", FOOTER + "\nline" * 15))


class TmuxServerCase(unittest.TestCase):
    """Helpers: run_test_* sessions on a private tmux server, and a server with a test token."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        # A private tmux socket: the user's own sessions are never listed or touched.
        env = mock.patch.dict(os.environ, TMUX_TMPDIR=self.tmp, TMUX_WEB_HISTORY_DIR=os.path.join(self.tmp, "history"))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)

    def start_session(self, name, command):
        subprocess.run(["tmux", "new-session", "-d", "-s", name, command], check=True)
        # Registered only after creation, so an existing session is never killed.
        self.addCleanup(
            subprocess.run, ["tmux", "kill-session", "-t", f"={name}"], capture_output=True
        )

    def start_server(self, token_file=None, token=TEST_TOKEN):
        """Start the packaged server on a free port and set self.port."""
        if token_file is None:
            token_file = os.path.join(self.tmp, "test-token.txt")
        if token:
            with open(token_file, "w") as f:
                f.write(token + "\n")
        process = subprocess.Popen(
            [sys.executable, "-m", "tmux_web", "--host", "127.0.0.1", "--port", "0",
             "--token-file", token_file],
            cwd=ROOT, stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)
        self.addCleanup(process.stdout.close)
        line = process.stdout.readline()
        self.assertIn("Listening", line)
        self.port = int(re.search(r":(\d+)/", line).group(1))


@unittest.skipUnless(os.path.exists("/bin/zsh"), "needs /bin/zsh")
class LiveTest(TmuxServerCase):
    def start_wrapped_claude(self, name, screen):
        """A zsh script runs a stand-in named claude, as the launch scripts do."""
        fake = os.path.join(self.tmp, "claude")
        if not os.path.exists(fake):
            os.symlink("/bin/cat", fake)
        script = os.path.join(self.tmp, name + ".sh")
        with open(script, "w") as f:
            f.write(f"#!/bin/zsh\nprint -r -- '{screen}'\n{fake}\ntrue\n")
        os.chmod(script, 0o700)
        self.start_session(name, script)

    def test_running_tag(self):
        self.start_session("run_test_busy", "cat")
        self.start_session("run_test_idle", "zsh -f")
        self.start_wrapped_claude("run_test_wrapped_busy", "esc to interrupt")
        self.start_wrapped_claude("run_test_wrapped_idle", "ready")
        time.sleep(1)
        self.start_server()
        url = f"http://127.0.0.1:{self.port}/?key={TEST_TOKEN}"
        with urllib.request.urlopen(url, timeout=10) as response:
            body = response.read().decode()
        cards = body.split("<li ")
        for name, busy in (
            ("run_test_busy", True),
            ("run_test_idle", False),
            ("run_test_wrapped_busy", True),
            ("run_test_wrapped_idle", False),
        ):
            with self.subTest(name):
                (card,) = [c for c in cards if f">{name}</h2>" in c]
                self.assertEqual(server.RUNNING_TAG in card, busy)


class ExitedPaneTest(TmuxServerCase):
    """Runs without zsh: the pane's command is a short `sleep`, which then exits."""

    def test_exited_pane_is_not_running(self):
        # remain-on-exit keeps the pane after its command ends, as the lint runs do.
        # The short sleep lets set-option land before the session would close.
        subprocess.run(
            ["tmux", "new-session", "-d", "-s", "run_test_exited", "sleep 0.3",
             ";", "set-option", "-t", "=run_test_exited:", "remain-on-exit", "on"],
            check=True,
        )
        self.addCleanup(
            subprocess.run, ["tmux", "kill-session", "-t", "=run_test_exited"], capture_output=True
        )
        time.sleep(1)
        dead = subprocess.run(
            ["tmux", "display-message", "-p", "-t", "=run_test_exited:", "#{pane_dead}"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(dead, "1")
        self.start_server()
        url = f"http://127.0.0.1:{self.port}/?key={TEST_TOKEN}"
        with urllib.request.urlopen(url, timeout=10) as response:
            body = response.read().decode()
        (card,) = [c for c in body.split("<li ") if ">run_test_exited</h2>" in c]
        self.assertNotIn(server.RUNNING_TAG, card)


def fake_tmux_output(stdout):
    return mock.patch.object(
        server, "tmux", return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
    )


class ListSessionsOrderTest(unittest.TestCase):
    def test_newest_session_comes_first(self):
        out = (
            "old|1|Thu Nov 26 10:00:00 2026|1795000000\n"
            "new|2|Fri Nov 27 15:00:00 2026|1795769000\n"
            "mid|1|Fri Nov 27 09:00:00 2026|1795760000\n"
        )
        with fake_tmux_output(out):
            self.assertEqual(
                server.list_sessions(),
                [
                    ("new", "2", "Fri Nov 27 15:00:00 2026"),
                    ("mid", "1", "Fri Nov 27 09:00:00 2026"),
                    ("old", "1", "Thu Nov 26 10:00:00 2026"),
                ],
            )

    def test_name_with_pipe_is_kept_whole(self):
        with fake_tmux_output("a|b|3|Fri Nov 27 15:00:00 2026|1795769000\n"):
            self.assertEqual(server.list_sessions(), [("a|b", "3", "Fri Nov 27 15:00:00 2026")])

    def test_no_tmux_server_gives_empty_list(self):
        with mock.patch.object(
            server, "tmux", return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="")
        ):
            self.assertEqual(server.list_sessions(), [])


class ForegroundCommandsTest(unittest.TestCase):
    def test_no_ps_when_no_shell_pane(self):
        with fake_tmux_output("0|/dev/pts/1|vim|work\n"), mock.patch.object(
            server, "claude_ttys", mock.Mock(name="claude_ttys", return_value=set())
        ) as claude_ttys:
            self.assertEqual(server.foreground_commands(), {"work": "vim"})
        claude_ttys.assert_not_called()

    def test_shell_pane_running_claude_reports_claude(self):
        with fake_tmux_output("0|/dev/pts/2|bash|sh\n"), mock.patch.object(
            server, "claude_ttys", mock.Mock(return_value={"pts/2"})
        ) as claude_ttys:
            self.assertEqual(server.foreground_commands(), {"sh": "claude"})
        claude_ttys.assert_called_once()


class HistoryTextTest(unittest.TestCase):
    def test_captures_scrollback_for_the_session(self):
        with fake_tmux_output("") as fake:
            server.history_text("demo")
        args = fake.call_args.args
        self.assertIn("-S", args)
        self.assertIn(f"-{server.SCROLLBACK_LINES}", args)
        self.assertEqual(args[-1], "=demo:")


if __name__ == "__main__":
    unittest.main()
