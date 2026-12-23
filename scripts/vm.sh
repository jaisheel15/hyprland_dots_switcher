#!/usr/bin/env bash
# Test dotswitch in a real Hyprland login inside a QEMU VM (the official Arch cloud image).
# Nothing is shared with your session: own kernel, disk, users, D-Bus and systemd.
#
#   scripts/vm.sh create          download + verify the image, first boot (cloud-init), install Hyprland etc.
#   scripts/vm.sh start           boot with a window: logs in automatically and starts Hyprland
#   scripts/vm.sh headless        boot without a window
#   scripts/vm.sh ssh [CMD...]    run a command in the VM as user "tester" (a shell without CMD)
#   scripts/vm.sh hypr CMD...     run a command inside the VM's Hyprland session (hyprctl, grim, dotswitch...)
#   scripts/vm.sh put SRC DEST    copy a file or folder from here into the VM
#   scripts/vm.sh get SRC DEST    copy a file from the VM to here
#   scripts/vm.sh stop            shut the VM down
#   scripts/vm.sh destroy         stop and delete the VM (the downloaded image is kept)
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
VM="${DOTSWITCH_VM_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/dotswitch-vm}"
PORT="${DOTSWITCH_VM_SSH_PORT:-2222}"
SEED_PORT=8765
IMG_URL="https://geo.mirror.pkgbuild.com/images/latest/Arch-Linux-x86_64-cloudimg.qcow2"
KEY="$VM/id_ed25519"

die() { echo "vm: $*" >&2; exit 1; }
running() { [[ -f "$VM/qemu.pid" ]] && kill -0 "$(cat "$VM/qemu.pid")" 2>/dev/null; }

SSH_OPTS=(-i "$KEY" -p "$PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile="$VM/known_hosts"
          -o LogLevel=ERROR -o ConnectTimeout=5)
vssh() { ssh "${SSH_OPTS[@]}" tester@127.0.0.1 "$@"; }

wait_ssh() {
  for _ in $(seq 1 120); do
    vssh true 2>/dev/null && return 0
    running || die "the VM stopped while booting (see $VM/serial.log)"
    sleep 3
  done
  die "no SSH after 6 minutes (see $VM/serial.log)"
}

boot() {  # boot [window|headless] [extra qemu args...]
  local mode="$1"; shift
  running && die "already running"
  local -a display
  if [[ "$mode" == window ]]; then
    display=(-device virtio-vga-gl -display gtk,gl=on,zoom-to-fit=on -device virtio-keyboard-pci -device virtio-tablet-pci)
  else
    # 3D without a window, on a Mesa GPU (QEMU's EGL can't use NVIDIA's render node).
    local rn
    rn="$(for d in /sys/class/drm/renderD*; do case "$(basename "$(readlink "$d/device/driver")")" in
            i915|xe|amdgpu|radeon|virtio_gpu) echo "/dev/dri/$(basename "$d")"; break ;; esac; done)"
    if [[ -n "$rn" ]]; then
      display=(-device virtio-vga-gl -display egl-headless,rendernode="$rn")
    else
      display=(-device virtio-vga -display none)
    fi
  fi
  setsid qemu-system-x86_64 -name dotswitch-vm -enable-kvm -cpu host -smp 4 -m 4096 \
    -drive file="$VM/disk.qcow2",if=virtio,discard=unmap \
    -netdev user,id=n0,hostfwd=tcp:127.0.0.1:"$PORT"-:22 -device virtio-net-pci,netdev=n0 \
    "${display[@]}" -serial file:"$VM/serial.log" -pidfile "$VM/qemu.pid" "$@" \
    > "$VM/qemu.log" 2>&1 < /dev/null &
  sleep 2
  running || { cat "$VM/qemu.log" >&2; die "qemu didn't start"; }
  echo "vm: booting ($mode); waiting for SSH on port $PORT"
  wait_ssh
  echo "vm: up"
}

