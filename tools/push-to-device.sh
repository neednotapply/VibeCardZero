#!/usr/bin/env bash
# Dev loop: copy rootfs/ from this checkout onto a running Cardputer over SSH, then reload
# what changed. No image rebuild needed for Python, config or unit changes.
#
#   tools/push-to-device.sh [ssh-host]      (default host: cardputer, from ~/.ssh/config)
#
# Needs passwordless sudo on the device. Works from Git Bash on Windows or any Linux shell.
set -euo pipefail
HOST="${1:-cardputer}"
cd "$(dirname "${BASH_SOURCE[0]}")/../rootfs"

# Same modes as the image build: 644 for files, 755 for the executables (fixed below).
mapfile -t FILES < <(find . -type f ! -path '*/__pycache__/*' ! -name '*.pyc' | sort)
tar --owner=0 --group=0 --mode='u=rw,go=r' -cf - "${FILES[@]}" | ssh "$HOST" '
  set -e
  sudo tar -C / --no-overwrite-dir -xf -
  sudo chmod 755 /usr/local/bin/czero-* /usr/local/bin/vibe /usr/local/sbin/czerod \
                 /usr/local/sbin/vibe-getty \
                 /usr/lib/systemd/system-shutdown/czero.shutdown /opt/czero/apps/*.py \
                 /etc/initramfs-tools/hooks/czero-splash /etc/initramfs-tools/scripts/local-bottom/czero-splash
  sudo rm -f /usr/local/bin/czero   # the launcher is called vibe now
  sudo systemctl daemon-reload
  sudo systemctl enable --quiet czero-splash.service   # the boot banner (new in 2026.11.22.2)
  sudo udevadm control --reload
  sudo udevadm trigger --subsystem-match=lirc   # re-apply rules to devices that never re-plug
  sudo sysctl -q --system
  sudo systemctl restart keyd   # not "keyd reload": keyd 2.5.0 segfaults on it
  sudo nmcli general reload conf 2>/dev/null || true   # NetworkManager/conf.d changes
  sudo systemctl restart czerod
  # The early boot banner lives in the initramfs: rebuild it when its pieces changed (~1 min)
  sum=$(cat /etc/initramfs-tools/hooks/czero-splash /etc/initramfs-tools/scripts/local-bottom/czero-splash \
        /usr/share/czero/splash.png /opt/czero/lib/czero/splash.py | sha256sum | cut -d" " -f1)
  if [ "$sum" != "$(cat /var/lib/czero/initramfs.sum 2>/dev/null)" ]; then
    echo "boot banner changed: rebuilding the initramfs..."
    sudo update-initramfs -u && echo "$sum" | sudo tee /var/lib/czero/initramfs.sum >/dev/null
  fi
  echo "installed on $(hostname), czerod restarted"'
echo "pushed ${#FILES[@]} files"
