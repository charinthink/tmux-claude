"""Web view of the local tmux sessions; can type into one or delete it. Standard library only."""

import argparse
import functools
import hmac
import html
import http.client
import json
import os
import re
import secrets
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from tmux_web import history, workers

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8088"
DEFAULT_TOKEN_FILE = "~/.config/tmux-web/token"

NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DASHBOARD_SESSION = "kephom_web_server"  # runs this server; never killed from the page
# The only key names /send passes to tmux, with their button labels.
KEYS = {
    "Enter": "Enter", "Escape": "Esc", "Tab": "Tab", "BSpace": "Backspace",
    "Up": "↑", "Down": "↓", "Left": "←", "Right": "→",
    "C-c": "Ctrl-C", "y": "y", "n": "n",
}
MAX_TEXT = 1000  # characters
# 1000 characters take at most 12000 bytes when percent-encoded.
MAX_SEND_BODY = 16384
# Lines of scrollback sent to the live view. tmux keeps none for alternate-screen apps.
SCROLLBACK_LINES = 2000
SHELLS = {"zsh", "bash", "sh", "fish", "dash"}
# Claude Code shows up as "claude" or as its version number.
CLAUDE_RE = re.compile(r"claude|\d+\.\d+\.\d+")
# CSI sequences, OSC sequences, then any other two/three byte escape.
ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[0-~])"
)


RUNNING_TAG = (
    '<span class="flex items-center gap-1.5 rounded-full bg-emerald-500/10 px-2 py-0.5 text-xs text-emerald-400">'
    '<span aria-hidden="true" class="h-2 w-2 rounded-full bg-emerald-400 animate-pulse"></span>Running</span>'
)
IDLE_TAG = '<span class="rounded-full bg-zinc-800 px-2 py-0.5 text-xs text-zinc-400">Idle</span>'
STATUS_PILL = (
    '<span role="status" class="flex shrink-0 items-center gap-2 rounded-full border '
    'border-zinc-800 bg-zinc-900 px-3 py-1 text-xs font-medium">'
    '<span id="dot" aria-hidden="true" class="h-2 w-2 rounded-full bg-gray-400"></span>'
    '<span id="status" class="text-gray-400">connecting</span></span>'
)
# Status pill and EventSource setup shared by both live pages. Expects streamUrl to be defined.
CONNECT_JS = """
var st = document.getElementById('status');
var dot = document.getElementById('dot');
function setStatus(label, text, color) {
  st.textContent = label;
  st.className = text;
  dot.className = 'h-2 w-2 rounded-full ' + color;
}
var src = new EventSource(streamUrl);
src.onopen = function () { setStatus('live', 'text-emerald-400', 'bg-emerald-400 animate-pulse'); };
src.onerror = function () {
  if (src.readyState === 2) { setStatus('stopped', 'text-zinc-500', 'bg-zinc-600'); }
  else { setStatus('reconnecting', 'text-amber-400', 'bg-amber-400'); }
};
"""
# Live view client; pane text is only set with textContent.
STREAM_JS = CONNECT_JS + """
var out = document.getElementById('out');
src.onmessage = function (e) {
  var nearBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
  out.textContent = JSON.parse(e.data);
  if (nearBottom) { out.scrollTop = out.scrollHeight; }
};
src.addEventListener('end', function () { setStatus('session ended', 'text-zinc-500', 'bg-zinc-600'); src.close(); });
"""
# Home page client. The HTML is the server's own escaped card markup.
LIST_JS = CONNECT_JS + """
var list = document.getElementById('session-list');
src.onmessage = function (e) {
  // Compare as parsed by the browser, so an unchanged list (first event, reconnect) is left alone.
  var next = document.createElement('div');
  next.innerHTML = JSON.parse(e.data);
  if (next.innerHTML !== list.innerHTML) { list.innerHTML = next.innerHTML; }
};
"""
# Session page: keep the side menu live. Expects listUrl; the list stream also marks the current card.
SIDEBAR_JS = """
var sideList = document.getElementById('session-list');
var sideSrc = new EventSource(listUrl);
sideSrc.onmessage = function (e) {
  var next = document.createElement('div');
  next.innerHTML = JSON.parse(e.data);
  if (next.innerHTML !== sideList.innerHTML) { sideList.innerHTML = next.innerHTML; }
};
"""
# Delete confirmation for the cards in the side menu, on every page.
CONFIRM_JS = """
var sessionList = document.getElementById('session-list');
// Delegated, so it also covers cards the live list inserts later.
sessionList.addEventListener('submit', function (e) {
  var message = e.target.dataset.confirm;
  if (message && !confirm(message)) { e.preventDefault(); }
});
"""


# Session page controls. Static markup; key names come only from KEYS.
CONTROL_CLASS = (
    "rounded-lg border border-zinc-800 bg-zinc-900 px-3 py-2 text-sm text-zinc-300 "
    "hover:border-emerald-500 hover:text-emerald-400 focus-visible:outline focus-visible:outline-2 "
    "focus-visible:outline-offset-2 focus-visible:outline-emerald-400"
)
ARROW_NAMES = {"Up", "Down", "Left", "Right"}
CONTROLS = (
    '<form id="send-form" class="mt-3 flex gap-2">'
    '<input id="text" type="text" maxlength="1000" aria-label="Text to send" placeholder="Type text" '
    'autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" '
    'class="min-w-0 flex-1 rounded-lg border border-zinc-800 bg-zinc-900 px-3 py-2 font-mono text-base '
    'text-zinc-100 focus:border-emerald-500 focus:outline-none">'
    '<button type="submit" class="shrink-0 rounded-lg bg-emerald-500 px-4 py-2 text-sm font-medium '
    'text-zinc-950 hover:bg-emerald-400">Send</button></form>'
    '<div id="keys" role="group" aria-label="Keys" class="mt-2 flex flex-wrap gap-2">'
    + "".join(
        f'<button type="button" data-key="{key}" class="{CONTROL_CLASS}"'
        + (f' aria-label="{key} arrow"' if key in ARROW_NAMES else "")
        + f">{label}</button>"
        for key, label in KEYS.items()
    )
    + '</div><p id="send-error" role="alert" class="mt-2 text-sm text-red-400"></p>'
)
# Expects sendUrl. Requests are chained so they reach tmux in the order they were made.
SEND_JS = """
var input = document.getElementById('text');
var sendError = document.getElementById('send-error');
var queue = Promise.resolve();
function post(fields) {
  return fetch(sendUrl, { method: 'POST', body: new URLSearchParams(fields) }).then(function (r) {
    if (!r.ok) { throw new Error('HTTP ' + r.status); }
    sendError.textContent = '';
  });
}
function send(fields) {
  queue = queue.then(function () {
    return post(fields)['catch'](function (err) {
      sendError.textContent = 'Not sent: ' + err.message;
    });
  });
}
document.getElementById('send-form').addEventListener('submit', function (e) {
  e.preventDefault();
  var text = input.value;
  if (!text) { return; }
  input.value = '';
  var typed = false;
  // Text first, then Enter after a short pause, so the TUI reads Enter as a key press, not part of a paste.
  queue = queue.then(function () {
    return post({ text: text }).then(function () {
      typed = true;
      return new Promise(function (done) { setTimeout(done, 300); });
    }).then(function () {
      return post({ key: 'Enter' });
    });
  })['catch'](function (err) {
    sendError.textContent = 'Not sent: ' + err.message;
    if (!typed && !input.value) { input.value = text; }
  });
});
document.getElementById('keys').addEventListener('click', function (e) {
  var button = e.target.closest('button[data-key]');
  if (button) { send({ key: button.dataset.key }); }
});
"""


