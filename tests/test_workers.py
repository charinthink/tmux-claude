"""Tests for worker validation and the worker registry file. No tmux needed."""

import json
import os
import stat
import tempfile
import http.client
import http.server
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

from test_running import TEST_TOKEN, TmuxServerCase
from tmux_web import workers


class ParseWorkerTest(unittest.TestCase):
    def test_valid_worker_is_parsed(self):
        worker = workers.parse_worker("127.0.0.1", "8080", "abc")
        self.assertEqual(worker["host"], "127.0.0.1")
        self.assertEqual(worker["port"], 8080)
        self.assertIsInstance(worker["port"], int)
        self.assertEqual(worker["key"], "abc")

    def test_host_must_be_ip_literal(self):
        for host in ["example.com", "http://1.2.3.4", "1.2.3.4/x"]:
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    workers.parse_worker(host, "8080", "abc")

    def test_unspecified_and_multicast_hosts_are_rejected(self):
        for host in ["0.0.0.0", "224.0.0.1"]:
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    workers.parse_worker(host, "8080", "abc")

    def test_bad_ports_are_rejected(self):
        for port in ["0", "65536", "abc", "-1"]:
            with self.subTest(port=port):
                with self.assertRaises(ValueError):
                    workers.parse_worker("127.0.0.1", port, "abc")

    def test_bad_keys_are_rejected(self):
        for key in ["", "a b"]:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    workers.parse_worker("127.0.0.1", "8080", key)


class WorkerIdTest(unittest.TestCase):
    def test_id_is_stable_for_host_and_port(self):
        self.assertEqual(
            workers.worker_id("127.0.0.1", 8080),
            workers.worker_id("127.0.0.1", 8080),
        )
        self.assertNotEqual(
            workers.worker_id("127.0.0.1", 8080),
            workers.worker_id("127.0.0.1", 8081),
        )
        self.assertEqual(len(workers.worker_id("127.0.0.1", 8080)), 12)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "workers.json")

    def worker(self, host="127.0.0.1", port="8080", key="abc"):
        return workers.parse_worker(host, port, key)

    def test_missing_file_lists_nothing(self):
        self.assertEqual(workers.Registry(self.path).list(), [])

    def test_corrupt_file_lists_nothing(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(workers.Registry(self.path).list(), [])

    def test_add_persists_and_returns_id(self):
        registry = workers.Registry(self.path)
        worker_key = registry.add(self.worker())
        self.assertEqual(worker_key, workers.worker_id("127.0.0.1", 8080))

        reloaded = workers.Registry(self.path).list()
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded[0]["id"], worker_key)
        self.assertEqual(reloaded[0]["host"], "127.0.0.1")
        self.assertEqual(reloaded[0]["port"], 8080)
        self.assertEqual(reloaded[0]["key"], "abc")

    def test_file_is_mode_600(self):
        workers.Registry(self.path).add(self.worker())
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_readding_same_host_port_replaces_key(self):
        registry = workers.Registry(self.path)
        registry.add(self.worker(key="old"))
        registry.add(self.worker(key="new"))
        entries = workers.Registry(self.path).list()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["key"], "new")

    def test_remove_deletes_entry(self):
        registry = workers.Registry(self.path)
        first = registry.add(self.worker(port="8080"))
        second = registry.add(self.worker(port="8081"))
        registry.remove(first)
        remaining = workers.Registry(self.path).list()
        self.assertEqual([e["id"] for e in remaining], [second])

    def test_file_contains_plain_json_list(self):
        workers.Registry(self.path).add(self.worker())
        with open(self.path) as f:
            data = json.load(f)
        self.assertEqual(data, [{"host": "127.0.0.1", "port": 8080, "key": "abc"}])


