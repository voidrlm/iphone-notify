#!/usr/bin/env bash
# iPhone Notify installer — iPhone notifications, music controls and battery on the GNOME desktop.
#
#   Install or update:  curl -fsSL https://raw.githubusercontent.com/voidrlm/iphone-notify/main/install.sh | bash
#   From a checkout:    ./install.sh
#   Remove:             ./install.sh --uninstall
#
# Installs for the current user only (~/.local); asks for your password just to add system packages.
set -euo pipefail

main() {
NAME="iPhone Notify"
APP=iphone-notify
UUID="iphone-notify@arjun"
REPO=voidrlm/iphone-notify
SHELL_VERSIONS="50 51"
DEPS_DNF=(python3-dbus python3-gobject bluez libcanberra-gtk3)
DEPS_APT=(python3-dbus python3-gi bluez gnome-session-canberra)
DEPS_PACMAN=(python-dbus python-gobject bluez libcanberra)

say()  { printf '\033[1m%s\033[0m\n' "$*"; }
warn() { printf '\033[33m%s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

DEPS=1 UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --no-deps) DEPS=0 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)
            echo "Usage: install.sh [--no-deps] [--uninstall]"
            echo "  --no-deps     don't install system packages, only $NAME"
            echo "  --uninstall   remove $NAME (your settings and notification history are kept)"
            exit 0 ;;
        *) die "Unknown option: $arg (see --help)" ;;
    esac
done

BIN="$HOME/.local/bin"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
EXT_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$UUID"
OPT="$HOME/.local/opt/$APP"

if [ "$UNINSTALL" = 1 ]; then
    systemctl --user disable --now "$APP.service" 2>/dev/null || true
    gnome-extensions disable "$UUID" 2>/dev/null || true
    rm -f "$BIN/$APP" "$UNIT_DIR/$APP.service"
    rm -rf "$EXT_DIR" "$OPT"
    systemctl --user daemon-reload 2>/dev/null || true
    say "$NAME was removed."
    echo "Your settings and notification history were kept: ~/.config/$APP and ~/.local/state/$APP"
    echo "To unpair the iPhone too: Settings › Bluetooth › (i) next to this computer › Forget This Device."
    exit 0
fi

[ "$(id -u)" != 0 ] || die "Run this as your normal user, not with sudo. It asks for your password when it needs it."

# Where the files come from: this folder when it is a checkout, otherwise the latest release.
here=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    [ -f "$here/iphone_notify.py" ] || here=""
fi
if [ -z "$here" ]; then
    command -v curl >/dev/null || die "curl is needed to download $NAME."
    tag="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null |
           sed -n 's/^ *"tag_name": *"\([^"]*\)".*/\1/p' | head -1 || true)"
    if [ -n "$tag" ]; then url="https://github.com/$REPO/archive/refs/tags/$tag.tar.gz"
    else tag="main"; url="https://github.com/$REPO/archive/refs/heads/main.tar.gz"; fi
    say "Downloading $NAME ($tag)…"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL "$url" | tar -xz -C "$tmp" --strip-components=1
    rm -rf "$OPT"
    mkdir -p "$(dirname "$OPT")"
    mv "$tmp" "$OPT"
    trap - EXIT
    here="$OPT"
fi

# System packages.
if command -v dnf >/dev/null; then PM=dnf; PKGS=("${DEPS_DNF[@]}"); INSTALL=(sudo dnf install -y)
elif command -v apt-get >/dev/null; then PM=apt; PKGS=("${DEPS_APT[@]}"); INSTALL=(sudo apt-get install -y)
elif command -v pacman >/dev/null; then PM=pacman; PKGS=("${DEPS_PACMAN[@]}"); INSTALL=(sudo pacman -S --needed --noconfirm)
else PM=""; PKGS=(); fi

missing=()
if [ "$DEPS" = 1 ] && [ -n "$PM" ]; then
    case "$PM" in
        dnf) for p in "${PKGS[@]}"; do rpm -q --whatprovides "$p" >/dev/null 2>&1 || missing+=("$p"); done ;;
        apt) for p in "${PKGS[@]}"; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'ok installed' || missing+=("$p"); done ;;
        pacman) for p in "${PKGS[@]}"; do pacman -Q "$p" >/dev/null 2>&1 || missing+=("$p"); done ;;
    esac