# Served at /style.css. Only the utility classes the pages and scripts use, with the
# same names and values as Tailwind v3, after a small reset.
HEADER_PNG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "header.png")
# Inline copy of header.png: a separate file can be missing or unreadable on another machine.
HEADER_PNG_URI = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAqgAAACQCAYAAADEDpm1AAAABmJLR0QA/wD/AP+gvaeTAAAgAElEQVR4nO3deXxU9bk/8M9zZrIRMOxkZRFwC4lCEmmtC4L+euutrbZKr7ZaFSFYrbfaVutV29SlUr22VasyIHWr1oJtbevSRRGvdYMESoaACoiQycIqS9ZZzvP7g6AsM+fMJLOcCZ/369XXq+T7nO88njmvmWfO+S4AERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERFFJHHvUWuMUxvyy0IqZ4mgFCrHATpGgMEKDASQEffXTC8BAdoU2A3IZoh+qIoGl+gby0ur6yGiqU6QiIiIKJXiU6BqjVG5ZtSZKvJtUfkygOFx6ffoswPAX0XlyRVlzW9CasxUJ0RERESUbH0qUKdtejx7X5v/SgF+AODYOOVE+22E4r7dOd1PbJh4fXeqkyEiIiJKlt4VqKpS2eC5DCrzABTENyU6mAJNArmldtLs3/LxPxERER0NYi5Qp66dPzEUkscAnJmAfCiyN1wunf3eSXPXpzoRIiIiokSKqUCtXLPg61B9DMDgBOVD1vZBtLp20tzfpToRIiIiokSJrkBVlao1C+5T4PtRhfuD8Dc0omv1ZgQ3bUVgyw6EdrcDXX5o8Oie9yNuA8jOhGtwLjJGD4d73ChknzIWWaUlQIYruk4U99aWzfkRH/kTERFRf2RboE57vcbdNrxwEaCX28UGNrSg7a916HyjAWY75/XEQnKzMeCskzDw/ApkTLAf1iuKJ3N3tly97OyaYBLSIyIiIkoa6wJVVSrXLHzCrjgNbGjF7kWvobt2YzxzO2plV41H3qwZyBifbxkniidXlM25kndSiYiIqD+xLFCrvJ7/tXqsr/4g9i56DW0vrICaR/ej+3gTl4Hcr56KvFnTIZnuyIGKe2vLq29OXmZEREREiRWxQK1cM/8SqDwbqT3o24mddyxBYNO2xGRGAIDM8aMw9PaL4C4aFjFGoP+1omzu75OYFhEREVHChC1Qe5aSqgMwKFy7f10Tdtz2LMy9nQlNjvYz8gZg+F2XIvOEwkghe03DVbGy9OoNycyLiIiIKBGMI/6iKj3rnEYsTrff/DSL0yQy93Rg+01Pwf9+c6SQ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0nukGvY9JSIiInI6AwBcom+Ea8wqLYHkZic3I4qaDMxG1knF4RvVXJbUZIiIiIjixACA5aXV9QB2HNGa4cKAs05Kdk4UpQHTSvcvBXYYAbbVls/lHVQiIiJKSz1jUEUB/DVcwMDzK5KZD0VLBAO/HPG9+UvPe0pERESUdj7dSUoFT4cLyJhQgOyq8cnLiKKSPXUiMsaHn8QWMo2nkpwOERERUdx8WqDWlba8AWBjuKC8WTMgLu6K6hTiMpB31fRIzRtXll/9r2TmQ0RERBRPn1WdUmNCcV+4oIzx+cj9alXSkiJruRdORca4kWHbROTnfLxPRERE6eyQ26K7c7qfgKI5XGDerBnIHB9pzU1KlowJ+ci78uxIzY0dMvjJZOZDREREFG+HFKgbJl7fDZEfhQuUTDeG3HYxtz9NISMvF8NuuwiS6Q4fIHpzQ+lMf3KzIiIiIoovOeIvqlK5ZuFSQKeFO8D/fjO23/QUtJN1UDJJTiZG3Hc5Mo8vDN+uunRF+dwZSU6LiIiIKO6OnPkkoqZhzAawN9wBmScUYsS9l/NOahIZebmWxSmAPabInGTmRERERJQoYafmryy9eoNAIxY8mScUYsSvruKY1CTImJCPkQ9caVWcQhWz68qqw67AQERERJRujnzEf5BKr+deAD+M1K7+IPYsWor2Py+Hhsy4J3c0E5eB3AunIu/KsyOPOQUggnkrJlXfksTUiIiIiBLKskCFqlR5Fzyugm9bhQU+2oo9i15D14qNgHKFoz4RQfapE5A3a0bEpaQO8njtpDmzuKwUERER9SeRb80BgIjmvl5zdfuwAlgVqRnHjsLwuy9FYEMr2l6sQ8cbDdC2rrgn25/JwGwMOKsUA79cgYwJ4XeIOpiKPjFoe+scFqdERETU31jfQT1AVSrXLPg5LB73HyIQQvc6H7pXfYzApq0I+nYiuHMftCsABEN9SLcfcLtg5GTCNWwg3EXDkHHsKGRNHoesE4sAtyuqLkQwb0XpnP9hcUpERET9UXQFao9TvQsuNKG/ATA4QfmQtX0QmVM7ac5zqU6EiIiIKFFiKlABYErDYxMMM7QAQMTtjCghXldwtj4RERH1fzEXqAB6Jk8tvFRF5wEojm9KdJhGiN5cO2nu71KdCBEREVEy9K5A7VHasDhzQOiTK1RwE4DxccqJ9tuggp93yZCnuH0pERERHU36VKB+av8d1TNVcJlAz1fAdn0kOpIA2wD8BapPryirfpOToIiIiOhoFJ8C9WCqUuFdMEmAsyCYBOA4AKMBDAEwEEBm3F8zvfgBtAH4BMAWQD6AagPUXFZbPreBRSkRERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERERFF9P8BbBbexdjkVg0AAAAASUVORK5CYII="

