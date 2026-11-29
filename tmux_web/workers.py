"""Worker validation and the manager's worker registry file.

Pure helpers: no HTTP handling here. Only IP-literal hosts are accepted, so
the manager never resolves names or contacts anything it was not given as an
address.
"""

import hashlib
import http.client
import ipaddress
import json
import os
import re
from urllib.parse import urlencode

NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
PORT_RE = re.compile(r"[0-9]{1,5}")
KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def parse_worker(host, port, key):
    """Validate raw form values and return {"host", "port", "key"}.

    Raises ValueError when any field is unusable.
    """
    host = str(host)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("host must be an IP address")
    if address.is_unspecified or address.is_multicast:
        raise ValueError("host must be a unicast address")

    port = str(port)
    if not PORT_RE.fullmatch(port) or not 1 <= int(port) <= 65535:
        raise ValueError("port must be 1-65535")

    key = str(key)
    if not KEY_RE.fullmatch(key):
        raise ValueError("key must be 1-128 letters, digits, _ or -")

    return {"host": host, "port": int(port), "key": key}


def worker_id(host, port):
    """Stable short id for a host:port pair."""
    return hashlib.sha256(f"{host}:{port}".encode()).hexdigest()[:12]


class Registry:
    """Workers stored as a JSON list of {"host", "port", "key"} in one file."""

    def __init__(self, path):
        self.path = path

    def _load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _save(self, entries):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(entries, f)
        os.replace(tmp, self.path)

    def list(self):
        return [
            {
                "id": worker_id(e["host"], e["port"]),
                "host": e["host"],
                "port": e["port"],
                "key": e["key"],
            }
            for e in self._load()
        ]

    def add(self, worker):
        """Store a worker from parse_worker(); same host:port replaces its key."""
        entries = [
            e
            for e in self._load()
            if (e["host"], e["port"]) != (worker["host"], worker["port"])
        ]
        entries.append(dict(worker))
        self._save(entries)
        return worker_id(worker["host"], worker["port"])

    def remove(self, wid):
        """Drop the worker with this id. Returns False when none matched."""
        entries = self._load()
        kept = [e for e in entries if worker_id(e["host"], e["port"]) != wid]
        if len(kept) == len(entries):
            return False
        self._save(kept)
        return True


SESSION_LINK_RE = re.compile(r'href="/session\?name=([A-Za-z0-9_.-]{1,64})&amp;key=')
STREAM_TIMEOUT = 30


def _request(worker, path, query, timeout):
    """GET path on a worker with its key. Returns (conn, response); raises OSError."""
    conn = http.client.HTTPConnection(worker["host"], worker["port"], timeout=timeout)
    try:
        conn.request("GET", path + "?" + urlencode({**query, "key": worker["key"]}))
        resp = conn.getresponse()
    except (OSError, http.client.HTTPException) as exc:
        conn.close()
        raise OSError(f"worker unreachable: {exc}") from exc
    if resp.status != 200:
        conn.close()
        raise OSError(f"worker returned HTTP {resp.status}")
    return conn, resp


def list_sessions(worker):
    """Session names shown on a worker's home page, in order, without duplicates."""
    conn, resp = _request(worker, "/", {}, timeout=5)
    try:
        page = resp.read(1 << 20).decode("utf-8", "replace")
    finally:
        conn.close()
    names = []
    for name in SESSION_LINK_RE.findall(page):
        if name not in names:
            names.append(name)
    return names


def open_stream(worker, name):
    """Open a worker's SSE stream for one session. Returns (conn, response)."""
    if not NAME_RE.fullmatch(name):
        raise ValueError("invalid session name")
    return _request(worker, "/stream", {"name": name}, timeout=STREAM_TIMEOUT)
