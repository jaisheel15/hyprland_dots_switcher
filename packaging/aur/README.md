# AUR package

`PKGBUILD` builds dotswitch from the tagged GitHub release, runs the tests (in a throwaway home), and installs
it as a normal Python package (`/usr/bin/dotswitch`).

## Publishing the first time

1. Make an account on <https://aur.archlinux.org> and add an SSH public key under *My Account*. A separate key
   is best: `ssh-keygen -t ed25519 -f ~/.ssh/aur`.
2. Tell SSH to use it, in `~/.ssh/config`:
   ```
   Host aur.archlinux.org
     IdentityFile ~/.ssh/aur
     User aur
   ```
3. Tag the release and fill in the checksum:
   ```bash
   git tag v0.1.0 && git push origin v0.1.0
   scripts/aur-release.sh
   ```
4. Clone the (empty) AUR repo, copy the two files in, and push:
   ```bash
   git clone ssh://aur@aur.archlinux.org/dotswitch.git ~/aur/dotswitch
   cp packaging/aur/PKGBUILD packaging/aur/.SRCINFO ~/aur/dotswitch/
   cd ~/aur/dotswitch && git add PKGBUILD .SRCINFO && git commit -m "dotswitch 0.1.0" && git push
   ```
   The AUR repo must be on the `master` branch. Then anyone can `paru -S dotswitch`.

## A new version

1. Bump the version in `pyproject.toml`, `dotswitch/__init__.py` and `packaging/aur/PKGBUILD` (set `pkgrel=1`);
   a test checks they agree.
2. Commit, then `git tag vX.Y.Z && git push origin main vX.Y.Z`.
3. `scripts/aur-release.sh`, then copy `PKGBUILD` and `.SRCINFO` to the AUR clone, commit and push.

For a packaging-only fix (same version), bump `pkgrel` instead and skip the tag.