cmd_create() {
  [[ -f "$VM/disk.qcow2" ]] && die "already created ($VM). Use 'destroy' first to start over."
  mkdir -p "$VM/seed"
  if [[ ! -f "$VM/base.qcow2" ]]; then
    echo "vm: downloading $IMG_URL"
    curl -fL --progress-bar "$IMG_URL" -o "$VM/base.qcow2.part"
    curl -fsSL "$IMG_URL.SHA256" -o "$VM/base.SHA256"
    want="$(cut -d' ' -f1 "$VM/base.SHA256")"
    have="$(sha256sum "$VM/base.qcow2.part" | cut -d' ' -f1)"
    [[ "$want" == "$have" ]] || { rm -f "$VM/base.qcow2.part"; die "checksum mismatch: the download is broken"; }
    mv "$VM/base.qcow2.part" "$VM/base.qcow2"
    echo "vm: image verified ($want)"
  fi
  [[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N "" -C dotswitch-vm -f "$KEY"
  qemu-img create -q -f qcow2 -b "$VM/base.qcow2" -F qcow2 "$VM/disk.qcow2" 20G

  printf 'instance-id: dotswitch-vm\nlocal-hostname: dsvm\n' > "$VM/seed/meta-data"
  cat > "$VM/seed/user-data" <<EOF
#cloud-config
users:
  - name: tester
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
      - $(cat "$KEY.pub")
growpart: {mode: auto, devices: ['/']}
resize_rootfs: true
EOF
  # cloud-init fetches its settings from this little server (the VM reaches the host as 10.0.2.2).
  python3 -m http.server --bind 127.0.0.1 "$SEED_PORT" --directory "$VM/seed" >/dev/null 2>&1 &
  local http=$!
  trap 'kill $http 2>/dev/null || true' EXIT
  boot headless -smbios "type=1,serial=ds=nocloud;s=http://10.0.2.2:$SEED_PORT/"
  kill $http 2>/dev/null || true
  trap - EXIT

  echo "vm: installing packages (Hyprland, quickshell, Qt, fonts...)"
  vssh 'bash -s' < "$REPO/scripts/vm-provision.sh"
  cmd_stop
  echo "vm: created. Start it with: $0 start"
}

cmd_stop() {
  running || { echo "vm: not running"; return 0; }
  vssh sudo systemctl poweroff 2>/dev/null || true
  for _ in $(seq 1 40); do running || break; sleep 1; done
  running && kill "$(cat "$VM/qemu.pid")"
  rm -f "$VM/qemu.pid"
  echo "vm: stopped"
}

case "${1:-}" in
  create) cmd_create ;;
  start) boot window ;;
  headless) boot headless ;;
  ssh) shift; vssh "$@" ;;
  hypr)
    shift
    # Find the session's Hyprland instance and Wayland socket, then run the command inside it.
    vssh 'sig=$(ls -t /run/user/$(id -u)/hypr 2>/dev/null | head -1); [ -n "$sig" ] || { echo "Hyprland is not running in the VM" >&2; exit 1; }
          export XDG_RUNTIME_DIR=/run/user/$(id -u) HYPRLAND_INSTANCE_SIGNATURE=$sig WAYLAND_DISPLAY=wayland-1
          export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
          exec '"$(printf '%q ' "$@")" ;;
  put) scp -q -r -i "$KEY" -P "$PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile="$VM/known_hosts" "$2" "tester@127.0.0.1:$3" ;;
  get) scp -q -r -i "$KEY" -P "$PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile="$VM/known_hosts" "tester@127.0.0.1:$2" "$3" ;;
  stop) cmd_stop ;;
  destroy) cmd_stop; rm -rf "$VM/disk.qcow2" "$VM/seed" "$VM/known_hosts" "$VM"/*.log; echo "vm: deleted (image kept in $VM/base.qcow2)" ;;
  *) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
