#!/usr/bin/env bash
# Prepare packaging/aur for a released version: checks the versions agree, downloads the tagged
# GitHub tarball, writes its checksum into the PKGBUILD, regenerates .SRCINFO and test-builds it.
#   scripts/aur-release.sh            (after pushing the tag vX.Y.Z)
set -euo pipefail
cd "$(dirname "$0")/.."
ver="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')"
pkgver="$(sed -n 's/^pkgver=//p' packaging/aur/PKGBUILD)"
initver="$(python3 -c 'import dotswitch; print(dotswitch.__version__)')"
[[ "$ver" == "$pkgver" && "$ver" == "$initver" ]] || { echo "versions differ: pyproject $ver, PKGBUILD $pkgver, __init__ $initver" >&2; exit 1; }
git rev-parse -q --verify "refs/tags/v$ver" >/dev/null || { echo "tag v$ver doesn't exist: git tag v$ver && git push origin v$ver" >&2; exit 1; }

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
url="$(sed -n 's/^url="\(.*\)"$/\1/p' packaging/aur/PKGBUILD)/archive/refs/tags/v$ver.tar.gz"
echo "downloading $url"
curl -fsSL "$url" -o "$work/dotswitch-$ver.tar.gz"
sum="$(sha256sum "$work/dotswitch-$ver.tar.gz" | cut -d' ' -f1)"
sed -i "s/^sha256sums=.*/sha256sums=('$sum')/" packaging/aur/PKGBUILD
(cd packaging/aur && makepkg --printsrcinfo > .SRCINFO)
echo "checksum $sum written; .SRCINFO regenerated"

cp packaging/aur/PKGBUILD "$work/"
(cd "$work" && env -u HYPRLAND_INSTANCE_SIGNATURE makepkg -f --noconfirm >/dev/null) && echo "test build OK"
echo "now copy packaging/aur/PKGBUILD and .SRCINFO into your AUR clone, commit and push (see packaging/aur/README.md)"
