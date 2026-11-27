"""Tests for the session sidebar. Uses only run_test_* tmux sessions."""

import time
import unittest
import urllib.request
from urllib.parse import urlencode

from test_running import TEST_TOKEN, TmuxServerCase
from tmux_web import server


class SidebarTest(TmuxServerCase):
    def setUp(self):
        super().setUp()
        self.start_session("run_test_side_a", "cat")
        self.start_session("run_test_side_b", "cat")
        time.sleep(0.5)
        self.start_server()

    def get(self, path, **query):
        query["key"] = TEST_TOKEN
        url = f"http://127.0.0.1:{self.port}{path}?{urlencode(query)}"
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.read().decode()

    def test_home_lists_sessions_in_sidebar(self):
        body = self.get("/")
        self.assertIn('<nav aria-label="Sessions"', body)
        for name in ("run_test_side_a", "run_test_side_b"):
            self.assertIn(f'href="/session?name={name}&amp;key={TEST_TOKEN}"', body,
                          f"no sidebar link for {name}")
        self.assertNotIn('aria-current="page"', body)
        self.assertIn('class="card-link', body)  # the whole card links to its session

    def test_session_page_marks_current(self):
        body = self.get("/session", name="run_test_side_a")
        self.assertIn('<nav aria-label="Sessions"', body)
        self.assertIn(f'href="/session?name=run_test_side_a&amp;key={TEST_TOKEN}"', body)
        self.assertIn(f'href="/session?name=run_test_side_b&amp;key={TEST_TOKEN}"', body)
        nav = body.split('<nav aria-label="Sessions"')[1].split("</nav>")[0]
        self.assertEqual(nav.count('aria-current="page"'), 1)
        for chunk in nav.split("<a "):
            if "name=run_test_side_a" in chunk:
                self.assertIn('aria-current="page"', chunk)
            elif "name=run_test_side_b" in chunk:
                self.assertNotIn('aria-current="page"', chunk)


class RenderSidebarTest(unittest.TestCase):
    def test_invalid_names_skipped_and_current_marked(self):
        result = server.render_sidebar([("a<b", "1", "x"), ("ok_1", "1", "x")], "ok_1", "TOK")
        self.assertNotIn("a<b", result)
        self.assertIn('href="/session?name=ok_1&amp;key=TOK"', result)
        self.assertIn('aria-current="page"', result)


if __name__ == "__main__":
    unittest.main()
