#!/usr/bin/env bash
# Runs inside the test VM: builds Caelestia's shell and CLI from the AUR, with their AUR dependencies.
# quickshell-git is replaced by Arch's own quickshell (same program, released version).
set -euo pipefail
SKIP=" quickshell-git "   # provided by the repo's quickshell instead
mkdir -p ~/aur

in_repos() { pacman -Si "$1" >/dev/null 2>&1; }
installed() { pacman -Qq "$1" >/dev/null 2>&1 || pacman -Qqs "^$1\$" >/dev/null 2>&1; }

aur_build() {
  local pkg="$1"
  installed "$pkg" && return 0
  [[ "$SKIP" == *" $pkg "* ]] && return 0
  echo ">>> building $pkg from the AUR"
  [[ -d ~/aur/$pkg ]] || git clone -q "https://aur.archlinux.org/$pkg.git" ~/aur/$pkg
  local deps
  deps="$(cd ~/aur/$pkg && makepkg --printsrcinfo | sed -n 's/^\s*\(make\)\?depends = //p' | sed 's/[<>=].*//' | sort -u)"
  for d in $deps; do
    installed "$d" || in_repos "$d" || aur_build "$d"
  done
  # Repo dependencies are installed by makepkg -s; -d skips the check for the ones we replaced (quickshell-git).
  if [[ "$pkg" == caelestia-shell ]]; then
    # Its package asks for quickshell-git by name; the repo's quickshell is the same program.
    (cd ~/aur/$pkg && makepkg -s -d --noconfirm --needed && sudo pacman -U --noconfirm --nodeps --nodeps \
      "$(ls -t ./"$pkg"-[0-9]*.pkg.tar.zst | head -1)")
  else
    (cd ~/aur/$pkg && makepkg -s -i --noconfirm --needed)
  fi
}

# caelestia-shell's own repo dependencies, since -d skips installing them for it.
deps="$(git clone -q https://aur.archlinux.org/caelestia-shell.git ~/aur/caelestia-shell 2>/dev/null; cd ~/aur/caelestia-shell && makepkg --printsrcinfo | sed -n 's/^\s*\(make\)\?depends = //p' | sed 's/[<>=].*//' | sort -u)"
for d in $deps; do
  [[ "$SKIP" == *" $d "* ]] && continue
  if ! installed "$d"; then
    if in_repos "$d"; then sudo pacman -S --noconfirm --needed "$d"; else aur_build "$d"; fi
  fi
done
aur_build caelestia-cli
aur_build caelestia-shell
pacman -Q caelestia-shell caelestia-cli quickshell
