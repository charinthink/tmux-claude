"""The packaged server: settings, token file, auth, and that the pages need nothing external."""

import os
import re
import stat
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from tmux_web import server
from test_running import TEST_TOKEN, TmuxServerCase


class SettingsTest(unittest.TestCase):
    def test_defaults(self):
        with mock.patch.dict(os.environ, clear=True):
            args = server.parse_args([])
        self.assertEqual((args.host, args.port), ("127.0.0.1", 8088))
        self.assertEqual(args.token_file, "~/.config/tmux-web/token")

    def test_env_fallbacks_and_flags_win(self):
        env = {"HOST": "127.0.0.2", "PORT": "9000", "TOKEN_FILE": "from-env"}
        with mock.patch.dict(os.environ, env, clear=True):
            args = server.parse_args([])
            self.assertEqual((args.host, args.port, args.token_file), ("127.0.0.2", 9000, "from-env"))
            args = server.parse_args(["--host", "127.0.0.1", "--port", "9001", "--token-file", "flag"])
            self.assertEqual((args.host, args.port, args.token_file), ("127.0.0.1", 9001, "flag"))


class ServeTest(TmuxServerCase):
    def get(self, path):
        """Return (status, content type, body)."""
        try:
            response = urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.getcode(), response.headers["Content-Type"], response.read().decode()

    def test_token_pages_and_css(self):
        self.start_session("run_test_install", "cat")
        time.sleep(0.5)
        # No token file yet: the server must create it, and its directory.
        token_file = os.path.join(self.tmp, "config", "token")
        self.start_server(token_file, token=None)
        self.assertEqual(stat.S_IMODE(os.stat(token_file).st_mode), 0o600)
        with open(token_file) as f:
            key = "key=" + f.read().strip()

        self.assertEqual(self.get("/")[0], 403)
        self.assertEqual(self.get("/style.css")[0], 403)
        pages = ""
        for path in ("/?" + key, "/session?name=run_test_install&" + key):
            status, _, body = self.get(path)
            self.assertEqual(status, 200)
            self.assertNotIn("https://", body)
            self.assertNotIn("http://", body)
            pages += body

        href = re.search(r'<link rel="stylesheet" href="([^"]+)"', pages).group(1)
        status, content_type, css = self.get(href)
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/css"), content_type)
        self.assertNotIn("://", css)

        # Every class in the markup, and every class the scripts assign, has a rule.
        used = set(" ".join(re.findall(r'class="([^"]*)"', pages)).split())
        for classes in re.findall(r"setStatus\('[^']*', '([^']*)', '([^']*)'\)", pages):
            used.update(" ".join(classes).split())
        used.discard("dark")  # marks the color scheme only
        selectors = css.replace("\\", "")
        missing = sorted(
            c for c in used if not re.search(r"\." + re.escape(c) + r"(?![\w/-])", selectors)
        )
        self.assertEqual(missing, [])

    def test_streams_send_a_first_event(self):
        self.start_session("run_test_stream", "echo stream-marker; exec cat")
        time.sleep(0.5)
        self.start_server()
        for path, expected in (
            ("/stream?name=run_test_stream&", "stream-marker"),
            ("/list-stream?", "run_test_stream"),
        ):
            url = f"http://127.0.0.1:{self.port}{path}key={TEST_TOKEN}"
            with self.subTest(path), urllib.request.urlopen(url, timeout=10) as response:
                self.assertTrue(response.headers["Content-Type"].startswith("text/event-stream"))
                line = response.readline().decode()
                self.assertTrue(line.startswith("data: "), line)
                self.assertIn(expected, line)


if __name__ == "__main__":
    unittest.main()
