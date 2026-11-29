# Security policy

## Supported versions

The project is pre-1.0. Only the latest commit on `main` receives fixes.

## Reporting a vulnerability

Do **not** open a public issue for a security problem.

Use GitHub's private reporting instead:

1. Open the **Security** tab of this repository.
2. Choose **Report a vulnerability**.

That opens a private advisory only the maintainer can see. You will get an
acknowledgement within a few days and a decision on a fix and disclosure date.

If private reporting is unavailable, contact the maintainer through their
GitHub profile.

## What counts as a vulnerability

This program runs a web server that can read and type into your tmux sessions.
Anything that gets past the access token is a vulnerability, including:

- A request that works without a valid `?key=` token.
- A way to run a command outside the allowed session name character set.
- Escaping the dashboard session protection, so the page can kill or type into
  the server's own session.
- A path traversal or template injection in the rendered pages.
- A crash or hang that another request can trigger on purpose.

## Known design limits, not vulnerabilities

These are documented and accepted:

- Anyone with the token can run shell commands as the user who started the
  server. Treat the token as that user's password.
- The token travels in the URL, so it can appear in browser history, bookmarks
  and referrer headers.
- The server speaks plain HTTP. It binds to `127.0.0.1` by default and is not
  meant to be exposed to the internet.
- The send box does not filter control characters.
- Manager mode stores worker tokens in `workers.json` (mode 600) and reaches workers over plain HTTP, so use it only on trusted networks, with IP addresses only.

## For users

- Keep `--host` on the loopback address, or reach it through a VPN or an SSH
  tunnel.
- Keep the token file at mode 600 and out of version control. It is already in
  `.gitignore`.
- Restart the server with a fresh token if the old one may have leaked.
