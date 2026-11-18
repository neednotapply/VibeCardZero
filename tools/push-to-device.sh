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
                 /usr/lib/systemd/system-shutdown/czero.shutdown /opt/czero/apps/*.py
  sudo rm -f /usr/local/bin/czero   # the launcher is called vibe now
  sudo systemctl daemon-reload
  sudo udevadm control --reload
  sudo udevadm trigger --subsystem-match=lirc   # re-apply rules to devices that never re-plug
  sudo sysctl -q --system
  sudo systemctl restart keyd   # not "keyd reload": keyd 2.5.0 segfaults on it
  sudo systemctl restart czerod
  echo "installed on $(hostname), czerod restarted"'
echo "pushed ${#FILES[@]} files"