STYLE_CSS = r"""
*, ::before, ::after { box-sizing: border-box; border: 0 solid #e5e7eb; }
html { line-height: 1.5; -webkit-text-size-adjust: 100%;
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
body, h1, h2, p, pre, ul { margin: 0; }
h1, h2 { font-size: inherit; font-weight: inherit; }
ul { list-style: none; padding: 0; }
a { color: inherit; text-decoration: inherit; }
button, input { font: inherit; color: inherit; margin: 0; padding: 0; background: transparent; }
button { cursor: pointer; }
input::placeholder { color: #9ca3af; }
pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 1em; }

.relative { position: relative; }
.sticky { position: sticky; }
.top-0 { top: 0; }
.z-10 { z-index: 10; }
.mx-auto { margin-left: auto; margin-right: auto; }
.mt-2 { margin-top: .5rem; }
.mt-3 { margin-top: .75rem; }
.mb-3 { margin-bottom: .75rem; }
.block { display: block; }
.hidden { display: none; }
.flex { display: flex; }
.flex-col { flex-direction: column; }
.flex-wrap { flex-wrap: wrap; }
.flex-1 { flex: 1 1 0%; }
.shrink-0 { flex-shrink: 0; }
.items-start { align-items: flex-start; }
.items-center { align-items: center; }
.justify-between { justify-content: space-between; }
.gap-1 { gap: .25rem; }
.gap-1\.5 { gap: .375rem; }
.gap-2 { gap: .5rem; }
.gap-3 { gap: .75rem; }
.h-2 { height: .5rem; }
.w-2 { width: .5rem; }
.w-full { width: 100%; }
.min-h-screen { min-height: 100vh; }
.min-w-0 { min-width: 0; }
.max-w-6xl { max-width: 72rem; }
.log-box { height: calc(100vh - 10rem); height: calc(100dvh - 10rem); min-height: 12rem; }
.log-box-controls { height: calc(100vh - 18rem); height: calc(100dvh - 18rem); }
.overflow-auto { overflow: auto; }
.overflow-y-auto { overflow-y: auto; }
.overflow-hidden { overflow: hidden; }
.truncate { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.break-all { word-break: break-all; }
.card-link::after { content: ""; position: absolute; inset: 0; border-radius: .75rem; }

.rounded-full { border-radius: 9999px; }
.rounded-lg { border-radius: .5rem; }
.rounded-xl { border-radius: .75rem; }
.border { border-width: 1px; }
.border-b { border-bottom-width: 1px; }
.border-r { border-right-width: 1px; }
.border-zinc-800 { border-color: #27272a; }
.border-emerald-500 { border-color: #10b981; }

.bg-zinc-950 { background-color: #09090b; }
.bg-zinc-950\/70 { background-color: rgb(9 9 11 / .7); }
.bg-zinc-900 { background-color: #18181b; }
.bg-zinc-800 { background-color: #27272a; }
.bg-zinc-600 { background-color: #52525b; }
.bg-gray-400 { background-color: #9ca3af; }
.bg-black\/60 { background-color: rgb(0 0 0 / .6); }
.bg-amber-400 { background-color: #fbbf24; }
.bg-emerald-400 { background-color: #34d399; }
.bg-emerald-500 { background-color: #10b981; }
.bg-emerald-500\/10 { background-color: rgb(16 185 129 / .1); }

.p-3 { padding: .75rem; }
.p-4 { padding: 1rem; }
.p-8 { padding: 2rem; }
.px-2 { padding-left: .5rem; padding-right: .5rem; }
.px-3 { padding-left: .75rem; padding-right: .75rem; }
.px-4 { padding-left: 1rem; padding-right: 1rem; }
.py-0\.5 { padding-top: .125rem; padding-bottom: .125rem; }
.py-1 { padding-top: .25rem; padding-bottom: .25rem; }
.py-1\.5 { padding-top: .375rem; padding-bottom: .375rem; }
.py-2 { padding-top: .5rem; padding-bottom: .5rem; }
.py-3 { padding-top: .75rem; padding-bottom: .75rem; }
.pb-2 { padding-bottom: .5rem; }

.text-center { text-align: center; }
.font-mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.text-xs { font-size: .75rem; line-height: 1rem; }
.text-sm { font-size: .875rem; line-height: 1.25rem; }
.text-base { font-size: 1rem; line-height: 1.5rem; }
.text-lg { font-size: 1.125rem; line-height: 1.75rem; }
.font-medium { font-weight: 500; }
.font-semibold { font-weight: 600; }
.antialiased { -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }
.text-zinc-100 { color: #f4f4f5; }
.text-zinc-300 { color: #d4d4d8; }
.text-zinc-400 { color: #a1a1aa; }
.text-zinc-500 { color: #71717a; }
.text-zinc-950 { color: #09090b; }
.text-gray-400 { color: #9ca3af; }
.text-red-400 { color: #f87171; }
.text-amber-400 { color: #fbbf24; }
.text-emerald-400 { color: #34d399; }
.backdrop-blur { -webkit-backdrop-filter: blur(8px); backdrop-filter: blur(8px); }
.animate-pulse { animation: pulse 2s cubic-bezier(.4, 0, .6, 1) infinite; }
@keyframes pulse { 50% { opacity: .5; } }

.hover\:bg-emerald-400:hover { background-color: #34d399; }
.hover\:bg-zinc-800:hover { background-color: #27272a; }
.hover\:border-emerald-500:hover { border-color: #10b981; }
.hover\:border-red-500:hover { border-color: #ef4444; }
.hover\:text-emerald-400:hover { color: #34d399; }
.hover\:text-red-400:hover { color: #f87171; }
.focus\:border-emerald-500:focus { border-color: #10b981; }
.focus\:outline-none:focus { outline: 2px solid transparent; outline-offset: 2px; }
.focus-visible\:outline:focus-visible { outline-style: solid; }
.focus-visible\:outline-2:focus-visible { outline-width: 2px; }
.focus-visible\:outline-offset-2:focus-visible { outline-offset: 2px; }
.focus-visible\:outline-emerald-400:focus-visible { outline-color: #34d399; }
.focus-visible\:outline-red-400:focus-visible { outline-color: #f87171; }

@media (min-width: 768px) { .md\:block { display: block; } .md\:w-96 { width: 24rem; } }

/* Motion: soft hover and press feedback. Off for reduced-motion users. */
#session-list > ul > li { transition: transform .2s ease, border-color .2s ease, background-color .2s ease; }
#session-list > ul > li:hover { transform: translateY(-2px); }
/* No transform on .card-link: it would shrink its card-wide ::after click area while pressed. */
.card-link { transition: background-color .2s ease; }
/* Stretched link: the whole card opens the session; the Delete form sits above it (z-10). */
.card-link::after { content: ""; position: absolute; inset: 0; border-radius: .75rem; }
/* Logo glow: a soft orange light that breathes around the header image. Off for reduced-motion users (a static glow stays). */
.logo-glow { filter: drop-shadow(0 0 5px rgba(249,115,22,.6)); animation: logo-glow 1.6s ease-in-out infinite; }
@keyframes logo-glow {
  0%, 100% { filter: drop-shadow(0 0 3px rgba(249,115,22,.55)); }
  40% { filter: drop-shadow(0 0 7px rgba(251,146,60,.85)); }
  65% { filter: drop-shadow(0 0 4px rgba(220,38,38,.6)); }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation: none !important; transition: none !important; }
}
"""


