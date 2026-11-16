#!/usr/bin/env bash
# Mount the cached base image read-only and print the bits the build depends on.
set -euo pipefail
BUILD="${CZERO_BUILD_DIR:-/root/czero-build}"
XZ="$(ls -t "$BUILD"/cache/*.img.xz | head -1)"
IMG="$BUILD/work/inspect.img"
MNT="$BUILD/work/inspect-mnt"
mkdir -p "$BUILD/work" "$MNT"
[ -f "$IMG" ] || xz -dc -T0 "$XZ" > "$IMG"

while read -r nr start sectors; do
  case "$nr" in 1) BS=$start BN=$sectors ;; 2) RS=$start RN=$sectors ;; esac
done < <(partx -g -o NR,START,SECTORS "$IMG")
LR=$(losetup -f --show -r -o $((RS*512)) --sizelimit $((RN*512)) "$IMG")
LB=$(losetup -f --show -r -o $((BS*512)) --sizelimit $((BN*512)) "$IMG")
trap 'umount "$MNT/boot/firmware" 2>/dev/null; umount "$MNT" 2>/dev/null; losetup -d "$LR" "$LB"' EXIT
mount -o ro "$LR" "$MNT"
mount -o ro "$LB" "$MNT/boot/firmware"

echo "=== image: $(basename "$XZ"), boot ${BN} sectors, root ${RN} sectors"
echo "=== config.txt";   cat "$MNT/boot/firmware/config.txt"
echo "=== cmdline.txt";  cat "$MNT/boot/firmware/cmdline.txt"
echo "=== os-release";   grep -E 'PRETTY|VERSION_ID' "$MNT/etc/os-release"
echo "=== kernels";      ls "$MNT/lib/modules"; ls "$MNT/boot/firmware" | grep -E 'kernel|initramfs|cm0|zero-2' || true
echo "=== passwd uid>=1000"; awk -F: '$3>=1000 && $3<65534' "$MNT/etc/passwd"
echo "=== userconf-pi";  ls "$MNT/usr/lib/userconf-pi" 2>/dev/null || echo none
echo "=== first-boot related units"; ls "$MNT/lib/systemd/system" | grep -Ei 'userconf|firstboot|first-boot|rpi-|cloud|resize|regenerate' || true
echo "=== wants";        ls "$MNT/etc/systemd/system/multi-user.target.wants" | tr '\n' ' '; echo
echo "=== python";       ls "$MNT/usr/bin" | grep -E '^python3(\.[0-9]+)?$' | tr '\n' ' '; echo
echo "=== tools present"; for t in nmcli nmtui amixer aplay rpicam-hello con2fbmap pinctrl gpiomon i2cdetect setfont keyd openssl raspi-config ir-ctl evtest tmux git; do
  if [ -e "$MNT/usr/bin/$t" ] || [ -e "$MNT/usr/sbin/$t" ] || [ -e "$MNT/bin/$t" ]; then printf '%s ' "$t"; else printf '(no %s) ' "$t"; fi; done; echo
echo "=== console fonts"; ls "$MNT/usr/share/consolefonts" 2>/dev/null | grep -i terminus | head -20
echo "=== default/keyboard"; cat "$MNT/etc/default/keyboard"
echo "=== overlays of interest"; ls "$MNT/boot/firmware/overlays" | grep -Ei '^(imx219|gpio-ir|dwc2|mipi-dbi|i2c-rtc|vc4-kms-v3d)' | tr '\n' ' '; echo
echo "=== dtbs for zero/cm0"; ls "$MNT/boot/firmware" | grep -E 'bcm2710' | tr '\n' ' '; echo
echo "=== kernel modules of interest"; K=$(ls "$MNT/lib/modules" | grep v8 | head -1); for m in tca8418_keypad panel-mipi-dbi rtc-ds1307 snd-soc-es8389 snd-soc-simple-card bq27xxx_battery_i2c bmi270_i2c gpio-ir-recv gpio-ir-tx sr9800 sr9700 imx219; do f=$(find "$MNT/lib/modules/$K" -name "$m.ko*" | head -1); [ -n "$f" ] && printf '%s ' "$m" || printf '(no %s) ' "$m"; done; echo
