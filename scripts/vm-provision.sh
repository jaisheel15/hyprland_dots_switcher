#!/usr/bin/env bash
# Runs inside the test VM (as user "tester", via scripts/vm.sh create): installs a Hyprland desktop
# and logs in to it automatically on tty1.
set -euxo pipefail

sudo pacman-key --init >/dev/null 2>&1 || true
sudo pacman -Syu --noconfirm --needed \
  base-devel git python dconf libnotify jq \
  hyprland xdg-desktop-portal-hyprland hypridle hyprlock hyprpicker \
  quickshell qt6-wayland qt6-svg qt6-declarative qt6-5compat qt6-imageformats qt6-multimedia qt6-positioning \
  qt6-sensors qt6-tools qt6-translations qt6-virtualkeyboard \
  foot kitty fuzzel wl-clipboard cliphist grim slurp brightnessctl playerctl \
  pipewire pipewire-pulse wireplumber bluez-utils \
  noto-fonts ttf-dejavu ttf-jetbrains-mono-nerd adw-gtk-theme papirus-icon-theme \
  mesa vulkan-swrast

# Log in on tty1 automatically and start Hyprland there.
sudo mkdir -p /etc/systemd/system/getty@tty1.service.d
sudo tee /etc/systemd/system/getty@tty1.service.d/autologin.conf >/dev/null <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty -o '-p -f -- \\u' --noclear --autologin tester %I $TERM
EOF
cat > ~/.bash_profile <<'EOF'
[[ -f ~/.bashrc ]] && . ~/.bashrc
if [[ -z "${WAYLAND_DISPLAY:-}" && "$(tty)" == /dev/tty1 ]]; then
  exec Hyprland > ~/hyprland.log 2>&1
fi
EOF
Hyprland --version | head -1
