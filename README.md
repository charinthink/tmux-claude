# tmux-web

A web dashboard for the tmux sessions on one machine. It lists the sessions, shows whether
each is running or idle, streams a session's active pane, types into it and deletes sessions.
Python standard library only; the pages load nothing from other sites.

## Requirements

- Python 3.9 or newer
- tmux, on your `PATH`
- `ps` (present on macOS and most Linux systems)

Tested on macOS and Linux.

## Install

From this directory, in a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install .
```

pip downloads `setuptools` to build the package, so installing needs network access.
The program itself has no dependencies.

You can also run it without installing, from this directory: `python3 -m tmux_web`.

## Install script and Docker (Linux)

`./install.sh` installs system packages (apt, dnf, yum, apk, pacman or zypper; uses sudo) and the Python venv. `./install.sh run -- --port 8088` starts the server.

```sh
docker build -t tmux-web .
docker run --rm -p 127.0.0.1:8088:8088 -v tmux-web-data:/data tmux-web
docker run --rm -v tmux-web-data:/data tmux-web cat /data/token  # created on first server start
```

Caveat: inside the container tmux sees only the container's own sessions. To view host sessions, use `install.sh`.

## Run

```sh
tmux-web --port 8088
```

Then open `http://127.0.0.1:8088/?key=<token>`. Stop it with Ctrl-C.

## Options

| Flag | Environment variable | Default |
| --- | --- | --- |
| `--host` | `HOST` | `127.0.0.1` |
| `--port` | `PORT` | `8088` |
| `--token-file` | `TOKEN_FILE` | `~/.config/tmux-web/token` |

A flag wins over its environment variable. `--host` takes an IPv4 address or a host name.

## Finding the token

On first start the server creates the token file with mode 600. The startup line prints the
file's path, not the token. To read it:

```sh
cat ~/.config/tmux-web/token
```

Every request needs `?key=<token>`; without it the server answers 403. To change the token,
delete the file and restart.

## The dashboard session

A tmux session named `kephom_web_server` is protected: the page cannot delete it or type
into it. To protect the server from its own page, run it in a session with that name:

```sh
tmux new-session -d -s kephom_web_server tmux-web
```

With a virtual environment, give the full path to `tmux-web` if the new session does not
find it. Under any other session name the server's own session can be deleted from the page.

## What the page shows

- **Running** means a command other than a shell is in the foreground of the session's first
  pane. For Claude Code, it means `esc to interrupt` is among the last 15 non-blank lines.
- Only sessions named with `A-Z a-z 0-9 _ . -` (up to 64 characters) can be opened,
  typed into or deleted.
- **Send** types the text only. Press the **Enter** button to submit it.

## Network

The server binds to `127.0.0.1` by default, so only this machine can reach it. To use it from
another device, set `--host` to a **private** address, such as a VPN interface:

```sh
tmux-web --host <private-address>
```

Never expose it to the public internet, and do not use `--host 0.0.0.0` on a machine with a
public interface. Traffic is plain HTTP with no encryption of its own, so use a network that
encrypts it (VPN or SSH tunnel). For a tunnel, keep the default host and run this on the
other device:

```sh
ssh -L 8088:127.0.0.1:8088 user@your-machine
```

## Security

- **Anyone with the token can run shell commands as you.** The send feature types into tmux
  sessions, including shells. Treat the token like a password for your account.
- Anyone with the token can also read pane output, which may contain secrets, and delete
  sessions.
- The token is part of the URL, so it stays in browser history and bookmarks.
- The send box does not filter control characters from the text.
- Request logging is off so the token is not written to a log.

## Manager mode

A manager server can list the sessions of other tmux-web servers (workers) at `/workers`.
Add a worker with its IP address, port, and that worker's token. Only IP addresses are
accepted, not hostnames. Worker keys are stored in `workers.json` with mode 600. The file
path comes from the `WORKERS_FILE` environment variable or the `--workers-file` option. The
manager can only view worker sessions. It cannot send text or kill sessions on a worker.
Worker traffic is plain HTTP, so use manager mode only on trusted networks.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests need tmux. They use a private tmux socket and do not touch your sessions.
The Running test is skipped without `/bin/zsh`.