def load_token(path):
    """Return the access token, creating the file (mode 600) if it is missing."""
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(secrets.token_urlsafe(24) + "\n")
    with open(path) as f:
        token = f.read().strip()
    if not token:
        raise SystemExit(f"{path} is empty; delete it and start again")
    return token


def tmux(*args):
    # Only send_input() (send-keys) and kill_session() (kill-session) change anything.
    return subprocess.run(
        ["tmux", "-u", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )


def list_sessions():
    """Return [(name, window_count, created)], newest first; empty if no tmux server is running."""
    result = tmux(
        "list-sessions",
        "-F",
        "#{session_name}|#{session_windows}|#{t:session_created}|#{session_created}",
    )
    if result.returncode != 0:
        return []
    rows = []
    for line in result.stdout.split("\n"):
        if line:
            # Split from the right: a session name may itself contain "|".
            name, windows, created, epoch = line.rsplit("|", 3)
            rows.append((int(epoch), (name, windows, created)))
    # Sort on the raw creation time (epoch seconds), not on the formatted date text.
    rows.sort(key=lambda row: row[0], reverse=True)
    return [session for _, session in rows]


def session_exists(name):
    return name in (s[0] for s in list_sessions())


def history_size(name):
    """Lines tmux itself keeps above the visible screen of a session's pane."""
    result = tmux("display-message", "-p", "-t", f"={name}:", "#{history_size}")
    text = result.stdout.strip()
    return int(text) if result.returncode == 0 and text.isdigit() else 0


def with_history(name, screen_text):
    """Show the saved output above the visible screen, unless tmux itself holds more lines."""
    older = history.update(name, tmux)  # also keeps the saved output in step with the pane
    if not older or history_size(name) > len(older):
        return screen_text
    # tmux's own history is shorter here, so only the visible screen is taken from tmux.
    visible = pane_text(name)
    lines =[line.rstrip() for line in visible.split("\n")]
    return "\n".join(older[-SCROLLBACK_LINES:] + lines)


def history_text(name):
    """Visible screen plus scrollback, for the live view."""
    return tmux("capture-pane", "-p", "-S", f"-{SCROLLBACK_LINES}", "-t", f"={name}:")


def claude_ttys():
    """Return the ttys that have Claude Code in their foreground process group."""
    result = subprocess.run(
        ["ps", "-A", "-o", "tty=,stat=,comm="],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )
    ttys = set()
    for line in result.stdout.split("\n"):
        fields = line.split(None, 2)
        # "+" in the state marks the terminal's foreground process group.
        if (
            len(fields) == 3
            and "+" in fields[1]
            and CLAUDE_RE.fullmatch(os.path.basename(fields[2]))
        ):
            ttys.add(fields[0])
    return ttys


def foreground_commands():
    """Return {session name: foreground command of its first pane}; "" if that pane has exited."""
    result = tmux(
        "list-panes",
        "-a",
        "-F",
        "#{pane_dead}|#{pane_tty}|#{pane_current_command}|#{session_name}",
    )
    claude = None
    commands = {}
    for line in result.stdout.split("\n"):
        if line:
            # The name is last because it may itself contain "|".
            dead, tty, command, name = line.split("|", 3)
            if dead == "1":
                # remain-on-exit keeps an exited pane; tmux still reports its last command,
                # which would otherwise look like a running job.
                command = ""
            # A script that starts Claude shares its process group, so tmux reports the shell.
            elif command in SHELLS:
                if claude is None:
                    # Only look up processes (ps) when a shell pane needs it.
                    claude = claude_ttys()
                if tty.removeprefix("/dev/") in claude:
                    command = "claude"
            commands.setdefault(name, command)
    return commands


def pane_text(name):
    # "=name:" means exactly this session (no prefix or window.pane matching).
    return tmux("capture-pane", "-p", "-t", f"={name}:").stdout


def is_busy(command, pane_text):
    if not command or command in SHELLS:
        return False
    if not CLAUDE_RE.fullmatch(command):
        return True
    # Claude Code stays in the foreground while waiting, so look at its screen.
    # Blank rows do not count toward the 15 lines.
    lines = [line for line in pane_text.split("\n") if line.strip()]
    return "esc to interrupt" in "\n".join(lines[-15:])


def make_link(token, path, **params):
    params["key"] = token
    return html.escape(f"{path}?{urlencode(params)}")


def delete_control(token, name, busy):
    if name == DASHBOARD_SESSION:
        return '<span class="text-sm text-zinc-500">dashboard</span>'
    message = f"Delete session {name}?"
    if busy:
        message += " The work in progress will stop."
    # The message is read from a data attribute, so a name is never parsed as JavaScript.
    return (
        f'<form method="post" action="{make_link(token, "/kill")}" data-confirm="{html.escape(message)}" class="relative z-10">'
        f'<input type="hidden" name="name" value="{html.escape(name)}">'
        f'<button type="submit" aria-label="Delete {html.escape(name)}" '
        'class="rounded-lg border border-zinc-800 px-4 py-1.5 text-sm text-zinc-300 '
        'hover:border-red-500 hover:text-red-400 focus-visible:outline focus-visible:outline-2 '
        'focus-visible:outline-offset-2 focus-visible:outline-red-400">Delete</button></form>'
    )


def session_card(token, name, windows, created, busy, current=False):
    border = "border-emerald-500" if current else "border-zinc-800"
    mark = ' aria-current="page"' if current else ""
    return (
        f'<li class="relative flex min-w-0 flex-col gap-3 rounded-xl border {border} bg-zinc-900 p-4 hover:border-emerald-500">'
        '<div class="flex items-start justify-between gap-2">'
        f'<h2 class="min-w-0 break-all font-mono font-semibold">{html.escape(name)}</h2>'
        '<div class="flex shrink-0 items-center gap-2">'
        f"{RUNNING_TAG if busy else IDLE_TAG}"
        '<span class="shrink-0 rounded-full bg-emerald-500/10 px-2 py-0.5 text-xs text-emerald-400">'
        f'{html.escape(windows)} {"window" if windows == "1" else "windows"}</span></div></div>'
        f'<p class="text-sm text-zinc-400">Created {html.escape(created)}</p>'
        '<div class="flex items-center justify-between gap-2">'
        f'<a href="{make_link(token, "/session", name=name)}" aria-label="Open {html.escape(name)}"{mark} '
        'class="card-link rounded-lg bg-emerald-500 px-4 py-1.5 text-sm font-medium text-zinc-950 '
        'hover:bg-emerald-400 focus-visible:outline focus-visible:outline-2 '
        'focus-visible:outline-offset-2 focus-visible:outline-emerald-400">Open</a>'
        f"{delete_control(token, name, busy)}</div></li>"
    )


def render_session_cards(sessions, current, token, busy):
    """Cards stacked one per row. Names that /session would refuse are left out."""
    cards = "".join(
        session_card(token, name, windows, created, name in busy, name == current)
        for name, windows, created in sessions
        if NAME_RE.fullmatch(name)
    )
    if not cards:
        return (
            '<div class="rounded-xl border border-zinc-800 bg-zinc-900 p-4 text-center text-sm '
            'text-zinc-400">No tmux sessions.</div>'
        )
    return f'<ul class="flex flex-col gap-3">{cards}</ul>'


def render_sidebar(sessions, current, token, busy=frozenset(), always=False):
    """Side menu holding the session cards. always=True keeps it visible below 768px."""
    show = "block" if always else "hidden md:block"
    return (
        f'<nav aria-label="Sessions" class="{show} w-full shrink-0 overflow-y-auto border-r border-zinc-800 '
        'p-3 md:w-96"><h2 class="px-2 pb-2 text-xs font-semibold text-zinc-500">Sessions</h2>'
        f'<div id="session-list">{render_session_cards(sessions, current, token, busy)}</div></nav>'
    )


# Inline SVG favicon: browsers request /favicon.ico without the key, which would 403.
# A data URI needs no request at all.
FAVICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
               '<rect x="4" y="4" width="56" height="56" rx="12" fill="#18181b" stroke="#34d399" stroke-width="4"/>'
               '<path d="M18 22 L28 32 L18 42" fill="none" stroke="#34d399" stroke-width="5" '
               'stroke-linecap="round" stroke-linejoin="round"/>'
               '<path d="M32 44 H46" stroke="#34d399" stroke-width="5" stroke-linecap="round"/></svg>')
