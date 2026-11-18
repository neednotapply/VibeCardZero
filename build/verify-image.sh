#!/usr/bin/env bash
# Sanity-check a built image without booting it: mounts it read-only and checks that every
# czero-os piece is in place. Usage (root, WSL): build/verify-image.sh [image.img.xz]
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${1:-$(ls -t "$ROOT"/out/czero-os-*.img.xz | head -1)}"
WORK="${CZERO_BUILD_DIR:-/root/czero-build}/work"
IMG="$WORK/verify.img"
MNT="$WORK/verify-mnt"
mkdir -p "$MNT"
echo "image: $SRC"
xz -dc -T0 "$SRC" > "$IMG"
while read -r nr start sectors; do
  case "$nr" in 1) BS=$start BN=$sectors ;; 2) RS=$start RN=$sectors ;; esac
done < <(partx -g -o NR,START,SECTORS "$IMG")
LR=$(losetup -f --show -r -o $((RS * 512)) --sizelimit $((RN * 512)) "$IMG")
LB=$(losetup -f --show -r -o $((BS * 512)) --sizelimit $((BN * 512)) "$IMG")
trap 'umount "$MNT/boot/firmware" "$MNT" 2>/dev/null; losetup -d "$LR" "$LB"; rm -f "$IMG"' EXIT
mount -o ro "$LR" "$MNT"
mount -o ro "$LB" "$MNT/boot/firmware"

