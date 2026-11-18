#!/usr/bin/env bash
# Fast iteration: take the newest built image, re-copy only the czero-os files (rootfs/,
# overlays, panel firmware, DKMS sources), and write a new .img.xz. No apt, no upgrade.
# Use after editing Python/config files. Run as root in WSL:  build/refresh-image.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG="$ROOT/build/config.env"
# shellcheck disable=SC1090
[ -f "$CONFIG" ] && . "$CONFIG"
BUILD="${CZERO_BUILD_DIR:-/root/czero-build}"
OUT="${CZERO_OUT:-$ROOT/out}"
WORK="$BUILD/work"
MNT="$WORK/mnt"

# Source: an explicit .img (modified in place) or .img.xz, else the newest image in $OUT
SRC="${1:-$(ls -t "$OUT"/czero-os-*.img.xz | head -1)}"
NAME="czero-os-$(date +%Y%m%d-%H%M)"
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

rsync -rlt --chmod=D755,F644 "$ROOT/rootfs/" "$MNT/"
rm -f "$MNT/usr/local/bin/czero"     # the launcher is called vibe now
chmod 755 "$MNT"/usr/local/bin/* "$MNT"/usr/local/sbin/* \
          "$MNT"/usr/lib/systemd/system-shutdown/czero.shutdown "$MNT"/opt/czero/apps/*.py
[ -e "$MNT/usr/bin/keyd" ] || ln -sf /usr/bin/keyd.rvaiya "$MNT/usr/local/bin/keyd"
cp "$ROOT/README.md" "$MNT/opt/czero/README.md"
for dts in "$ROOT"/hw/overlays/*.dts; do
  dtc -@ -q -I dts -O dtb -o "$MNT/boot/firmware/overlays/$(basename "${dts%.dts}").dtbo" "$dts"
done
python3 "$ROOT/tools/mkpanelfw.py" "$ROOT/hw/display/czero-lcd.txt" "$MNT/usr/lib/firmware/czero-lcd.bin"
install -m 644 "$ROOT"/hw/dkms/czero-audio/* "$MNT/usr/src/czero-audio-1.0/"
# re-create enablement symlinks for any new units
for unit in czero-early.service czerod.service czero-firstboot.service; do
  systemctl --root="$MNT" enable "$unit" >/dev/null 2>&1 || true
done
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