class WorkerClientTest(unittest.TestCase):
    KEY = "K-1"

    @classmethod
    def setUpClass(cls):
        key = cls.KEY

        class Stub(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                if parse_qs(url.query).get("key") != [key]:
                    self.send_error(403)
                    return
                if url.path == "/":
                    body = (
                        f'<a href="/session?name=a&amp;key={key}">a</a>'
                        f'<a href="/session?name=b&amp;key={key}">b</a>'
                        f'<a href="/session?name=a&amp;key={key}">a</a>'
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == "/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'data: "hi"\n\n')
                else:
                    self.send_error(404)

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.worker = {
            "host": "127.0.0.1",
            "port": cls.server.server_address[1],
            "key": key,
        }

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_list_sessions_returns_names_in_page_order_without_duplicates(self):
        self.assertEqual(workers.list_sessions(self.worker), ["a", "b"])

    def test_list_sessions_with_wrong_key_raises_oserror(self):
        with self.assertRaises(OSError):
            workers.list_sessions(dict(self.worker, key="nope"))

    def test_open_stream_yields_first_sse_line(self):
        conn, resp = workers.open_stream(self.worker, "a")
        self.addCleanup(conn.close)
        self.assertEqual(resp.readline(), b'data: "hi"\n')

    def test_open_stream_with_wrong_key_raises_oserror(self):
        with self.assertRaises(OSError):
            workers.open_stream(dict(self.worker, key="nope"), "a")

    def test_open_stream_rejects_bad_name(self):
        with self.assertRaises(ValueError):
            workers.open_stream(self.worker, "bad name!")


class WorkersRoutesTest(TmuxServerCase):
    """Manager server: the worker list lives in the file named by WORKERS_FILE."""

    KEY = "wk-leak-check"

    def setUp(self):
        super().setUp()
        self.workers_file = os.path.join(self.tmp, "workers.json")
        env = mock.patch.dict(os.environ, WORKERS_FILE=self.workers_file)
        env.start()
        self.addCleanup(env.stop)
        self.start_server()

    def open(self, path, form=None, key=TEST_TOKEN):
        url = f"http://127.0.0.1:{self.port}{path}"
        if key is not None:
            url += ("&" if "?" in url else "?") + urlencode({"key": key})
        data = urlencode(form).encode() if form is not None else None
        with urllib.request.urlopen(url, data=data, timeout=10) as resp:
            return resp.read().decode()

    def stored(self):
        if not os.path.exists(self.workers_file):
            return []
        with open(self.workers_file) as f:
            return json.load(f)

    def test_add_lists_and_persists_worker_without_showing_key(self):
        body = self.open("/workers/add", {"host": "127.0.0.1", "port": "9", "key": self.KEY})
        self.assertIn("127.0.0.1:9", body)
        self.assertNotIn(self.KEY, body)
        self.assertEqual(self.stored(), [{"host": "127.0.0.1", "port": 9, "key": self.KEY}])
        self.assertEqual(stat.S_IMODE(os.stat(self.workers_file).st_mode), 0o600)

    def test_invalid_worker_gets_400_and_is_not_stored(self):
        for form in [
            {"host": "example.com", "port": "9", "key": "k"},
            {"host": "127.0.0.1", "port": "70000", "key": "k"},
        ]:
            with self.subTest(form=form):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self.open("/workers/add", form)
                self.assertEqual(cm.exception.code, 400)
        self.assertEqual(self.stored(), [])

    def test_remove_deletes_worker_and_unknown_id_is_404(self):
        self.open("/workers/add", {"host": "127.0.0.1", "port": "9", "key": self.KEY})
        wid = workers.worker_id("127.0.0.1", 9)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.open("/workers/remove", {"id": "000000000000"})
        self.assertEqual(cm.exception.code, 404)
        body = self.open("/workers/remove", {"id": wid})
        self.assertNotIn("127.0.0.1:9", body)
        self.assertEqual(self.stored(), [])

    def test_workers_page_requires_key(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.open("/workers", key=None)
        self.assertEqual(cm.exception.code, 403)

    def test_home_page_links_to_workers(self):
        body = self.open("/")
        self.assertIn("/workers?" + urlencode({"key": TEST_TOKEN}), body)


class WorkerViewTest(TmuxServerCase):
    """Manager server shows and relays a real worker server, started here."""

    WORKER_TOKEN = "worker-token"

    def setUp(self):
        super().setUp()
        self.start_session("run_test_wk_a", "cat")
        self.start_server(token_file=os.path.join(self.tmp, "worker.txt"), token=self.WORKER_TOKEN)
        self.worker_port = self.port
        manager_file = os.path.join(self.tmp, "workers.json")
        with mock.patch.dict(os.environ, WORKERS_FILE=manager_file):
            self.start_server()
        self.wid = workers.worker_id("127.0.0.1", self.worker_port)
        self.add_worker(self.WORKER_TOKEN)

    def open(self, path, params=None, form=None, key=TEST_TOKEN):
        query = dict(params or {})
        if key is not None:
            query["key"] = key
        url = f"http://127.0.0.1:{self.port}{path}?{urlencode(query)}"
        data = urlencode(form).encode() if form is not None else None
        return urllib.request.urlopen(url, data=data, timeout=10)

    def body(self, path, params=None):
        with self.open(path, params) as resp:
            return resp.read().decode()

    def add_worker(self, key):
        form = {"host": "127.0.0.1", "port": str(self.worker_port), "key": key}
        with self.open("/workers/add", form=form) as resp:
            resp.read()

    def test_worker_page_lists_sessions_without_worker_key(self):
        body = self.body("/worker", {"id": self.wid})
        self.assertIn("run_test_wk_a", body)
        self.assertIn("/worker/session?", body)
        self.assertNotIn(self.WORKER_TOKEN, body)

    def test_session_page_streams_from_manager_without_worker_key(self):
        body = self.body("/worker/session", {"id": self.wid, "name": "run_test_wk_a"})
        self.assertIn("/worker/stream?", body)
        self.assertNotIn(self.WORKER_TOKEN, body)

    def test_stream_relays_worker_sse(self):
        found = None
        with self.open("/worker/stream", {"id": self.wid, "name": "run_test_wk_a"}) as resp:
            self.assertEqual(resp.headers.get_content_type(), "text/event-stream")
            for _ in range(40):
                line = resp.readline()
                if not line or line.startswith(b"data: "):
                    found = line
                    break
        self.assertTrue(found and found.startswith(b"data: "), found)

    def test_bad_session_name_gets_400(self):
        for path in ["/worker/session", "/worker/stream"]:
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self.open(path, {"id": self.wid, "name": "bad name!"})
                self.assertEqual(cm.exception.code, 400)

    def test_unknown_worker_gets_404(self):
        for path in ["/worker", "/worker/session", "/worker/stream"]:
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self.open(path, {"id": "000000000000", "name": "run_test_wk_a"})
                self.assertEqual(cm.exception.code, 404)

    def test_unreachable_worker_gets_502(self):
        self.add_worker("nope")  # same host:port, wrong key: the worker answers 403
        for path in ["/worker", "/worker/stream"]:
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self.open(path, {"id": self.wid, "name": "run_test_wk_a"})
                self.assertEqual(cm.exception.code, 502)

    def test_new_routes_require_manager_key(self):
        for path in ["/worker", "/worker/session", "/worker/stream"]:
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    self.open(path, {"id": self.wid, "name": "run_test_wk_a"}, key=None)
                self.assertEqual(cm.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
