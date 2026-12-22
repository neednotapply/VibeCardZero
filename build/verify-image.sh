#!/usr/bin/env bash
# Sanity-check a built image without booting it: mounts it read-only and checks that every
# VibeCardZero piece is in place. Usage (root, WSL): build/verify-image.sh [image.img.xz | mounted-root-dir]
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${1:-$(ls -t "$ROOT"/out/vibecardzero-*.img.xz | head -1)}"
WORK="${VIBE_BUILD_DIR:-/root/vibe-build}/work"
IMG="$WORK/verify.img"
MNT="$WORK/verify-mnt"
if [ -d "$SRC" ]; then
  # An already-mounted root filesystem (boot partition at DIR/boot/firmware), for example a live
  # install done in a chroot. Nothing is mounted or removed here.
  MNT="${SRC%/}"
  DIRMODE=1
  echo "root directory: $MNT"
else
  DIRMODE=0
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
fi

FAIL=0
check() { if eval "$2" >/dev/null 2>&1; then echo "  ok    $1"; else echo "  FAIL  $1"; FAIL=1; fi; }
B="$MNT/boot/firmware"
K=$(ls "$MNT/lib/modules" | grep rpi-v8 | sort -V | tail -1)
echo "kernel: $K"
check "overlay vibe.dtbo"            "[ -s $B/overlays/vibe.dtbo ]"
check "overlay vibe-audio.dtbo"      "[ -s $B/overlays/vibe-audio.dtbo ]"
check "config.txt loads vibe"        "grep -qx 'dtoverlay=vibe' $B/config.txt"
check "config.txt: one vibe block"   "[ \"\$(grep -c 'VibeCardZero: CardputerZero hardware' $B/config.txt)\" = 1 ] && grep -qx '# ---- end of VibeCardZero ----' $B/config.txt"
check "config.txt i2c/spi/i2s on"     "grep -qx 'dtparam=i2c_arm=on' $B/config.txt && grep -qx 'dtparam=spi=on' $B/config.txt && grep -qx 'dtparam=i2s=on' $B/config.txt"
check "cmdline: no serial console"    "! grep -q serial0 $B/cmdline.txt"
check "panel firmware"                "[ -s $MNT/usr/lib/firmware/vibe-lcd.bin ]"
check "bmi270 config blob"            "[ \$(stat -c%s $MNT/usr/lib/firmware/bmi270-config.bin) = 8192 ]"
check "tca8418 module"                "find $MNT/lib/modules/$K -name 'tca8418_keypad.ko*' | grep -q ."
check "panel-mipi-dbi module"         "find $MNT/lib/modules/$K -name 'panel-mipi-dbi.ko*' | grep -q ."
check "es8389 module"                 "find $MNT/lib/modules/$K -name 'snd-soc-es8389.ko*' | grep -q ."
check "simple-amplifier module (dkms)" "find $MNT/lib/modules/$K -name 'snd-soc-simple-amplifier.ko*' | grep -q ."
check "WPA3 fix module (dkms)"        "find $MNT/lib/modules/$K -name 'vibe-wifi-fix.ko*' | grep -q . && grep -q '^softdep brcmfmac post: vibe-wifi-fix' $MNT/etc/modprobe.d/vibe-wifi.conf"
check "dkms source"                   "[ -f $MNT/usr/src/vibe-audio-1.0/dkms.conf ] && [ -f $MNT/usr/src/vibe-wifi-1.0/dkms.conf ]"
check "kernel8.img present"           "[ -s $B/kernel8.img ]"
check "keyd + alias"                  "[ -x $MNT/usr/bin/keyd.rvaiya ] && [ -L $MNT/usr/local/bin/keyd ]"
check "keyd config"                   "[ -f $MNT/etc/keyd/vibe.conf ]"
check "keyd takes every keyboard"     "grep -qx '\*' $MNT/etc/keyd/vibe.conf && grep -qx -e '-0001:0001:57446152' $MNT/etc/keyd/vibe.conf && grep -qx 'include vibe-locked' $MNT/etc/keyd/vibe.conf && grep -qx 'rightshift = layer(rshift)' $MNT/etc/keyd/vibe.conf && grep -qx '\[rshift:S\]' $MNT/etc/keyd/vibe.conf && [ -z \"\$(tail -c1 $MNT/etc/keyd/vibe-locked)\" ] && ! grep -q '^tab *=' $MNT/etc/keyd/vibe-locked && grep -qx 'rightshift = noop' $MNT/etc/keyd/vibe-locked && grep -qx 'volumeup = noop' $MNT/etc/keyd/vibe-locked && grep -qx 'leftmouse = noop' $MNT/etc/keyd/vibe-locked"
check "hold Esc = home, hold Tab = lock" "grep -q 'vibe-ctl home' $MNT/etc/keyd/vibe.conf && grep -q '^\[locked\]' $MNT/etc/keyd/vibe.conf && grep -q __vibe_home $MNT/etc/profile.d/vibe.sh && [ -f $MNT/opt/vibe/lib/vibe/home.py ]"
check "lists: no numbers, scroll marks"  "grep -q scroll_marks $MNT/opt/vibe/lib/vibe/tui.py && ! grep -q '1-9:quick' $MNT/opt/vibe/lib/vibe/launcher.py"
check "one app at a time"             "grep -q become_subreaper $MNT/opt/vibe/lib/vibe/launcher.py && grep -q end_leftovers $MNT/opt/vibe/lib/vibe/launcher.py && grep -q _run_job $MNT/opt/vibe/lib/vibe/tui.py"
check "vibe python package"          "ls $MNT/opt/vibe/lib/vibe/{tui,theme,apps,launcher,share,console,mirror,log,wifi,portal}.py && [ -f $MNT/usr/lib/python3/dist-packages/vibe.pth ]"
check "top bar: network"              "grep -q 'def network' $MNT/opt/vibe/lib/vibe/status.py && grep -q 'status.network(' $MNT/opt/vibe/lib/vibe/tui.py && grep -q 'Connectivity is now' $MNT/usr/local/sbin/vibed"
check "kit version set"               "grep -q '^__version__ = \"[0-9.]*\"' $MNT/opt/vibe/lib/vibe/__init__.py"
check "vibe / vibe-ctl / vibed exec" "[ -x $MNT/usr/local/bin/vibe ] && [ -x $MNT/usr/local/bin/vibe-ctl ] && [ -x $MNT/usr/local/sbin/vibed ]"
check "no old czero launcher"        "[ ! -e $MNT/usr/local/bin/czero ]"
# Compatibility with systems and apps from before the rename (see vibe-migrate and czero/__init__.py)
check "czero shim for old apps"      "[ -f $MNT/opt/vibe/lib/czero/__init__.py ]"
check "/run/czero kept as a link"    "grep -qx 'L /run/czero - - - - /run/vibe' $MNT/etc/tmpfiles.d/vibe.conf"
check "old names link to the new"    "[ \"\$(readlink $MNT/opt/czero)\" = /opt/vibe ] && [ \"\$(readlink $MNT/usr/local/bin/czero-ctl)\" = vibe-ctl ] && [ \"\$(readlink $MNT/usr/local/bin/czero-preview)\" = vibe-preview ]"
check "no old czero units"           "[ -z \"\$(ls $MNT/etc/systemd/system/czero*.service $MNT/etc/systemd/system/*.wants/czero*.service 2>/dev/null)\" ]"
check "no old keyd config"           "[ ! -e $MNT/etc/keyd/czero.conf ] && [ ! -e $MNT/etc/keyd/czero-locked ]"
check "config.txt has no old overlays" "! grep -q '^dtoverlay=czero' $MNT/boot/firmware/config.txt"
check "vibe-migrate executable"      "[ -x $MNT/usr/local/sbin/vibe-migrate ]"
check "tty1 autologin"                "grep -q vibe-getty $MNT/etc/systemd/system/getty@tty1.service.d/vibe-autologin.conf && [ -x $MNT/usr/local/sbin/vibe-getty ] && [ -x $MNT/sbin/agetty ]"
check "launcher at login"             "grep -q vibe $MNT/etc/profile.d/vibe.sh"
check "apps"                          "[ -x $MNT/opt/vibe/apps/settings.py ] && [ -x $MNT/opt/vibe/apps/firstboot.py ]"
check "vibe-early enabled"           "[ -L $MNT/etc/systemd/system/sysinit.target.wants/vibe-early.service ]"
check "boot banner"                   "[ -L $MNT/etc/systemd/system/sysinit.target.wants/vibe-splash.service ] && head -c 8 $MNT/usr/share/vibe/splash.png | grep -q PNG && grep -q splash.handover $MNT/opt/vibe/lib/vibe/tui.py && grep -q tty8 $MNT/usr/local/sbin/vibe-getty"
# initramfs-tools puts already-compressed modules (the LCD driver) in an uncompressed cpio ahead of
# the zstd one, which only lsinitramfs (initramfs-tools-core) reads
command -v lsinitramfs >/dev/null || echo "  (lsinitramfs is missing: apt install initramfs-tools-core zstd)"
# listed once, and searched without a pipe: under pipefail, "lsinitramfs | grep -q" fails when
# grep quits early
INITRD=$(lsinitramfs "$B/initramfs8" 2>/dev/null)
check "early boot banner in initramfs"  "[ -x $MNT/etc/initramfs-tools/hooks/vibe-splash ] && [ -x $MNT/etc/initramfs-tools/scripts/local-bottom/vibe-splash ] && grep -q splash-320x170.rgb565 <<<\"\$INITRD\""
check "boot animation"                "head -c 8 $MNT/usr/share/vibe/splash-emblem.png | grep -q PNG && [ -f $MNT/opt/vibe/src/vibe-spin.c ] && [ -x $MNT/usr/local/libexec/vibe-spin ]"
check "boot animation in initramfs"   "grep -qx 'usr/local/libexec/vibe-spin' <<<\"\$INITRD\" && grep -qx 'usr/share/vibe/splash.spin' <<<\"\$INITRD\" && grep -q vibe-spin $MNT/etc/initramfs-tools/scripts/local-bottom/vibe-splash"
check "vibed enabled"                "[ -L $MNT/etc/systemd/system/multi-user.target.wants/vibed.service ]"
check "firstboot enabled"             "[ -L $MNT/etc/systemd/system/multi-user.target.wants/vibe-firstboot.service ]"
check "launcher doesn't wait for the network"  "grep -qx 'Type=simple' $MNT/etc/systemd/system/getty@tty1.service.d/vibe-autologin.conf && grep -q '^ExecStart=' $MNT/etc/systemd/system/systemd-user-sessions.service && ! grep -q '^After=.*network' $MNT/etc/systemd/system/systemd-user-sessions.service && ! grep -qE '^After=.*(NetworkManager|cloud-init)' $MNT/etc/systemd/system/vibe-firstboot.service"
check "SSH closed before the network"  "[ -L $MNT/etc/systemd/system/multi-user.target.wants/vibe-ssh-close.service ] && [ -x $MNT/usr/bin/pkill ] && [ -x $MNT/usr/bin/pidwait ]"
check "cloud-init off after first boot"  "[ -L $MNT/etc/systemd/system/cloud-init.target.wants/vibe-cloud-init-off.service ]"
check "cloud-init off the screen"     "grep -qx 'StandardOutput=journal' $MNT/etc/systemd/system/cloud-config.service.d/vibe.conf && grep -qx 'StandardOutput=journal' $MNT/etc/systemd/system/cloud-final.service"
check "offline boot isn't a failure"  "grep -qx 'SuccessExitStatus=1' $MNT/etc/systemd/system/NetworkManager-wait-online.service.d/vibe.conf"
check "cloud-init doesn't wait for the wizard"  "grep -q '^ExecStart=' $MNT/etc/systemd/system/cloud-final.service && ! grep -q '^After=.*multi-user' $MNT/etc/systemd/system/cloud-final.service"
[ "$DIRMODE" = 1 ] || check "cloud-init on for the first boot"  "[ ! -e $MNT/etc/cloud/cloud-init.disabled ]"
check "fixed swap sizes"              "[ \"\$(grep -c '^FixedSizeMiB=[1-9]' $MNT/etc/rpi/swap.conf.d/50-vibe.conf)\" = 2 ] && grep -qx 'After=systemd-growfs-root.service' $MNT/etc/systemd/system/rpi-resize-swap-file.service.d/vibe.conf"
check "no idle services at boot"      "[ ! -L $MNT/etc/systemd/system/multi-user.target.wants/e2scrub_reap.service ] && [ ! -L $MNT/etc/systemd/system/multi-user.target.wants/rpi-eeprom-update.service ]"
check "keyd enabled"                  "ls $MNT/etc/systemd/system/*/keyd.service"
check "userconfig masked"             "[ \"\$(readlink $MNT/etc/systemd/system/userconfig.service)\" = /dev/null ]"
check "tailscale installed, daemon off"  "[ -x $MNT/usr/sbin/tailscaled ] && [ -x $MNT/usr/bin/tailscale ] && [ -f $MNT/etc/apt/sources.list.d/tailscale.list ] && [ -z \"\$(ls $MNT/etc/systemd/system/*.wants/tailscaled.service 2>/dev/null)\" ]"
check "udev rules"                   "[ -f $MNT/etc/udev/rules.d/90-vibe.rules ]"
check "NetworkManager sign-in checks"  "grep -q '^uri=http' $MNT/etc/NetworkManager/conf.d/50-vibe.conf && [ -x $MNT/usr/bin/nmcli ]"
check "vibed manages Wi-Fi"          "grep -q 'forever(\"wifi\", wifi_manager' $MNT/usr/local/sbin/vibed"
check "IR device names"               "grep -q ir-rx $MNT/etc/udev/rules.d/90-vibe.rules && grep -q ir-tx $MNT/etc/udev/rules.d/90-vibe.rules"
check "shutdown hook exec"            "[ -x $MNT/usr/lib/systemd/system-shutdown/vibe.shutdown ]"
check "US keyboard layout"            "grep -q 'XKBLAYOUT=\"us\"' $MNT/etc/default/keyboard"
check "Terminus 6x12 font"            "grep -q 'FONTSIZE=\"6x12\"' $MNT/etc/default/console-setup && ls $MNT/usr/share/consolefonts/ | grep -q 'Uni2-Terminus12x6'"
check "tools: hwclock con2fbmap i2cdetect gpiomon amixer" "[ -x $MNT/usr/sbin/hwclock ] && [ -x $MNT/usr/bin/con2fbmap -o -x $MNT/bin/con2fbmap ] && [ -x $MNT/usr/sbin/i2cdetect ] && [ -x $MNT/usr/bin/gpiomon ] && [ -x $MNT/usr/bin/amixer ]"
check "/var/lib/vibe group-writable" "[ \"\$(stat -c %a $MNT/var/lib/vibe)\" = 2775 ]"
# a live install writes firstboot.done on purpose (the account was set up when the card was flashed)
[ "$DIRMODE" = 1 ] || check "no stale firstboot.done"       "[ ! -e $MNT/var/lib/vibe/firstboot.done ]"
check "no policy-rc.d left"           "[ ! -e $MNT/usr/sbin/policy-rc.d ]"
check "asound.conf card override"  "grep -q 'defaults.pcm.!card' $MNT/etc/asound.conf"
check "bluetooth audio"               "[ -x $MNT/usr/local/bin/vibe-bt-audio ] && [ -L $MNT/etc/systemd/system/bluealsa.service.wants/vibe-bt-audio.service ] && [ -L $MNT/etc/systemd/system/bluetooth.target.wants/bluealsa.service ] && [ -f $MNT/etc/systemd/system/bluealsa.service.d/vibe.conf ] && grep -q /run/vibe/bt-audio.conf $MNT/etc/asound.conf && [ -x $MNT/usr/bin/bluealsa ] && [ -x $MNT/usr/bin/bluealsa-cli ]"
check "console printk sysctl"         "[ -f $MNT/etc/sysctl.d/90-vibe.conf ]"
check "claude code environment"       "[ -f $MNT/etc/claude-code/CLAUDE.md ] && [ -f $MNT/etc/claude-code/managed-settings.json ] && [ -f $MNT/etc/claude-code/.claude/skills/vibe-app/SKILL.md ]"
check "HDMI mirror service"           "[ -f $MNT/etc/systemd/system/vibe-mirror.service ] && grep -q HOTPLUG $MNT/etc/udev/rules.d/90-vibe.rules"
check "console re-applied on fb remove" "grep -q 'ACTION==\"add|remove\", SUBSYSTEM==\"graphics\"' $MNT/etc/udev/rules.d/90-vibe.rules && [ -f $MNT/usr/lib/systemd/system/console-setup.service -o -f $MNT/lib/systemd/system/console-setup.service ]"
check "vibe-preview + claude app"    "[ -x $MNT/usr/local/bin/vibe-preview ] && [ -x $MNT/opt/vibe/apps/claude.py ]"
check "Android Auto app compiles"    "[ -f $MNT/opt/vibe/apps/androidauto.py ] && python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' $MNT/opt/vibe/apps/androidauto.py"
check "Cast app compiles"             "[ -x $MNT/opt/vibe/apps/cast.py ] && python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' $MNT/opt/vibe/apps/cast.py"
check "usbfs udev rule (Android Auto)" "grep -qF 'SUBSYSTEM==\"usb\", ENV{DEVTYPE}==\"usb_device\", ATTR{bDeviceClass}!=\"09\", GROUP=\"plugdev\", MODE=\"0664\"' $MNT/etc/udev/rules.d/90-vibe.rules"
check "hostname"                      "[ -s $MNT/etc/hostname ]"
echo "hostname: $(cat $MNT/etc/hostname)   rootfs used: $(df -h $MNT | awk 'NR==2{print $3" of "$2}')"
[ $FAIL = 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED"
exit $FAIL
