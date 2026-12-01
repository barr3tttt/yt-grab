#!/usr/bin/env bash
# Install yt-grab: the preset CLI and its reconcile timer onto the Pi, the ssh
# shim onto the laptop.
#
# usage: ./install.sh [pi|laptop|all]   (default: all)
#
# Pi install target is ~/.local/bin/yt-grab (no sudo on the Pi). The laptop
# shim invokes it by full path, so the Pi-side PATH does not matter.
set -euo pipefail

cd "$(dirname "$0")"

install_pi() {
    PI="${YT_GRAB_SSH_TARGET:-pi}"
    echo "installing yt-grab to $PI:~/.local/bin/yt-grab"
    ssh "$PI" 'mkdir -p ~/.local/bin && cat > ~/.local/bin/yt-grab && chmod +x ~/.local/bin/yt-grab' < yt-grab
    # shellcheck disable=SC2088  # tilde expands on the remote shell, not locally
    ssh "$PI" '~/.local/bin/yt-grab --help' > /dev/null
    echo "ok: pi install verified"

    echo "installing reconcile timer to $PI:~/.config/systemd/user/"
    ssh "$PI" 'mkdir -p ~/.config/systemd/user ~/.config/yt-grab && touch ~/.config/yt-grab/env'
    for unit in systemd/yt-grab-reconcile.service systemd/yt-grab-reconcile.timer; do
        # shellcheck disable=SC2029  # unit name intentionally expands locally
        ssh "$PI" "cat > ~/.config/systemd/user/$(basename "$unit")" < "$unit"
    done
    ssh "$PI" 'systemctl --user daemon-reload && systemctl --user enable --now yt-grab-reconcile.timer'
    echo "ok: reconcile timer enabled (set YT_GRAB_HEOS_KEY in $PI:~/.config/yt-grab/env for HEOS reindex)"
}

install_laptop() {
    echo "installing shim to ~/.local/bin/yt-grab"
    mkdir -p ~/.local/bin
    install -m 0755 shim/yt-grab ~/.local/bin/yt-grab
    echo "ok: laptop shim installed"
}

case "${1:-all}" in
    pi)     install_pi ;;
    laptop) install_laptop ;;
    all)    install_pi; install_laptop ;;
    *)      echo "usage: ./install.sh [pi|laptop|all]" >&2; exit 2 ;;
esac
