#!/usr/bin/env bash
# Build VibeCardZero: the official Raspberry Pi OS Lite (arm64) image + CardputerZero support.
# This script prepares the image (base, mounts, chroot) and runs install.sh --image inside it;
# install.sh holds the steps themselves, so a live install on a running Pi is the same thing.
#
# Run as root on a Debian/Ubuntu host (WSL is fine) with:
#   apt install qemu-user-static binfmt-support parted dosfstools e2fsprogs fdisk xz-utils \
#               device-tree-compiler python3 curl rsync initramfs-tools-core zstd
#   build/build-image.sh [build/config.env]
#
# Output: $VIBE_OUT/vibecardzero-<date>.img.xz  (flash with Raspberry Pi Imager -> "Use custom")
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${1:-$ROOT/build/config.env}"
# shellcheck disable=SC1090
[ -f "$CONFIG" ] && . "$CONFIG"

BUILD="${VIBE_BUILD_DIR:-/root/vibe-build}"
OUT="${VIBE_OUT:-$ROOT/out}"
HOSTNAME_DEFAULT="${VIBE_HOSTNAME:-cardputer}"
EXTRA_MB="${VIBE_EXTRA_MB:-1536}"
VERSION="$(date +%Y%m%d-%H%M)"
NAME="vibecardzero-$VERSION"
WORK="$BUILD/work"
MNT="$WORK/mnt"
IMG="$WORK/$NAME.img"
LOG="$BUILD/logs/$NAME.log"

mkdir -p "$WORK" "$MNT" "$OUT" "$(dirname "$LOG")"
exec > >(tee -a "$LOG") 2>&1
log() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
if grep -rIl $'\r' "$ROOT/rootfs" "$ROOT/hw" "$ROOT/build" "$ROOT/tools" "$ROOT/install.sh" 2>/dev/null | grep -q .; then
  echo "CRLF line endings found - fix these files first:"; grep -rIl $'\r' "$ROOT/rootfs" "$ROOT/hw" "$ROOT/build" "$ROOT/tools" "$ROOT/install.sh"
  exit 1
fi

LOOP_ROOT="" LOOP_BOOT=""
cleanup() {
  set +e
  rm -f "$MNT/usr/sbin/policy-rc.d"
  if [ -n "${RESOLV_BACKUP:-}" ]; then
    rm -f "$MNT/etc/resolv.conf"; mv "$RESOLV_BACKUP" "$MNT/etc/resolv.conf"
  fi
  for m in run proc sys dev boot/firmware; do
    mountpoint -q "$MNT/$m" && umount -R -l "$MNT/$m"
  done
  mountpoint -q "$MNT" && umount -l "$MNT"
  [ -n "$LOOP_ROOT" ] && losetup -d "$LOOP_ROOT"
  [ -n "$LOOP_BOOT" ] && losetup -d "$LOOP_BOOT"
}
trap cleanup EXIT

in_chroot() {
  chroot "$MNT" /usr/bin/env -i HOME=/root TERM=dumb LANG=C.UTF-8 \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    DEBIAN_FRONTEND=noninteractive "$@"
}

# ---------------------------------------------------------------------------
log "Base image"
BASE_XZ="$(bash "$ROOT/build/fetch-base.sh" "$BUILD/cache" | tail -1)"
echo "$BASE_XZ"
xz -dc -T0 "$BASE_XZ" > "$IMG"

log "Grow root filesystem by ${EXTRA_MB} MB"
truncate -s "+${EXTRA_MB}M" "$IMG"
parted -s "$IMG" resizepart 2 100%
while read -r nr start sectors; do
  case "$nr" in 1) BS=$start BN=$sectors ;; 2) RS=$start RN=$sectors ;; esac
done < <(partx -g -o NR,START,SECTORS "$IMG")
LOOP_BOOT=$(losetup -f --show -o $((BS * 512)) --sizelimit $((BN * 512)) "$IMG")
LOOP_ROOT=$(losetup -f --show -o $((RS * 512)) --sizelimit $((RN * 512)) "$IMG")
e2fsck -pf "$LOOP_ROOT" || [ $? -le 1 ]
resize2fs "$LOOP_ROOT"

mount "$LOOP_ROOT" "$MNT"
mount "$LOOP_BOOT" "$MNT/boot/firmware"
mount --rbind /dev "$MNT/dev" && mount --make-rslave "$MNT/dev"
mount -t proc proc "$MNT/proc"
mount -t sysfs sys "$MNT/sys"
mount -t tmpfs tmpfs "$MNT/run"

if ! grep -q '^flags:.*F' /proc/sys/fs/binfmt_misc/qemu-aarch64 2>/dev/null; then
  cp /usr/bin/qemu-aarch64-static "$MNT/usr/bin/"
fi
printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"
chmod 755 "$MNT/usr/sbin/policy-rc.d"
RESOLV_BACKUP="$MNT/etc/resolv.conf.vibe-orig"
mv "$MNT/etc/resolv.conf" "$RESOLV_BACKUP" 2>/dev/null || touch "$RESOLV_BACKUP"
cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"

# ---------------------------------------------------------------------------
# Every step that turns Pi OS into VibeCardZero lives in install.sh, the same script people run on a
# live Pi. It runs here inside the chroot with --image (full kernel clean-up, tailscaled left
# off, no first-boot shortcut). env -i drops the environment, so settings go in as NAME=VALUE.
log "Install VibeCardZero (install.sh --image)"
SRC_IN_IMG="$MNT/tmp/vibe-src"
rm -rf "$SRC_IN_IMG"
mkdir -p "$SRC_IN_IMG"
rsync -rlt --exclude=.git --exclude=out "$ROOT/" "$SRC_IN_IMG/"
ENVARGS=("VIBE_HOSTNAME=$HOSTNAME_DEFAULT")
[ -n "${VIBE_WIFI_COUNTRY:-}" ] && ENVARGS+=("VIBE_WIFI_COUNTRY=$VIBE_WIFI_COUNTRY")
[ -n "${VIBE_TIMEZONE:-}" ] && ENVARGS+=("VIBE_TIMEZONE=$VIBE_TIMEZONE")
in_chroot "${ENVARGS[@]}" bash /tmp/vibe-src/install.sh --image
rm -rf "$SRC_IN_IMG"

# ---------------------------------------------------------------------------
log "Clean up and shrink"
in_chroot apt-get clean
rm -rf "$MNT"/var/lib/apt/lists/* "$MNT"/root/.bash_history "$MNT"/var/cache/debconf/*-old
df -h "$MNT" | tail -1 || true
fstrim -v "$MNT" || true
cleanup
set -e
trap - EXIT
LOOP_ROOT="" LOOP_BOOT=""

log "Compress"
xz -T0 -6 -c "$IMG" > "$OUT/$NAME.img.xz"
( cd "$OUT" && sha256sum "$NAME.img.xz" > "$NAME.img.xz.sha256" )
rm -f "$IMG"
ls -la "$OUT/$NAME.img.xz"
log "Done: $OUT/$NAME.img.xz"
