#!/usr/bin/env bash
# Dev loop: copy rootfs/ from this checkout onto a running Cardputer over SSH, then reload
# what changed. No image rebuild needed for Python, config or unit changes.
#
#   tools/push-to-device.sh [ssh-host]      (default host: cardputer, from ~/.ssh/config)
#
# Needs passwordless sudo on the device. Works from Git Bash on Windows or any Linux shell.
set -euo pipefail
HOST="${1:-cardputer}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR/rootfs"

# A device from before the rename to vibe (2026-11-29) needs one run of install.sh first: only
# that switches config.txt, the overlays, the panel firmware and the audio driver to the new names.
# A push alone would leave it half moved (the early boot banner, for one, would drop out of the
# initramfs), so refuse before copying anything.
if ssh "$HOST" 'grep -q "^dtoverlay=czero" /boot/firmware/config.txt 2>/dev/null'; then
  cat >&2 <<EOF
$HOST still runs the old czero names. Move it to the new ones once with the installer, then
push as usual. On the device (it keeps your apps, settings and Wi-Fi):
  curl -fsSL https://raw.githubusercontent.com/neednotapply/VibeCardZero/main/install.sh | sudo bash
or, to install this checkout instead of what is on GitHub, copy it over and run it there:
  tar -C "$REPO_DIR" --exclude=.git --exclude=out -cf - . | ssh $HOST 'rm -rf VibeCardZero && mkdir VibeCardZero && tar -C VibeCardZero -xf -'
  ssh -t $HOST 'sudo bash VibeCardZero/install.sh'
EOF
  exit 1
fi

# Same modes as the image build: 644 for files, 755 for the executables (fixed below).
mapfile -t FILES < <(find . -type f ! -path '*/__pycache__/*' ! -name '*.pyc' | sort)
tar --owner=0 --group=0 --mode='u=rw,go=r' -cf - "${FILES[@]}" | ssh "$HOST" '
  set -e
  sudo tar -C / --no-overwrite-dir -xf -
  sudo chmod 755 /usr/local/bin/vibe-* /usr/local/bin/vibe /usr/local/sbin/vibed \
                 /usr/local/sbin/vibe-getty /usr/local/sbin/vibe-migrate \
                 /usr/lib/systemd/system-shutdown/vibe.shutdown /opt/vibe/apps/*.py \
                 /etc/initramfs-tools/hooks/vibe-splash /etc/initramfs-tools/scripts/local-bottom/vibe-splash
  # a device from before the rename: units, settings, apps and logs move to the new names (nothing
  # on a device that has been moved already)
  sudo /usr/local/sbin/vibe-migrate
  sudo systemctl daemon-reload
  # the same set install.sh enables: the boot banner, and after a move to the new names the rest too
  # (the migration took the links of the old units away)
  sudo systemctl enable --quiet vibe-early.service vibe-splash.service vibed.service vibe-firstboot.service \
                                vibe-cloud-init-off.service
  sudo systemctl enable --quiet --now vibe-ssh-close.service   # its work is in ExecStop, so it has to be running
  sudo systemctl disable --quiet e2scrub_reap.service rpi-eeprom-update.service 2>/dev/null || true
  # Bluetooth headset audio (install.sh adds its packages; enabling works without them), and its
  # router restarted if it runs, so a pushed change to it applies at once
  sudo systemctl enable --quiet vibe-bt-audio.service
  sudo systemctl try-restart vibe-bt-audio.service
  sudo udevadm control --reload
  sudo udevadm trigger --subsystem-match=lirc   # re-apply rules to devices that never re-plug
  sudo udevadm trigger --action=change --subsystem-match=usb --property-match=DEVTYPE=usb_device   # the usbfs rule reaches a phone already plugged in
  sudo sysctl -q --system
  sudo systemctl restart keyd   # not "keyd reload": keyd 2.5.0 segfaults on it
  sudo nmcli general reload conf 2>/dev/null || true   # NetworkManager/conf.d changes
  sudo systemctl restart vibed
  # The early boot banner lives in the initramfs: rebuild it when its pieces changed (~1 min)
  sum=$(sha256sum /etc/initramfs-tools/hooks/vibe-splash /etc/initramfs-tools/scripts/local-bottom/vibe-splash \
        /usr/share/vibe/splash.png /opt/vibe/lib/vibe/splash.py \
        /usr/share/vibe/splash-emblem.png /opt/vibe/src/vibe-spin.c \
        /etc/vibe/splash.png /etc/vibe/splash-emblem.png 2>/dev/null | sha256sum | cut -d" " -f1)
  if [ "$sum" != "$(cat /var/lib/vibe/initramfs.sum 2>/dev/null)" ]; then
    echo "boot banner changed: rebuilding the initramfs..."
    sudo update-initramfs -u && echo "$sum" | sudo tee /var/lib/vibe/initramfs.sum >/dev/null
  fi
  echo "installed on $(hostname), vibed restarted"'
echo "pushed ${#FILES[@]} files"
