#!/usr/bin/env bash
set -euo pipefail

[ "$(uname -s)" = Linux ] || { echo "Linux only" >&2; exit 1; }
cd "$(dirname "$(readlink -f "$0")")"

die() { echo "error: $*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
Usage: ./install.sh [install|run] [-- tmux-web args]

  install   Install tmux, python3, venv and procps, then the tmux-web venv in ./.venv.
            Default mode. Safe to run again.
  run       Install if needed, then start tmux-web. Args after -- go to tmux-web,
            for example: ./install.sh run -- --port 8088
  -h, --help  Show this help.
USAGE
}

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 || die "not root and sudo is not installed"
  SUDO=sudo
fi

install_system_deps() {
  if command -v apt-get >/dev/null 2>&1; then
    $SUDO apt-get update && $SUDO apt-get install -y --no-install-recommends tmux python3 python3-venv python3-pip procps
  elif command -v dnf >/dev/null 2>&1; then
    $SUDO dnf install -y tmux python3 python3-pip procps-ng
  elif command -v yum >/dev/null 2>&1; then
    $SUDO yum install -y tmux python3 python3-pip procps-ng
  elif command -v apk >/dev/null 2>&1; then
    $SUDO apk add --no-cache tmux python3 py3-pip procps
  elif command -v pacman >/dev/null 2>&1; then
    $SUDO pacman -Sy --noconfirm tmux python python-pip procps-ng
  elif command -v zypper >/dev/null 2>&1; then
    $SUDO zypper --non-interactive install tmux python3 python3-pip procps
  else
    die "unsupported distro: no apt-get, dnf, yum, apk, pacman or zypper found"
  fi
}

install_python() {
  if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
  fi
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install .
}

MODE=install
if [ $# -gt 0 ]; then
  case "$1" in
    -h|--help) usage; exit 0 ;;
    install|run) MODE=$1; shift ;;
    *) die "unknown mode: $1 (see --help)" ;;
  esac
fi
if [ "${1:-}" = "--" ]; then shift; fi

case "$MODE" in
  install)
    [ $# -eq 0 ] || die "extra arguments need 'run' mode (see --help)"
    install_system_deps
    install_python
    echo "Installed. Run: ./install.sh run"
    ;;
  run)
    if [ ! -x .venv/bin/tmux-web ]; then
      install_system_deps
      install_python
    fi
    echo "Token file: ${TOKEN_FILE:-$HOME/.config/tmux-web/token}"
    exec .venv/bin/tmux-web "$@"
    ;;
esac
