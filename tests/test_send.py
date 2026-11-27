"""Tests for POST /send. Input goes only to run_test_* tmux sessions."""

import http.client
import subprocess
import time
import unittest
from urllib.parse import urlencode

from tmux_web import server
from test_running import TEST_TOKEN, TmuxServerCase

SESSION = "run_test_send"


class SendTest(TmuxServerCase):
    def setUp(self):
        super().setUp()
        # cat -v shows control keys; -icanon is not used, so Enter completes a line.
        self.start_session(SESSION, "cat -v")
        self.start_server()
        time.sleep(0.5)

    def request(self, method, path, body=None, headers=None, token=TEST_TOKEN, **query):
        if token:
            query["key"] = token
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.putrequest(method, f"{path}?{urlencode(query)}")
        if headers is None:
            headers = {} if body is None else {"Content-Length": str(len(body))}
        for header, value in headers.items():
            connection.putheader(header, value)
        connection.endheaders(body.encode() if body else None)
        response = connection.getresponse()
        return response.status, response.read().decode()

    def send(self, name=SESSION, **fields):
        return self.request("POST", "/send", urlencode(fields), name=name)[0]

    def screen(self):
        time.sleep(0.3)
        output = subprocess.run(
            ["tmux", "capture-pane", "-p", "-J", "-t", f"={SESSION}:"],
            capture_output=True, text=True, check=True,
        ).stdout
        # tmux pads every line to the pane width; the padding is not part of the text.
        return "\n".join(line.rstrip() for line in output.split("\n"))

    def test_text_is_literal_and_enter_submits(self):
        text = "-n Enter $(id) `x` 'q' \"d\" ก;"
        self.assertEqual(self.send(text=text), 204)
        # Not submitted yet: only the terminal echo is on screen.
        self.assertEqual(self.screen().count(text), 1)
        self.assertEqual(self.send(key="Enter"), 204)
        # cat -v prints the line back, with non-ASCII shown as M- sequences.
        self.assertEqual(self.screen().count("-n Enter $(id) `x` 'q' \"d\""), 2)
        self.assertEqual(self.screen().split("\n")[0], text)

    def test_trailing_semicolons(self):
        for text in (";", "a;", "b\\;"):
            with self.subTest(text):
                self.assertEqual(self.send(text=text, key="Enter"), 204)
                self.assertIn(f"{text}\n{text}\n", self.screen())

    def test_every_allowed_key(self):
        for key in ("Enter", "Escape", "Tab", "BSpace", "Up", "Down", "Left", "Right", "y", "n", "C-c"):
            with self.subTest(key):
                self.assertEqual(self.send(key=key), 204)

    def test_bad_input(self):
        for fields in ({}, {"key": "C-d"}, {"key": "enter"}, {"text": "a\0b"}):
            with self.subTest(fields):
                self.assertEqual(self.send(**fields), 400)
        self.assertEqual(self.send(name="bad name", key="y"), 400)
        self.assertEqual(self.screen().strip(), "")

    def test_text_length(self):
        self.assertEqual(self.send(text="\U0001f600" * 1000), 204)
        self.assertEqual(self.send(text="a" * 1001), 413)

    def test_body_size_headers(self):
        self.assertEqual(self.request("POST", "/send", headers={}, name=SESSION)[0], 411)
        too_big = {"Content-Length": str(server.MAX_SEND_BODY + 1)}
        self.assertEqual(self.request("POST", "/send", headers=too_big, name=SESSION)[0], 413)
        bad = {"Content-Length": "-1"}
        self.assertEqual(self.request("POST", "/send", headers=bad, name=SESSION)[0], 400)

    def test_missing_session_and_prefix_are_404(self):
        self.assertEqual(self.send(name="run_test_missing", key="y"), 404)
        self.assertEqual(self.send(name="run_test_sen", key="y"), 404)

    def test_dashboard_is_403(self):
        # Tab is harmless should the guard ever fail.
        self.assertEqual(self.send(name=server.DASHBOARD_SESSION, key="Tab"), 403)

    def test_without_token_is_403(self):
        for token in ("", "wrong"):
            with self.subTest(token):
                status, _ = self.request("POST", "/send", "key=y", token=token, name=SESSION)
                self.assertEqual(status, 403)
        self.assertEqual(self.screen().strip(), "")

    def test_non_post_is_405(self):
        for method in ("GET", "HEAD", "PUT", "DELETE", "OPTIONS"):
            with self.subTest(method):
                self.assertEqual(self.request(method, "/send", name=SESSION)[0], 405)

    def test_session_page_controls(self):
        status, body = self.request("GET", "/session", name=SESSION)
        self.assertEqual(status, 200)
        for part in ('id="send-form"', 'maxlength="1000"', "fetch(sendUrl", "post({ key: 'Enter' })", "new EventSource(streamUrl)"):
            self.assertIn(part, body)
        for key in server.KEYS:
            self.assertIn(f'data-key="{key}"', body)
        self.start_session(server.DASHBOARD_SESSION, "cat")  # on the private tmux socket
        status, body = self.request("GET", "/session", name=server.DASHBOARD_SESSION)
        self.assertEqual(status, 200)
        self.assertNotIn('id="send-form"', body)

    def test_delete_refusals(self):
        self.start_session(server.DASHBOARD_SESSION, "cat")  # on the private tmux socket

        def kill(name, **kwargs):
            return self.request("POST", "/kill", urlencode({"name": name}), **kwargs)[0]

        self.assertEqual(kill(server.DASHBOARD_SESSION), 403)
        for name in ("run_test_missing", "run_test_sen", "bad name"):
            with self.subTest(name):
                self.assertEqual(kill(name), 404)
        self.assertEqual(kill(SESSION, token="wrong"), 403)
        _, body = self.request("GET", "/")
        self.assertIn(f'aria-label="Delete {SESSION}"', body)
        self.assertNotIn(f'aria-label="Delete {server.DASHBOARD_SESSION}"', body)


if __name__ == "__main__":
    unittest.main()
