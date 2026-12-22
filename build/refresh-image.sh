#!/usr/bin/env bash
# Fast iteration: take the newest built image, re-copy only the VibeCardZero files (rootfs/,
# overlays, panel firmware, DKMS sources), and write a new .img.xz. No apt, no upgrade.
# Use after editing Python/config files. Run as root in WSL:  build/refresh-image.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="$ROOT/build/config.env"
# shellcheck disable=SC1090
[ -f "$CONFIG" ] && . "$CONFIG"
BUILD="${VIBE_BUILD_DIR:-/root/vibe-build}"
OUT="${VIBE_OUT:-$ROOT/out}"
WORK="$BUILD/work"
MNT="$WORK/mnt"

# Source: an explicit .img (modified in place) or .img.xz, else the newest image in $OUT. If there
# is none under the current name, fall back to one made before the rename (czero-os-*): found only
# so it can be refused below.
SRC="${1:-}"
[ -n "$SRC" ] || SRC="$(ls -t "$OUT"/vibecardzero-*.img.xz 2>/dev/null | head -1 || true)"
[ -n "$SRC" ] || SRC="$(ls -t "$OUT"/czero-os-*.img.xz 2>/dev/null | head -1 || true)"
[ -n "$SRC" ] || { echo "No image found in $OUT. Run build/build-image.sh first." >&2; exit 1; }
case "$(basename "$SRC")" in
  czero-os-*)
    echo "$SRC was built before VibeCardZero got its name. refresh-image.sh can't bring it over to the" >&2
    echo "new names (it never touches config.txt, the overlays or DKMS), so run a full build/build-image.sh." >&2
    exit 1 ;;
esac
NAME="vibecardzero-$(date +%Y%m%d-%H%M)"
echo "base: $SRC"
mkdir -p "$OUT"
if [ "${SRC%.img}" != "$SRC" ]; then
  IMG="$SRC"
else
  IMG="$WORK/$NAME.img"
  xz -dc -T0 "$SRC" > "$IMG"
fi

LB="" LR=""
cleanup() {
  set +e
  for m in run sys proc dev; do
    mountpoint -q "$MNT/$m" && umount -R -l "$MNT/$m"
  done
  mountpoint -q "$MNT/boot/firmware" && umount "$MNT/boot/firmware"
  mountpoint -q "$MNT" && umount "$MNT"
  [ -n "$LR" ] && losetup -d "$LR"
  [ -n "$LB" ] && losetup -d "$LB"
}
trap cleanup EXIT
while read -r nr start sectors; do
  case "$nr" in 1) BS=$start BN=$sectors ;; 2) RS=$start RN=$sectors ;; esac
done < <(partx -g -o NR,START,SECTORS "$IMG")
LB=$(losetup -f --show -o $((BS * 512)) --sizelimit $((BN * 512)) "$IMG")
LR=$(losetup -f --show -o $((RS * 512)) --sizelimit $((RN * 512)) "$IMG")
mkdir -p "$MNT"
mount "$LR" "$MNT"
mount "$LB" "$MNT/boot/firmware"

# refresh never rewrites config.txt, so an image whose config.txt still loads the old overlays
# (named for the project's old name) would end up with files its boot configuration doesn't match
if grep -q '^dtoverlay=czero' "$MNT/boot/firmware/config.txt"; then
  echo "This image's config.txt still has dtoverlay=czero (made before the rename)." >&2
  echo "refresh-image.sh can't switch that: run a full build/build-image.sh." >&2
  [ "$IMG" = "$SRC" ] || { sync; trap - EXIT; cleanup; rm -f "$IMG"; }   # the decompressed copy is of no use
  exit 1
fi
rsync -rlt --chmod=D755,F644 "$ROOT/rootfs/" "$MNT/"
chmod 755 "$MNT"/usr/local/bin/* "$MNT"/usr/local/sbin/* \
          "$MNT"/usr/lib/systemd/system-shutdown/vibe.shutdown "$MNT"/opt/vibe/apps/*.py \
          "$MNT"/etc/initramfs-tools/hooks/vibe-splash \
          "$MNT"/etc/initramfs-tools/scripts/local-bottom/vibe-splash
[ -e "$MNT/usr/bin/keyd" ] || ln -sf /usr/bin/keyd.rvaiya "$MNT/usr/local/bin/keyd"
cp "$ROOT/README.md" "$MNT/opt/vibe/README.md"
for dts in "$ROOT"/hw/overlays/*.dts; do
  dtc -@ -q -I dts -O dtb -o "$MNT/boot/firmware/overlays/$(basename "${dts%.dts}").dtbo" "$dts"
done
python3 "$ROOT/tools/mkpanelfw.py" "$ROOT/hw/display/vibe-lcd.txt" "$MNT/usr/lib/firmware/vibe-lcd.bin"
for p in vibe-audio vibe-wifi; do   # sources only: a changed driver gets built by a full build
  install -d "$MNT/usr/src/$p-1.0"
  install -m 644 "$ROOT"/hw/dkms/$p/* "$MNT/usr/src/$p-1.0/"
done
[ -e "$MNT/var/lib/dkms/vibe-wifi" ] \
  || echo "Note: this image was built without the WPA3 fix (vibe-wifi). It needs a full build/build-image.sh."
# re-create enablement symlinks for any new units
for unit in vibe-early.service vibe-splash.service vibed.service vibe-firstboot.service vibe-bt-audio.service \
            vibe-cloud-init-off.service vibe-ssh-close.service; do
  systemctl --root="$MNT" enable "$unit" >/dev/null 2>&1 || true
done
systemctl --root="$MNT" disable e2scrub_reap.service rpi-eeprom-update.service >/dev/null 2>&1 || true
# the early boot banner lives in the initramfs (LCD driver, picture): rebuild it in a chroot
mount --rbind /dev "$MNT/dev" && mount --make-rslave "$MNT/dev"
mount -t proc proc "$MNT/proc"
mount -t sysfs sys "$MNT/sys"
mount -t tmpfs tmpfs "$MNT/run"
QEMU=
if ! grep -q '^flags:.*F' /proc/sys/fs/binfmt_misc/qemu-aarch64 2>/dev/null \
   && [ ! -e "$MNT/usr/bin/qemu-aarch64-static" ]; then
  cp /usr/bin/qemu-aarch64-static "$MNT/usr/bin/" && QEMU=1
fi
chroot "$MNT" /usr/bin/env -i HOME=/root TERM=dumb LANG=C.UTF-8 \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin update-initramfs -u -k all
for m in run sys proc dev; do umount -R -l "$MNT/$m"; done
[ -z "$QEMU" ] || rm -f "$MNT/usr/bin/qemu-aarch64-static"
sync
fstrim "$MNT" || true
cleanup
set -e
trap - EXIT
LB="" LR=""

xz -T0 -6 -c "$IMG" > "$OUT/$NAME.img.xz"
( cd "$OUT" && sha256sum "$NAME.img.xz" > "$NAME.img.xz.sha256" )
rm -f "$IMG"
echo "Done: $OUT/$NAME.img.xz"
