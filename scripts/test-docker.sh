#!/usr/bin/env bash
# Run the dotswitch tests inside a throwaway Arch container.
#   - no network, read-only root filesystem, source mounted read-only
#   - HOME is a tmpfs, so nothing can touch your real machine
# Usage: scripts/test-docker.sh [--rebuild] [extra unittest args...]
#        scripts/test-docker.sh --shell     # poke around inside the sandbox
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=dotswitch-test

if [[ "${1:-}" == "--rebuild" ]] || ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  [[ "${1:-}" == "--rebuild" ]] && shift
  docker build -t "$IMAGE" -f docker/Dockerfile docker
fi

run=(docker run --rm --network none --read-only
     --tmpfs /tmp:exec --tmpfs /home/tester:uid=1000,gid=1000
     -v "$PWD:/src:ro" -e HOME=/home/tester)

if [[ "${1:-}" == "--shell" ]]; then
  exec "${run[@]}" -it "$IMAGE" bash
fi
exec "${run[@]}" "$IMAGE" python -m unittest -v "$@"