FAVICON_HREF = "data:image/svg+xml," + quote(FAVICON_SVG)


def page(title, body, css_url, nav="", live=False, sidebar="", title_html=None, wide=False):
    """Wrap trusted markup in the shared layout; only the title is escaped here.

    css_url must already be HTML-escaped.
    """
    return (
        '<!doctype html><html lang="en" class="dark"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="dark">'
        f"<title>{html.escape(title)}</title>"
        f'<link rel="icon" href="{FAVICON_HREF}">'
        f'<link rel="stylesheet" href="{css_url}"></head>'
        '<body class="min-h-screen bg-zinc-950 text-zinc-100 antialiased">'
        '<header class="sticky top-0 z-10 border-b border-zinc-800 bg-zinc-950/70 backdrop-blur">'
        f'<div class="mx-auto flex max-w-6xl items-center gap-3 px-4 py-3">{nav}'
        '<h1 class="min-w-0 flex-1 truncate font-mono text-lg font-semibold text-emerald-400">'
        f"{title_html if title_html is not None else html.escape(title)}</h1>"
        # The status pill exists only on pages that open a stream.
        + (STATUS_PILL if live else "")
        + f'</div></header><div class="flex">{sidebar}<main class="min-w-0 flex-1 p-4">'
        f'<div class="{"" if wide else "max-w-6xl"}">{body}</div></main></div>'
        + (f"<script>{CONFIRM_JS}</script>" if sidebar else "")
        + "</body></html>"
    )


