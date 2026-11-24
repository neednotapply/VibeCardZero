#!/usr/bin/env bash
# Build czero-os: the official Raspberry Pi OS Lite (arm64) image + CardputerZero support.
#
# Run as root on a Debian/Ubuntu host (WSL is fine) with:
#   apt install qemu-user-static binfmt-support parted dosfstools e2fsprogs fdisk xz-utils \
#               device-tree-compiler python3 curl rsync
#   build/build-image.sh [build/config.env]
#
# Output: $CZERO_OUT/czero-os-<date>.img.xz  (flash with Raspberry Pi Imager -> "Use custom")
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="${1:-$ROOT/build/config.env}"
# shellcheck disable=SC1090
[ -f "$CONFIG" ] && . "$CONFIG"

BUILD="${CZERO_BUILD_DIR:-/root/czero-build}"
OUT="${CZERO_OUT:-$ROOT/out}"
HOSTNAME_DEFAULT="${CZERO_HOSTNAME:-cardputer}"
EXTRA_MB="${CZERO_EXTRA_MB:-1536}"
VERSION="$(date +%Y%m%d-%H%M)"
NAME="czero-os-$VERSION"
WORK="$BUILD/work"
MNT="$WORK/mnt"
IMG="$WORK/$NAME.img"
LOG="$BUILD/logs/$NAME.log"

PACKAGES=(
  keyd                 # Sym / Fn layers
  fbset                # fbset / con2fbmap for debugging (czero.console does its own ioctls)
  i2c-tools            # i2cdetect & friends
  util-linux-extra     # hwclock (RTC)
  alsa-utils           # amixer, aplay, arecord, speaker-test
  dkms gcc make linux-headers-rpi-v8   # builds the ES8389 codec + amp drivers per kernel
  bluez evtest tmux git
)

mkdir -p "$WORK" "$MNT" "$OUT" "$(dirname "$LOG")"
exec > >(tee -a "$LOG") 2>&1
log() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
if grep -rIl $'\r' "$ROOT/rootfs" "$ROOT/hw" "$ROOT/build" "$ROOT/tools" 2>/dev/null | grep -q .; then
  echo "CRLF line endings found - fix these files first:"; grep -rIl $'\r' "$ROOT/rootfs" "$ROOT/hw" "$ROOT/build" "$ROOT/tools"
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
RESOLV_BACKUP="$MNT/etc/resolv.conf.czero-orig"
mv "$MNT/etc/resolv.conf" "$RESOLV_BACKUP" 2>/dev/null || touch "$RESOLV_BACKUP"
cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"

# ---------------------------------------------------------------------------
log "Packages (full upgrade so kernel and headers match)"
in_chroot apt-get update
in_chroot apt-get -y purge 'linux-image-rpi-2712' '~nlinux-image-.*-rpi-2712' || true
in_chroot apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
in_chroot apt-get -y install --no-install-recommends "${PACKAGES[@]}"

log "Tailscale (Tailscale's own apt source, same as its install script)"
# the subshell keeps os-release's NAME and VERSION away from this script's variables
TS_CODENAME="$(. "$MNT/etc/os-release" && echo "${VERSION_CODENAME:-}")"
[ -n "$TS_CODENAME" ] || { echo "no VERSION_CODENAME in os-release" >&2; exit 1; }
mkdir -p "$MNT/usr/share/keyrings" "$MNT/etc/apt/sources.list.d"
curl -fsSL --retry 3 "https://pkgs.tailscale.com/stable/debian/$TS_CODENAME.noarmor.gpg" \
  -o "$MNT/usr/share/keyrings/tailscale-archive-keyring.gpg"
curl -fsSL --retry 3 "https://pkgs.tailscale.com/stable/debian/$TS_CODENAME.tailscale-keyring.list" \
  -o "$MNT/etc/apt/sources.list.d/tailscale.list"
chmod 644 "$MNT/usr/share/keyrings/tailscale-archive-keyring.gpg" "$MNT/etc/apt/sources.list.d/tailscale.list"
in_chroot apt-get update
# The keyring package is only a Recommends, but it keeps the signing key current: without it a
# key rotation would break apt-get update, and with it every system update. The script installs it.
in_chroot apt-get -y install --no-install-recommends tailscale tailscale-archive-keyring

in_chroot apt-get -y autoremove --purge

# apt keeps the image's original kernel next to the upgraded one; only the newest boots
KVERS=$(ls "$MNT/lib/modules" | grep -E 'rpi-v8$' | sort -V)
NEWEST=$(echo "$KVERS" | tail -1)
for k in $KVERS; do
  [ "$k" = "$NEWEST" ] && continue
  in_chroot apt-get -y purge "linux-image-$k" "linux-headers-$k" || true
  rm -rf "$MNT/lib/modules/$k"
done
KVERS="$NEWEST"
echo "kernel: $KVERS"