FAIL=0
check() { if eval "$2" >/dev/null 2>&1; then echo "  ok    $1"; else echo "  FAIL  $1"; FAIL=1; fi; }
B="$MNT/boot/firmware"
K=$(ls "$MNT/lib/modules" | grep rpi-v8 | sort -V | tail -1)
echo "kernel: $K"
check "overlay czero.dtbo"            "[ -s $B/overlays/czero.dtbo ]"
check "overlay czero-audio.dtbo"      "[ -s $B/overlays/czero-audio.dtbo ]"
check "config.txt loads czero"        "grep -qx 'dtoverlay=czero' $B/config.txt"
check "config.txt i2c/spi/i2s on"     "grep -qx 'dtparam=i2c_arm=on' $B/config.txt && grep -qx 'dtparam=spi=on' $B/config.txt && grep -qx 'dtparam=i2s=on' $B/config.txt"
check "cmdline: no serial console"    "! grep -q serial0 $B/cmdline.txt"
check "panel firmware"                "[ -s $MNT/usr/lib/firmware/czero-lcd.bin ]"
check "bmi270 config blob"            "[ \$(stat -c%s $MNT/usr/lib/firmware/bmi270-config.bin) = 8192 ]"
check "tca8418 module"                "find $MNT/lib/modules/$K -name 'tca8418_keypad.ko*' | grep -q ."
check "panel-mipi-dbi module"         "find $MNT/lib/modules/$K -name 'panel-mipi-dbi.ko*' | grep -q ."
check "es8389 module"                 "find $MNT/lib/modules/$K -name 'snd-soc-es8389.ko*' | grep -q ."
check "simple-amplifier module (dkms)" "find $MNT/lib/modules/$K -name 'snd-soc-simple-amplifier.ko*' | grep -q ."
check "dkms source"                   "[ -f $MNT/usr/src/czero-audio-1.0/dkms.conf ]"
check "kernel8.img present"           "[ -s $B/kernel8.img ]"
check "keyd + alias"                  "[ -x $MNT/usr/bin/keyd.rvaiya ] && [ -L $MNT/usr/local/bin/keyd ]"
check "keyd config"                   "[ -f $MNT/etc/keyd/czero.conf ]"
check "czero python package"          "ls $MNT/opt/czero/lib/czero/{tui,theme,apps,launcher,share,console,mirror,log}.py && [ -f $MNT/usr/lib/python3/dist-packages/czero.pth ]"
check "kit version set"               "grep -q '^__version__ = \"[0-9.]*\"' $MNT/opt/czero/lib/czero/__init__.py"
check "vibe / czero-ctl / czerod exec" "[ -x $MNT/usr/local/bin/vibe ] && [ -x $MNT/usr/local/bin/czero-ctl ] && [ -x $MNT/usr/local/sbin/czerod ]"
check "no old czero command"          "[ ! -e $MNT/usr/local/bin/czero ]"
check "tty1 autologin"                "grep -q vibe-getty $MNT/etc/systemd/system/getty@tty1.service.d/vibe-autologin.conf && [ -x $MNT/usr/local/sbin/vibe-getty ] && [ -x $MNT/sbin/agetty ]"
check "launcher at login"             "grep -q vibe $MNT/etc/profile.d/vibe.sh"
check "apps"                          "[ -x $MNT/opt/czero/apps/settings.py ] && [ -x $MNT/opt/czero/apps/firstboot.py ]"
check "czero-early enabled"           "[ -L $MNT/etc/systemd/system/sysinit.target.wants/czero-early.service ]"
check "czerod enabled"                "[ -L $MNT/etc/systemd/system/multi-user.target.wants/czerod.service ]"
check "firstboot enabled"             "[ -L $MNT/etc/systemd/system/multi-user.target.wants/czero-firstboot.service ]"
check "keyd enabled"                  "ls $MNT/etc/systemd/system/*/keyd.service"
check "userconfig masked"             "[ \"\$(readlink $MNT/etc/systemd/system/userconfig.service)\" = /dev/null ]"
check "udev rules"                    "[ -f $MNT/etc/udev/rules.d/90-czero.rules ]"
check "IR device names"               "grep -q ir-rx $MNT/etc/udev/rules.d/90-czero.rules && grep -q ir-tx $MNT/etc/udev/rules.d/90-czero.rules"
check "shutdown hook exec"            "[ -x $MNT/usr/lib/systemd/system-shutdown/czero.shutdown ]"
check "US keyboard layout"            "grep -q 'XKBLAYOUT=\"us\"' $MNT/etc/default/keyboard"
check "Terminus 6x12 font"            "grep -q 'FONTSIZE=\"6x12\"' $MNT/etc/default/console-setup && ls $MNT/usr/share/consolefonts/ | grep -q 'Uni2-Terminus12x6'"
check "tools: hwclock con2fbmap i2cdetect gpiomon amixer" "[ -x $MNT/usr/sbin/hwclock ] && [ -x $MNT/usr/bin/con2fbmap -o -x $MNT/bin/con2fbmap ] && [ -x $MNT/usr/sbin/i2cdetect ] && [ -x $MNT/usr/bin/gpiomon ] && [ -x $MNT/usr/bin/amixer ]"
check "/var/lib/czero group-writable" "[ \"\$(stat -c %a $MNT/var/lib/czero)\" = 2775 ]"
check "no stale firstboot.done"       "[ ! -e $MNT/var/lib/czero/firstboot.done ]"
check "no policy-rc.d left"           "[ ! -e $MNT/usr/sbin/policy-rc.d ]"
check "asound.conf card override"  "grep -q 'defaults.pcm.!card' $MNT/etc/asound.conf"
check "console printk sysctl"         "[ -f $MNT/etc/sysctl.d/90-czero.conf ]"
check "claude code environment"       "[ -f $MNT/etc/claude-code/CLAUDE.md ] && [ -f $MNT/etc/claude-code/managed-settings.json ] && [ -f $MNT/etc/claude-code/.claude/skills/czero-app/SKILL.md ]"
check "HDMI mirror service"           "[ -f $MNT/etc/systemd/system/czero-mirror.service ] && grep -q HOTPLUG $MNT/etc/udev/rules.d/90-czero.rules"
check "czero-preview + claude app"    "[ -x $MNT/usr/local/bin/czero-preview ] && [ -x $MNT/opt/czero/apps/claude.py ]"
check "hostname"                      "[ -s $MNT/etc/hostname ]"
echo "hostname: $(cat $MNT/etc/hostname)   rootfs used: $(df -h $MNT | awk 'NR==2{print $3" of "$2}')"
[ $FAIL = 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED"
exit $FAIL