@functools.lru_cache(maxsize=8)
def read_file(path):
    """Static files never change while the server runs, so read each once."""
    with open(path, "rb") as f:
        return f.read()


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # drop idle connections
    token = ""  # set in main()
    registry = None  # workers.Registry, set in main()

    def log_message(self, format, *args):
        # The request line carries the token, so nothing about requests is logged.
        pass

    def parse_request(self):
        # Authorize here so that every method and path is covered.
        if not super().parse_request():
            return False
        url = urlsplit(self.path)
        self.route = url.path
        self.query = parse_qs(url.query)
        key = self.query.get("key", [""])[0]
        if not hmac.compare_digest(key.encode(), self.token.encode()):
            self.send_error(403)
            return False
        if self.route == "/send" and self.command != "POST":
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True

    def do_GET(self):
        try:
            if self.route == "/":
                self.show_list()
            elif self.route == "/session":
                self.show_session()
            elif self.route == "/style.css":
                self.send_content(STYLE_CSS, "text/css")
            elif self.route == "/header.png":
                self.send_file(HEADER_PNG, "image/png")
            elif self.route == "/stream":
                self.show_stream()
            elif self.route == "/list-stream":
                self.show_list_stream()
            elif self.route == "/workers":
                self.show_workers()
            elif self.route == "/worker":
                self.show_worker()
            elif self.route == "/worker/session":
                self.show_worker_session()
            elif self.route == "/worker/stream":
                self.show_worker_stream()
            else:
                self.send_error(404)
        except (OSError, subprocess.TimeoutExpired):
            self.send_error(500, "Could not complete the request")

    def do_POST(self):
        # The key was already checked in parse_request.
        try:
            if self.route == "/kill":
                self.kill_session()
            elif self.route == "/send":
                self.send_input()
            elif self.route == "/workers/add":
                self.add_worker()
            elif self.route == "/workers/remove":
                self.remove_worker()
            else:
                self.send_error(404)
        except (OSError, subprocess.TimeoutExpired):
            self.send_error(500, "Could not complete the request")

    def read_body(self, limit):
        """Return the request body, or None after sending the error response."""
        length = self.headers.get("Content-Length")
        if length is None:
            self.send_error(411)
        elif not re.fullmatch(r"[0-9]+", length):
            self.send_error(400, "Invalid Content-Length")
        elif int(length) > limit:
            self.send_error(413)
        else:
            return self.rfile.read(int(length))
        return None

    def send_input(self):
        """Type literal text and/or press one allowed key in a session's active pane."""
        body = self.read_body(MAX_SEND_BODY)
        if body is None:
            return
        name = self.query.get("name", [""])[0]
        if not NAME_RE.fullmatch(name):
            self.send_error(400, "Invalid session name")
            return
        form = parse_qs(body.decode("utf-8", "replace"))
        text, key = form.get("text", [""])[0], form.get("key", [""])[0]
        if len(text) > MAX_TEXT:
            self.send_error(413)
            return
        if not (text or key) or (key and key not in KEYS) or "\0" in text:
            self.send_error(400, "Invalid text or key")
            return
        if name == DASHBOARD_SESSION:
            self.send_error(403, "The dashboard session cannot be controlled")
            return
        if not session_exists(name):
            self.send_error(404, "No such session")
            return
        target = f"={name}:"  # exactly this session; send-keys rejects "=name" without the colon
        commands = []
        if text:
            # Even without a shell, tmux reads a trailing ";" as a command separator; "\;" is literal.
            literal = text[:-1] + "\\;" if text.endswith(";") else text
            commands.append(("send-keys", "-t", target, "-l", "--", literal))
        if key:
            commands.append(("send-keys", "-t", target, "--", key))
        for command in commands:
            if tmux(*command).returncode != 0:
                self.send_error(500, "Could not send to the session")
                return
        self.send_response(204)
        self.end_headers()

    def kill_session(self):
        body = self.read_body(1024)
        if body is None:
            return
        form = parse_qs(body.decode("utf-8", "replace"))
        name = form.get("name", [""])[0]
        if not NAME_RE.fullmatch(name) or not session_exists(name):
            self.send_error(404, "No such session")
            return
        if name == DASHBOARD_SESSION:
            self.send_error(403, "The dashboard session cannot be deleted")
            return
        result = tmux("kill-session", "-t", f"={name}")
        if result.returncode != 0:
            self.send_error(500, "Could not delete the session", result.stderr.strip())
            return
        self.send_response(303)
        self.send_header("Location", "/?" + urlencode({"key": self.token}))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def link(self, path, **params):
        return make_link(self.token, path, **params)

    def busy_names(self, sessions):
        commands = foreground_commands()
        busy = set()
        for name, _windows, _created in sessions:
            command = commands.get(name, "")
            # Only Claude needs its screen read.
            screen = pane_text(name) if CLAUDE_RE.fullmatch(command) else ""
            if is_busy(command, screen):
                busy.add(name)
        return busy

    def render_cards(self, current=None):
        """The card list markup, used by the side menu and /list-stream."""
        sessions = list_sessions()
        return render_session_cards(sessions, current, self.token, self.busy_names(sessions))

    def sidebar(self, current=None, always=False, sessions=None):
        if sessions is None:
            sessions = list_sessions()
        return render_sidebar(sessions, current, self.token, self.busy_names(sessions), always)

    def logo(self):
        return (f'<img src="{HEADER_PNG_URI}" alt="tmux sessions" '
                'class="logo-glow" style="height:40px;width:auto">')

    def show_list(self):
        stream_url = "/list-stream?" + urlencode({"key": self.token})
        body = f"<script>var streamUrl = {json.dumps(stream_url)};{LIST_JS}</script>"
        workers_link = (
            f'<a href="{self.link("/workers")}" class="shrink-0 rounded-lg border border-zinc-800 '
            'px-3 py-1 text-sm text-zinc-300 hover:border-emerald-500 hover:text-emerald-400">Workers</a>'
        )
        self.send_content(page("tmux sessions", body, self.link("/style.css"), nav=workers_link, live=True,
                               sidebar=self.sidebar(None, always=True), title_html=self.logo()))

    def show_workers(self):
        """Manager page: add a worker by IP, port and key, or remove one. Keys are never shown."""
        rows = "".join(
            '<li class="flex items-center gap-3 rounded-xl border border-zinc-800 bg-zinc-900 px-4 py-3">'
            f'<a href="{self.link("/worker", id=w["id"])}" '
            'class="min-w-0 flex-1 truncate font-mono text-emerald-400 hover:underline">'
            f'{html.escape(w["host"])}:{w["port"]}</a>'
            f'<form method="post" action="{self.link("/workers/remove")}">'
            f'<input type="hidden" name="id" value="{w["id"]}">'
            '<button class="rounded-lg border border-zinc-800 px-3 py-1 text-sm text-zinc-300 '
            'hover:border-red-500 hover:text-red-400">Remove</button></form></li>'
            for w in self.registry.list()
        )
        field = "rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2 font-mono text-sm"
        form = (
            f'<form method="post" action="{self.link("/workers/add")}" '
            'class="mb-6 grid gap-3 rounded-xl border border-zinc-800 bg-zinc-900 p-4 sm:grid-cols-4">'
            f'<input name="host" required placeholder="IP address" class="{field}">'
            f'<input name="port" required inputmode="numeric" placeholder="Port" class="{field}">'
            f'<input name="key" type="password" required autocomplete="off" placeholder="Worker key" class="{field}">'
            '<button class="rounded-lg bg-emerald-500 px-3 py-2 text-sm font-semibold text-zinc-950 '
            'hover:bg-emerald-400">Add worker</button></form>'
        )
        back = (
            f'<a href="{self.link("/")}" class="inline-block rounded-lg border border-zinc-800 px-3 py-1 '
            'text-sm text-zinc-300 hover:border-emerald-500 hover:text-emerald-400">Back</a>'
        )
        empty = '<li class="text-sm text-zinc-400">No workers yet.</li>'
        body = f'<div class="mb-4">{back}</div>{form}<ul class="space-y-2">{rows or empty}</ul>'
        self.send_content(page("Workers", body, self.link("/style.css")))

    def add_worker(self):
        body = self.read_body(2048)
        if body is None:
            return
        form = parse_qs(body.decode("utf-8", "replace"))
        try:
            worker = workers.parse_worker(
                form.get("host", [""])[0], form.get("port", [""])[0], form.get("key", [""])[0]
            )
        except ValueError:
            # The message names the rule, never the submitted values (the key is secret).
            self.send_error(400, "Invalid worker")
            return
        self.registry.add(worker)
        self.redirect_to_workers()

    def remove_worker(self):
        body = self.read_body(1024)
        if body is None:
            return
        wid = parse_qs(body.decode("utf-8", "replace")).get("id", [""])[0]
        if not self.registry.remove(wid):
            self.send_error(404, "No such worker")
            return
        self.redirect_to_workers()

    def redirect_to_workers(self):
        self.send_response(303)
        self.send_header("Location", self.link("/workers"))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def worker_from_query(self):
        """The registered worker named by ?id=, or None after sending 404."""
        wid = self.query.get("id", [""])[0]
        worker = next((w for w in self.registry.list() if w["id"] == wid), None)
        if worker is None:
            self.send_error(404, "No such worker")
        return worker

    def worker_session_from_query(self):
        """(worker, name) from ?id= and ?name=, or None after sending the error."""
        name = self.query.get("name", [""])[0]
        if not NAME_RE.fullmatch(name):
            self.send_error(400, "Invalid session name")
            return None
        worker = self.worker_from_query()
        return None if worker is None else (worker, name)

    def show_worker(self):
        """A worker's session names; each opens a live view through this manager."""
        worker = self.worker_from_query()
        if worker is None:
            return
        try:
            names = workers.list_sessions(worker)
        except OSError:
            self.send_error(502, "Worker unreachable")
            return
        items = "".join(
            '<li><a href="' + self.link("/worker/session", id=worker["id"], name=name) + '" '
            'class="block truncate rounded-xl border border-zinc-800 bg-zinc-900 px-4 py-3 '
            'font-mono text-emerald-400 hover:border-emerald-500">' + html.escape(name) + "</a></li>"
            for name in names
        )
        back = (
            f'<a href="{self.link("/workers")}" class="inline-block rounded-lg border border-zinc-800 '
            'px-3 py-1 text-sm text-zinc-300 hover:border-emerald-500 hover:text-emerald-400">Workers</a>'
        )
        empty = '<li class="text-sm text-zinc-400">No sessions on this worker.</li>'
        address = f'{html.escape(worker["host"])}:{worker["port"]}'
        body = (
            f'<div class="mb-4">{back}</div>'
            f'<h2 class="mb-4 font-mono text-lg font-semibold text-emerald-400">{address}</h2>'
            f'<ul class="space-y-2">{items or empty}</ul>'
        )
        self.send_content(page(f"Worker {address}", body, self.link("/style.css")))

    def show_worker_session(self):
        """Live view of one session on a worker; the page streams from this manager."""
        parsed = self.worker_session_from_query()
        if parsed is None:
            return
        worker, name = parsed
        stream_url = "/worker/stream?" + urlencode({"id": worker["id"], "name": name, "key": self.token})
        back = (
            f'<a href="{self.link("/worker", id=worker["id"])}" class="shrink-0 rounded-lg border '
            'border-zinc-800 px-3 py-1 text-sm text-zinc-300 hover:border-emerald-500 hover:text-emerald-400">'
            "Back</a>"
        )
        body = (
            f'<div class="mb-3 flex items-center gap-3">{back}'
            '<h2 class="min-w-0 truncate font-mono text-lg font-semibold text-emerald-400">'
            f"{html.escape(name)}</h2></div>"
            '<div class="overflow-hidden rounded-xl border border-zinc-800 bg-black/60">'
            '<pre id="out" class="log-box overflow-auto p-4 font-mono text-sm"></pre></div>'
            f"<script>var streamUrl = {json.dumps(stream_url)};{STREAM_JS}</script>"
        )
        self.send_content(page(name, body, self.link("/style.css"), live=True, wide=True))

    def show_worker_stream(self):
        """Relay a worker's SSE stream line by line. Only registered workers are contacted."""
        parsed = self.worker_session_from_query()
        if parsed is None:
            return
        worker, name = parsed
        try:
            conn, resp = workers.open_stream(worker, name)
        except OSError:
            self.send_error(502, "Worker unreachable")
            return
        try:
            self.send_stream_headers()
            while True:
                line = resp.readline()
                if not line:
                    break
                self.wfile.write(line)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            # Browser gone, or the worker stopped mid-stream; EventSource reconnects.
            self.close_connection = True
        finally:
            conn.close()

    def show_session(self):
        name = self.query.get("name", [""])[0]
        if not NAME_RE.fullmatch(name):
            self.send_error(400, "Invalid session name")
            return
        sessions = list_sessions()
        if name not in (s[0] for s in sessions):
            self.send_error(404, "No such session")
            return
        if name != DASHBOARD_SESSION:
            history.watch(name, tmux)
        # The page opens a live stream; text is set with textContent, so it is never parsed as HTML.
        stream_url = "/stream?" + urlencode({"name": name, "key": self.token})
        list_url = "/list-stream?" + urlencode({"current": name, "key": self.token})
        controls, script = "", f"var streamUrl = {json.dumps(stream_url)};{STREAM_JS}"
        script += f"var listUrl = {json.dumps(list_url)};{SIDEBAR_JS}"
        if name != DASHBOARD_SESSION:  # /send refuses it, so offer no controls
            send_url = "/send?" + urlencode({"name": name, "key": self.token})
            controls = CONTROLS
            script += f"var sendUrl = {json.dumps(send_url)};{SEND_JS}"
        back = (
            f'<a href="{self.link("/")}" class="shrink-0 rounded-lg border border-zinc-800 px-3 py-1 '
            'text-sm text-zinc-300 hover:border-emerald-500 hover:text-emerald-400">Back</a>'
        )
        body = (
            f'<div class="mb-3 flex items-center gap-3">{back}'
            '<h2 class="min-w-0 truncate font-mono text-lg font-semibold text-emerald-400">'
            f'{html.escape(name)}</h2></div>'
            '<div class="overflow-hidden rounded-xl border border-zinc-800 bg-black/60">'
            '<pre id="out" tabindex="0" aria-label="Pane output" '
            f'class="{"log-box" if name == DASHBOARD_SESSION else "log-box log-box-controls"} '
            'overflow-auto p-4 font-mono text-sm"></pre></div>'
            f"{controls}<script>{script}</script>"
        )
        self.send_content(page(name, body, self.link("/style.css"), live=True,
                               sidebar=self.sidebar(name, sessions=sessions), title_html=self.logo(), wide=True))

    def show_stream(self):
        """Server-Sent Events: push the pane text whenever it changes (about twice a second)."""
        name = self.query.get("name", [""])[0]
        if not NAME_RE.fullmatch(name) or not session_exists(name):
            self.send_error(404, "No such session")
            return
        if name != DASHBOARD_SESSION:
            history.watch(name, tmux)
        self.send_stream_headers()

        def produce():
            # "=name:" means exactly this session (no prefix or window.pane matching).
            result = history_text(name)
            if result.returncode != 0:
                return None
            # Drop the blank rows below the last line, or the view opens on empty space.
            return with_history(name, ANSI_RE.sub("", result.stdout)).rstrip()

        self.stream_events(produce, interval=0.5, ping_after=20)

    def show_list_stream(self):
        """Server-Sent Events: push the card list whenever it changes (checked every 2 s)."""
        current = self.query.get("current", [""])[0]
        if not NAME_RE.fullmatch(current):
            current = None
        self.send_stream_headers()
        self.stream_events(lambda: self.render_cards(current), interval=2, ping_after=5)

    def stream_events(self, produce, interval, ping_after):
        """Push produce()'s text whenever it changes; ping when idle. produce() returning None ends the stream."""
        last = None
        idle = 0
        try:
            while True:
                text = produce()
                if text is None:
                    self.wfile.write(b"event: end\ndata: gone\n\n")
                    self.wfile.flush()
                    return
                if text != last:
                    self.wfile.write(f"data: {json.dumps(text)}\n\n".encode("utf-8"))
                    last = text
                    idle = 0
                else:
                    idle += 1
                    if idle >= ping_after:  # heartbeat; also detects a closed browser tab
                        self.wfile.write(b": ping\n\n")
                        idle = 0
                self.wfile.flush()
                time.sleep(interval)
        except (OSError, subprocess.TimeoutExpired):
            # Client gone, or tmux hung; close and let EventSource reconnect.
            self.close_connection = True

    def send_stream_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def send_file(self, path, content_type):
        data = read_file(path)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_content(self, text, content_type="text/html"):
        data = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)


def parse_args(argv=None):
    """Command line flags; each falls back to an environment variable, then a default."""
    parser = argparse.ArgumentParser(prog="tmux-web", description=__doc__)
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST") or DEFAULT_HOST,
        help=f"address to bind (env HOST, default {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=os.environ.get("PORT") or DEFAULT_PORT,
        help=f"port to bind, 0 for any free one (env PORT, default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("TOKEN_FILE") or DEFAULT_TOKEN_FILE,
        help=f"access token file, created if missing (env TOKEN_FILE, default {DEFAULT_TOKEN_FILE})",
    )
    parser.add_argument(
        "--workers-file",
        default=os.environ.get("WORKERS_FILE") or "",
        help="worker list file (env WORKERS_FILE, default workers.json next to the token file)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    token_file = os.path.expanduser(args.token_file)
    Handler.token = load_token(token_file)
    if args.workers_file:
        workers_file = os.path.expanduser(args.workers_file)
    else:
        workers_file = os.path.join(os.path.dirname(token_file), "workers.json")
    Handler.registry = workers.Registry(workers_file)
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        port = server.server_address[1]  # the real one when --port is 0
        print(f"Listening on http://{args.host}:{port}/ (key is in {token_file})", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