# ---------------------------------------------------------------------------
log "czero-os files"
rsync -rlt --chmod=D755,F644 "$ROOT/rootfs/" "$MNT/"
chmod 755 "$MNT"/usr/local/bin/* "$MNT"/usr/local/sbin/* \
          "$MNT"/usr/lib/systemd/system-shutdown/czero.shutdown "$MNT"/opt/czero/apps/*.py \
          "$MNT"/etc/initramfs-tools/hooks/czero-splash \
          "$MNT"/etc/initramfs-tools/scripts/local-bottom/czero-splash
cp "$ROOT/README.md" "$MNT/opt/czero/README.md"
# Debian ships keyd as keyd.rvaiya; give it its usual name
[ -e "$MNT/usr/bin/keyd" ] || ln -sf /usr/bin/keyd.rvaiya "$MNT/usr/local/bin/keyd"
echo /opt/czero/lib > "$MNT/usr/lib/python3/dist-packages/czero.pth"
install -d -m 2775 -g i2c "$MNT/var/lib/czero" 2>/dev/null || install -d -m 2775 "$MNT/var/lib/czero"
in_chroot chgrp i2c /var/lib/czero || true

log "Device-tree overlays and firmware"
for dts in "$ROOT"/hw/overlays/*.dts; do
  n=$(basename "${dts%.dts}")
  dtc -@ -q -I dts -O dtb -o "$MNT/boot/firmware/overlays/$n.dtbo" "$dts"
  echo "  overlays/$n.dtbo"
done
python3 "$ROOT/tools/mkpanelfw.py" "$ROOT/hw/display/czero-lcd.txt" "$MNT/usr/lib/firmware/czero-lcd.bin"
install -m 644 "$ROOT/hw/firmware/bmi270-config.bin" "$MNT/usr/lib/firmware/"
install -m 644 "$ROOT/hw/firmware/bmi270-config.LICENSE" "$MNT/usr/lib/firmware/"

log "Audio driver (DKMS)"
rm -rf "$MNT/usr/src/czero-audio-1.0"
install -d "$MNT/usr/src/czero-audio-1.0"
install -m 644 "$ROOT"/hw/dkms/czero-audio/* "$MNT/usr/src/czero-audio-1.0/"
in_chroot dkms add czero-audio/1.0 || true
for k in $KVERS; do
  # the build symlink is absolute, so test it from inside the chroot
  if in_chroot test -e "/lib/modules/$k/build"; then
    in_chroot dkms install czero-audio/1.0 -k "$k"
  else
    echo "  (no headers for $k, skipped)"
  fi
done
ls "$MNT"/lib/modules/*/updates/dkms/ 2>/dev/null || { echo "audio driver was not built"; exit 1; }
in_chroot dkms status

log "Initramfs (early boot banner: LCD driver, its firmware, the picture)"
in_chroot update-initramfs -u -k "$KVERS"

log "Boot configuration"
CFG="$MNT/boot/firmware/config.txt"
sed -i -e 's/^#dtparam=i2c_arm=on/dtparam=i2c_arm=on/' \
       -e 's/^#dtparam=i2s=on/dtparam=i2s=on/' \
       -e 's/^#dtparam=spi=on/dtparam=spi=on/' \
       -e 's/^dtparam=audio=on/dtparam=audio=off/' \
       -e 's/^camera_auto_detect=1/camera_auto_detect=0/' \
       -e 's/^dtoverlay=vc4-kms-v3d$/dtoverlay=vc4-kms-v3d,cma-64/' "$CFG"
grep -q 'czero-os' "$CFG" || cat "$ROOT/hw/boot/config-czero.txt" >> "$CFG"
CMD="$MNT/boot/firmware/cmdline.txt"
sed -i -e 's/console=serial0,115200 //' -e 's/ quiet//' "$CMD"
grep -q consoleblank "$CMD" || sed -i 's/$/ consoleblank=0/' "$CMD"
echo "--- config.txt (tail)"; tail -14 "$CFG"
echo "--- cmdline.txt"; cat "$CMD"

log "System settings"
sed -i 's/^XKBLAYOUT=.*/XKBLAYOUT="us"/' "$MNT/etc/default/keyboard"
CS="$MNT/etc/default/console-setup"
grep -q '^FONTFACE=' "$CS" && sed -i 's/^FONTFACE=.*/FONTFACE="Terminus"/' "$CS" || echo 'FONTFACE="Terminus"' >> "$CS"
grep -q '^FONTSIZE=' "$CS" && sed -i 's/^FONTSIZE=.*/FONTSIZE="6x12"/' "$CS" || echo 'FONTSIZE="6x12"' >> "$CS"
OLDHOST=$(cat "$MNT/etc/hostname")
echo "$HOSTNAME_DEFAULT" > "$MNT/etc/hostname"
sed -i "s/127\.0\.1\.1.*$OLDHOST/127.0.1.1\t$HOSTNAME_DEFAULT/" "$MNT/etc/hosts"
if [ -n "${CZERO_WIFI_COUNTRY:-}" ]; then
  in_chroot raspi-config nonint do_wifi_country "$CZERO_WIFI_COUNTRY" || true
fi
if [ -n "${CZERO_TIMEZONE:-}" ]; then
  ln -sf "/usr/share/zoneinfo/$CZERO_TIMEZONE" "$MNT/etc/localtime"
  echo "$CZERO_TIMEZONE" > "$MNT/etc/timezone"
fi

in_chroot systemctl enable czero-early.service czero-splash.service czerod.service czero-firstboot.service keyd.service
in_chroot systemctl mask userconfig.service
# The tailscale deb enables its daemon. It does nothing until signed in and idles at about 25 MB of a
# 512 MB device, so Settings > Network > Tailscale enables it at sign-in instead.
in_chroot systemctl disable tailscaled.service
in_chroot systemctl list-unit-files 'czero*' keyd.service userconfig.service --no-pager || true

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
