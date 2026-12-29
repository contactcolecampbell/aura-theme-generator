#!/bin/sh
# Install Aura Theme Generator for the current user, from this copy of the project.
#
#   ./install.sh               install (or update) and set up
#   ./install.sh --no-panel    same, without adding the widget to the panel
#   ./install.sh --uninstall   switch Aura off, restore the desktop, remove the program
#
# The program goes into your home folder with uv (or pipx); nothing needs root. Run it in a
# terminal inside your KDE Plasma session, because the last step talks to the desktop.
set -eu

APP=aura-theme-generator
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SOURCE=${AURA_INSTALL_SOURCE:-$HERE}

say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run this as your own user, not as root or with sudo"

if command -v uv >/dev/null 2>&1; then
    TOOL=uv
    BIN_DIR=$(uv tool dir --bin)
elif command -v pipx >/dev/null 2>&1; then
    TOOL=pipx
    BIN_DIR=$(pipx environment --value PIPX_BIN_DIR)
else
    die "uv or pipx is needed to install the program. Install one with your package manager
  (Arch: pacman -S uv   Fedora: dnf install uv   Debian/Ubuntu: apt install pipx) and run this again."
fi

if [ "${1:-}" = "--uninstall" ]; then
    shift
    if [ -x "$BIN_DIR/$APP" ]; then
        "$BIN_DIR/$APP" uninstall "$@" || die "uninstall did not finish; the program was left in place"
    fi
    if [ "$TOOL" = uv ]; then uv tool uninstall "$APP"; else pipx uninstall "$APP"; fi
    say "Aura Theme Generator was removed."
    exit 0
fi

command -v plasmashell >/dev/null 2>&1 || die "KDE Plasma 6 was not found. Aura only works on KDE Plasma 6."

say "Installing $APP with $TOOL ..."
if [ "$TOOL" = uv ]; then
    uv tool install --force --reinstall "$SOURCE"
else
    pipx install --force "$SOURCE"
fi
[ -x "$BIN_DIR/$APP" ] || die "the program was not found in $BIN_DIR after installing"

case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) say "Note: $BIN_DIR is not on your PATH, so type the full path ($BIN_DIR/$APP) or add it to PATH." ;;
esac

say ""
exec "$BIN_DIR/$APP" setup "$@"