fi
if [ ${#missing[@]} -gt 0 ]; then
    say "Installing system packages: ${missing[*]}"
    [ "$PM" = apt ] && sudo apt-get update -qq || true
    if ! "${INSTALL[@]}" "${missing[@]}"; then
        warn "Installing them together failed; trying one at a time."
        for p in "${missing[@]}"; do "${INSTALL[@]}" "$p" >/dev/null 2>&1 || warn "  not available: $p"; done
    fi
fi

# Check that what it needs is really there.
python3 -c 'import dbus, gi' 2>/dev/null ||
    die "$NAME needs Python 3 with dbus-python and PyGObject (python3-dbus and python3-gobject)."
command -v bluetoothctl >/dev/null || warn "Note: BlueZ (bluetoothctl) wasn't found; $NAME talks to the iPhone through it."
command -v canberra-gtk-play >/dev/null || warn "Note: canberra-gtk-play isn't installed, so incoming calls won't ring."
shell_ok=0
if command -v gnome-shell >/dev/null; then
    major="$(gnome-shell --version 2>/dev/null | sed -n 's/^GNOME Shell \([0-9]*\).*/\1/p')"
    for v in $SHELL_VERSIONS; do [ "$major" = "$v" ] && shell_ok=1; done
    [ "$shell_ok" = 1 ] || warn "Note: the top-bar menu is made for GNOME Shell ${SHELL_VERSIONS// / or } (you have ${major:-an unknown version}); it may not load. Notifications still work."
else
    warn "Note: GNOME Shell wasn't found, so there's no top-bar menu; notifications still work."
fi

# Service.
mkdir -p "$BIN" "$UNIT_DIR"
install -m755 "$here/iphone_notify.py" "$BIN/$APP"
cat > "$UNIT_DIR/$APP.service" <<EOF
[Unit]
Description=Mirror iPhone notifications to the desktop
After=graphical-session.target bluetooth.target
PartOf=graphical-session.target

[Service]
ExecStart=%h/.local/bin/$APP
Restart=on-failure
RestartSec=10

[Install]
WantedBy=graphical-session.target
EOF
systemctl --user daemon-reload
systemctl --user enable "$APP.service" >/dev/null 2>&1
systemctl --user restart "$APP.service"

# GNOME Shell extension.
needs_login=0
if command -v gnome-shell >/dev/null; then
    mkdir -p "$EXT_DIR"
    install -m644 "$here"/extension/metadata.json "$here"/extension/*.js "$here"/extension/stylesheet.css "$EXT_DIR/"
    if ! gnome-extensions enable "$UUID" 2>/dev/null; then
        # The running shell hasn't seen the new extension yet (Wayland only scans
        # at login), so add it to the enabled list for the next login.
        current="$(gsettings get org.gnome.shell enabled-extensions 2>/dev/null || echo '@as []')"
        case "$current" in
            *"'$UUID'"*) ;;
            "@as []"|"[]") gsettings set org.gnome.shell enabled-extensions "['$UUID']" ;;
            *) gsettings set org.gnome.shell enabled-extensions "${current%]}, '$UUID']" ;;
        esac
        needs_login=1
    fi
fi

echo
say "✓ $NAME is installed and running."
[ "$needs_login" = 1 ] && echo "  Log out and back in so GNOME Shell loads the top-bar menu."
grep -qs . "${XDG_STATE_HOME:-$HOME/.local/state}/$APP/devices" ||
    echo "  Next, pair your iPhone: Quick Settings › iPhone › Pair new iPhone… (or run: $APP pair)"
echo "  Logs: journalctl --user -u $APP -f"
[ "$here" = "$OPT" ] && echo "  To update, run the same command again. To remove: curl -fsSL https://raw.githubusercontent.com/$REPO/main/install.sh | bash -s -- --uninstall"
exit 0
}

main "$@"
