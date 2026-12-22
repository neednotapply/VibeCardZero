#!/usr/bin/env bash
# Turn stock Raspberry Pi OS Lite (64-bit, Trixie) into VibeCardZero for the M5Stack CardputerZero.
#
# On a running Pi (flash Pi OS Lite, set up Wi-Fi, SSH and a user in Raspberry Pi Imager, boot, SSH in):
#   curl -fsSL https://raw.githubusercontent.com/neednotapply/VibeCardZero/main/install.sh | sudo bash
#
# This file is the one place that holds every "turn Pi OS into VibeCardZero" step. build/build-image.sh
# runs it too, inside its qemu chroot with --image, so the downloadable image and a live install
# come out the same. Everything is in functions and main is the last line: a truncated
# download of this file runs nothing.
set -euo pipefail

VIBE_REPO="${VIBE_REPO:-neednotapply/VibeCardZero}"
VIBE_REF="${VIBE_REF:-main}"
SRC_DIR=/var/tmp/vibe-src
LOG_FILE=/var/log/vibe-install.log
STATE=/var/lib/vibe
UNIT=vibe-install

MODE=live          # live (a running Pi) or image (the build's chroot)
DETACHED=0
NO_REBOOT="${VIBE_NO_REBOOT:-0}"
FORCE="${VIBE_FORCE:-0}"
SRC=""             # the source tree (a checkout of this repo)
SRC_LABEL=""       # what installed/ records as the source
RESULT=failed
BOOT_RENAMED=0     # config.txt still had the block from before the rename (set by step_boot_config)

log() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\n%s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: sudo bash install.sh [--no-reboot] [--force]
   or: curl -fsSL https://raw.githubusercontent.com/neednotapply/VibeCardZero/main/install.sh | sudo bash
       curl -fsSL https://raw.githubusercontent.com/neednotapply/VibeCardZero/main/install.sh | sudo bash -s -- --no-reboot

Turns stock Raspberry Pi OS Lite (64-bit, Trixie) into VibeCardZero on an M5Stack CardputerZero.
Running it again updates an existing install.

Options:
  --no-reboot   do not reboot when done (env: VIBE_NO_REBOOT=1)
  --force       skip the check that this is a BCM2837 board (env: VIBE_FORCE=1)
  --image       used by build/build-image.sh: install into the chroot it prepared
  -h, --help    show this text

Environment:
  VIBE_REF           branch or tag to install (default main)
  VIBE_REPO          GitHub repository (default neednotapply/VibeCardZero)
  VIBE_HOSTNAME      set the host name (a live install keeps the current one if unset)
  VIBE_WIFI_COUNTRY  set the Wi-Fi regulatory country, for example US
  VIBE_TIMEZONE      set the time zone, for example America/New_York
EOF
}

# ---------------------------------------------------------------------------
# Where the source comes from

# A checkout is a directory that holds this script next to rootfs/
find_local_src() {
  local self dir
  self="${BASH_SOURCE[0]:-}"
  [ -n "$self" ] && [ -f "$self" ] || return 1
  dir="$(cd "$(dirname "$self")" && pwd)"
  [ -f "$dir/rootfs/opt/vibe/lib/vibe/__init__.py" ] || return 1
  SRC="$dir"
}

ensure_curl() {
  command -v curl >/dev/null 2>&1 && return 0
  log "Installing curl"
  apt-get update
  apt-get -y install curl
}

check_crlf() {
  # the same check as build-image.sh: CRLF in a shell script or unit breaks it on the device
  local d found=""
  for d in rootfs hw build tools install.sh; do
    [ -e "$SRC/$d" ] || continue
    found="$found$(grep -rIl $'\r' "$SRC/$d" 2>/dev/null || true)"
  done
  [ -z "$found" ] || die "CRLF line endings found in the source, so it can't be installed: $found"
}

fetch_src() {
  local url="https://codeload.github.com/$VIBE_REPO/tar.gz/$VIBE_REF"
  log "Downloading $VIBE_REPO ($VIBE_REF)"
  rm -rf "$SRC_DIR"
  mkdir -p "$SRC_DIR"
  curl -fsSL --retry 3 "$url" | tar -xz --strip-components=1 -C "$SRC_DIR" \
    || die "Could not download $url. Check the repository and ref names, and that the network works."
  [ -f "$SRC_DIR/rootfs/opt/vibe/lib/vibe/__init__.py" ] \
    || die "The download from $url doesn't look like VibeCardZero."
  SRC="$SRC_DIR"
  SRC_LABEL="$VIBE_REPO@$VIBE_REF"
  export VIBE_SRC_DOWNLOADED=1
}

# ---------------------------------------------------------------------------
# Preflight (live mode only: the image build trusts itself)

preflight() {
  local codename compat free held

  [ "$(id -u)" = 0 ] || die "Run this as root: put sudo in front of bash, as in the install command."

  [ "$(dpkg --print-architecture)" = arm64 ] \
    || die "This needs the 64-bit (arm64) Raspberry Pi OS. Flash Raspberry Pi OS Lite (64-bit) and try again."

  codename="$(. /etc/os-release && echo "${VERSION_CODENAME:-}")"
  [ "$codename" = trixie ] \
    || die "This needs Raspberry Pi OS based on Debian Trixie (keyd isn't packaged before it), but this is '${codename:-unknown}'. Flash the current Raspberry Pi OS Lite (64-bit)."

  # Pi OS has its own apt archive and raspberrypi-sys-mods; plain Debian has neither
  if ! { grep -qsr 'archive.raspberrypi.com' /etc/apt/sources.list /etc/apt/sources.list.d/ \
         || dpkg -s raspberrypi-sys-mods >/dev/null 2>&1; }; then
    die "This isn't Raspberry Pi OS. Flash Raspberry Pi OS Lite (64-bit) with Raspberry Pi Imager."
  fi
  [ -d /boot/firmware ] || die "There is no /boot/firmware, so this isn't a current Raspberry Pi OS. Flash Raspberry Pi OS Lite (64-bit)."

  # the RP3A0 family: the CardputerZero's CM0, the Zero 2 W and the Pi 3
  compat="$(tr '\0' '\n' 2>/dev/null < /proc/device-tree/compatible || true)"
  echo "board: $(tr -d '\0' 2>/dev/null < /proc/device-tree/model || echo unknown)"
  if ! printf '%s\n' "$compat" | grep -q '^brcm,bcm2837$'; then
    if [ "$FORCE" = 1 ]; then
      echo "This board isn't a BCM2837 (the CardputerZero's chip). Going on because of --force."
    else
      die "This board isn't a BCM2837, the chip in the CardputerZero, and the overlays set up pins for the Cardputer's hardware. Run this on the Cardputer, or add --force if you know what you're doing."
    fi
  fi

  held="$(apt-mark showhold 2>/dev/null | grep -E 'linux-image|linux-headers|raspi-firmware' || true)"
  [ -z "$held" ] \
    || die "Kernel packages are held (this looks like M5's image, which pins its kernel). Flash stock Raspberry Pi OS Lite (64-bit) instead."

  free="$(df -Pm / | awk 'NR==2{print $4}')"
  [ "${free:-0}" -ge 1500 ] \
    || die "Only ${free:-0} MB is free on the SD card and the install needs at least 1500 MB. Use a bigger card or free some space."

  # the index files apt itself fetches first, from the addresses in Pi OS's own sources
  curl -fsS -o /dev/null --max-time 20 "http://archive.raspberrypi.com/debian/dists/$codename/InRelease" \
    || die "Can't reach archive.raspberrypi.com. Check the Wi-Fi connection, then try again."
  curl -fsS -o /dev/null --max-time 20 "http://deb.debian.org/debian/dists/$codename/InRelease" \
    || die "Can't reach deb.debian.org. Check the Wi-Fi connection, then try again."

  # An install from before the rename kept its record in /var/lib/czero, or has none at all and only
  # the old daemon's unit, so look for both.
  if [ -e "$STATE/installed" ]; then
    echo "VibeCardZero is already installed here ($(head -1 "$STATE/installed")). This run updates it."
  elif [ -e /var/lib/czero/installed ] || [ -e /etc/systemd/system/czerod.service ]; then
    echo "An earlier install (from before VibeCardZero got its name) is here. This run updates it and moves it to the new names."
  fi
}

# ---------------------------------------------------------------------------
# Detaching: a long install must survive the SSH session

systemd_running() { [ -d /run/systemd/system ]; }

detach() {
  local args=() envs=() v
  args+=(--detached)
  [ "$NO_REBOOT" = 1 ] && args+=(--no-reboot)
  [ "$FORCE" = 1 ] && args+=(--force)
  for v in VIBE_REPO VIBE_REF VIBE_HOSTNAME VIBE_WIFI_COUNTRY VIBE_TIMEZONE VIBE_SRC_DOWNLOADED; do
    [ -n "${!v:-}" ] && envs+=("--setenv=$v=${!v}")
  done

  mkdir -p "$STATE"
  rm -f "$STATE/install-result"
  touch "$LOG_FILE"

  cat <<'EOF'

The install carries on by itself if the SSH connection drops, and the Cardputer
restarts when it is done. To see how it is going, log back in and run:
    tail -f /var/log/vibe-install.log
Ctrl+C here only stops watching; it does not stop the install.

EOF
  tail -n 0 -f "$LOG_FILE" &
  local tail_pid=$!
  trap 'kill "$tail_pid" 2>/dev/null; echo; echo "Stopped watching. The install is still running: tail -f $LOG_FILE"; exit 130' INT TERM

  systemd-run --unit="$UNIT" --collect --quiet --service-type=exec \
    --property="StandardOutput=append:$LOG_FILE" --property="StandardError=append:$LOG_FILE" \
    "${envs[@]}" /bin/bash "$SRC/install.sh" "${args[@]}" \
    || { kill "$tail_pid" 2>/dev/null; die "Could not start the install in the background."; }

  # The run writes its result file on the way out. Wait for that, not for "is-active": systemctl
  # fails for a moment while an upgraded systemd re-executes itself, which would look like the
  # end. Only a unit that stays gone without a result (killed, out of memory) ends the wait.
  local state gone=0
  while [ ! -s "$STATE/install-result" ]; do
    state=$(systemctl show -p ActiveState --value "$UNIT" 2>/dev/null || true)
    case "$state" in
      inactive|failed) gone=$((gone + 1)) ;;
      *) gone=0 ;;
    esac
    [ "$gone" -ge 5 ] && break
    sleep 2
  done
  sleep 1
  kill "$tail_pid" 2>/dev/null || true
  wait "$tail_pid" 2>/dev/null || true
  trap - INT TERM

  if [ "$(cat "$STATE/install-result" 2>/dev/null || true)" = ok ]; then
    echo
    echo "The install finished."
    exit 0
  fi
  die "The install failed. The log is $LOG_FILE (look at the end of it). It is safe to run the install command again."
}

# ---------------------------------------------------------------------------
# The steps (the same ones the image build always had)

PACKAGES=(
  keyd                 # Sym / Fn layers
  fbset                # fbset / con2fbmap for debugging (vibe.console does its own ioctls)
  i2c-tools            # i2cdetect & friends
  util-linux-extra     # hwclock (RTC)
  alsa-utils           # amixer, aplay, arecord, speaker-test
  dkms gcc make linux-headers-rpi-v8   # builds the ES8389 codec + amp drivers per kernel
  libc6-dev            # with gcc, builds the boot animation (vibe-spin, in the initramfs hook)
  bluez evtest tmux git
  bluez-alsa-utils libasound2-plugin-bluez   # Bluetooth headset audio (BlueALSA, vibe-bt-audio)
  device-tree-compiler # the overlays are compiled here, on the target
  rsync curl
)

step_packages() {
  log "Packages (full upgrade so kernel and headers match)"
  export DEBIAN_FRONTEND=noninteractive
  # a run cut off in the middle of dpkg (power, a crash) leaves packages half set up, and apt
  # refuses to do anything until they are finished
  dpkg --force-confdef --force-confold --configure -a
  apt-get update
  # a live Pi 5 kernel is the running one: never purge it
  if [ "$MODE" = image ] || ! uname -r | grep -q 2712; then
    apt-get -y purge 'linux-image-rpi-2712' '~nlinux-image-.*-rpi-2712' || true
  fi
  apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
  apt-get -y install --no-install-recommends "${PACKAGES[@]}"
}

step_tailscale() {
  log "Tailscale (Tailscale's own apt source, same as its install script)"
  local codename ts_was_enabled=0
  # someone may be reaching a live device through Tailscale, so remember if it was on
  systemctl is-enabled --quiet tailscaled.service 2>/dev/null && ts_was_enabled=1
  # the subshell keeps os-release's NAME and VERSION away from this script's variables
  codename="$(. /etc/os-release && echo "${VERSION_CODENAME:-}")"
  [ -n "$codename" ] || die "no VERSION_CODENAME in os-release"
  mkdir -p /usr/share/keyrings /etc/apt/sources.list.d
  curl -fsSL --retry 3 "https://pkgs.tailscale.com/stable/debian/$codename.noarmor.gpg" \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL --retry 3 "https://pkgs.tailscale.com/stable/debian/$codename.tailscale-keyring.list" \
    -o /etc/apt/sources.list.d/tailscale.list
  chmod 644 /usr/share/keyrings/tailscale-archive-keyring.gpg /etc/apt/sources.list.d/tailscale.list
  apt-get update
  # The keyring package is only a Recommends, but it keeps the signing key current: without it a
  # key rotation would break apt-get update, and with it every system update. The script installs it.
  apt-get -y install --no-install-recommends tailscale tailscale-archive-keyring
  # The tailscale deb enables its daemon. It does nothing until signed in and idles at about 25 MB of a
  # 512 MB device, so Settings > Network > Tailscale enables it at sign-in instead.
  if [ "$MODE" = image ] || [ "$ts_was_enabled" = 0 ]; then
    systemctl disable tailscaled.service
  fi

  apt-get -y autoremove --purge
}

step_old_kernels() {
  # apt keeps the image's original kernel next to the upgraded one; only the newest boots.
  # Only the image build does this: on a live Pi one of them is running.
  [ "$MODE" = image ] || return 0
  local kvers newest k
  kvers=$(ls /lib/modules | grep -E 'rpi-v8$' | sort -V)
  newest=$(echo "$kvers" | tail -1)
  for k in $kvers; do
    [ "$k" = "$newest" ] && continue
    apt-get -y purge "linux-image-$k" "linux-headers-$k" || true
    rm -rf "/lib/modules/$k"
  done
  echo "kernel: $newest"
}

step_files() {
  log "VibeCardZero files"
  rsync -rlt --chmod=D755,F644 "$SRC/rootfs/" /
  chmod 755 /usr/local/bin/* /usr/local/sbin/* \
            /usr/lib/systemd/system-shutdown/vibe.shutdown /opt/vibe/apps/*.py \
            /etc/initramfs-tools/hooks/vibe-splash \
            /etc/initramfs-tools/scripts/local-bottom/vibe-splash
  # An install from before the rename: moves its units, settings, apps and logs to the new names
  # (and puts compatibility links in the old places). It does nothing on a fresh system. It
  # leaves the old overlays, firmware and DKMS module alone: step_boot_config removes those once
  # config.txt no longer asks for them.
  /usr/local/sbin/vibe-migrate
  cp "$SRC/README.md" /opt/vibe/README.md
  # Debian ships keyd as keyd.rvaiya; give it its usual name
  [ -e /usr/bin/keyd ] || ln -sf /usr/bin/keyd.rvaiya /usr/local/bin/keyd
  echo /opt/vibe/lib > /usr/lib/python3/dist-packages/vibe.pth
  install -d -m 2775 -g i2c /var/lib/vibe 2>/dev/null || install -d -m 2775 /var/lib/vibe
  chgrp i2c /var/lib/vibe || true
}

step_overlays() {
  log "Device-tree overlays and firmware"
  local dts n
  for dts in "$SRC"/hw/overlays/*.dts; do
    n=$(basename "${dts%.dts}")
    dtc -@ -q -I dts -O dtb -o "/boot/firmware/overlays/$n.dtbo" "$dts"
    echo "  overlays/$n.dtbo"
  done
  python3 "$SRC/tools/mkpanelfw.py" "$SRC/hw/display/vibe-lcd.txt" /usr/lib/firmware/vibe-lcd.bin
  install -m 644 "$SRC/hw/firmware/bmi270-config.bin" /usr/lib/firmware/
  install -m 644 "$SRC/hw/firmware/bmi270-config.LICENSE" /usr/lib/firmware/
}

step_dkms() {
  log "Audio driver and Wi-Fi fix (DKMS)"
  local k p
  # a re-run: forget the old build so the new sources are the ones that get built. (Not
  # "dkms status | grep -q": grep quits early, dkms dies of SIGPIPE and pipefail makes it false.)
  # The same goes for the package from before the rename: it builds the same .ko files, so the two
  # must never both be registered.
  if [ -n "$(dkms status czero-audio/1.0 2>/dev/null)" ]; then
    dkms remove czero-audio/1.0 --all || true
  fi
  rm -rf /usr/src/czero-audio-1.0
  for p in vibe-audio vibe-wifi; do
    if [ -n "$(dkms status $p/1.0 2>/dev/null)" ]; then
      dkms remove $p/1.0 --all || true
    fi
    rm -rf /usr/src/$p-1.0
    install -d /usr/src/$p-1.0
    install -m 644 "$SRC"/hw/dkms/$p/* /usr/src/$p-1.0/
    dkms add $p/1.0 || true
  done
  for k in $(ls /lib/modules | grep -E 'rpi-v8$' | sort -V); do
    if [ -e "/lib/modules/$k/build" ]; then
      dkms install vibe-audio/1.0 -k "$k"
      dkms install vibe-wifi/1.0 -k "$k" || echo "  (no Wi-Fi fix for $k: WPA3 joins stay slow there)"
    else
      echo "  (no headers for $k, skipped)"
    fi
  done
  ls /lib/modules/*/updates/dkms/snd-soc-es8389.ko* 2>/dev/null || die "audio driver was not built"
  dkms status
}

step_initramfs() {
  log "Initramfs (early boot banner: LCD driver, its firmware, the picture)"
  update-initramfs -u -k all
}

step_boot_config() {
  log "Boot configuration"
  local cfg=/boot/firmware/config.txt cmd=/boot/firmware/cmdline.txt f
  if [ "$MODE" = live ]; then
    # kept once, so a re-run never overwrites the original with an already edited copy. A
    # .pre-czero backup (made before the rename) is the oldest original: keep that one.
    for f in "$cfg" "$cmd"; do
      [ -e "$f.pre-vibe" ] || [ -e "$f.pre-czero" ] || cp -p "$f" "$f.pre-vibe"
    done
  fi
  sed -i -e 's/^#dtparam=i2c_arm=on/dtparam=i2c_arm=on/' \
         -e 's/^#dtparam=i2s=on/dtparam=i2s=on/' \
         -e 's/^#dtparam=spi=on/dtparam=spi=on/' \
         -e 's/^dtparam=audio=on/dtparam=audio=off/' \
         -e 's/^camera_auto_detect=1/camera_auto_detect=0/' \
         -e 's/^dtoverlay=vc4-kms-v3d$/dtoverlay=vc4-kms-v3d,cma-64/' "$cfg"
  # Replace the VibeCardZero block, so an update brings its changes too. The block went by "czero-os"
  # before the rename, so both names of its markers are recognised. Blocks written before the end
  # marker existed ended with the czero-audio overlay (the block was unchanged until then): that is
  # the old name of the overlay on purpose, since such a block can only be an old one.
  local begin='# ---- VibeCardZero: CardputerZero hardware ----' end='# ---- end of VibeCardZero ----' hasend=0
  local obegin='# ---- czero-os: CardputerZero hardware ----' oend='# ---- end of czero-os ----'
  grep -qxF -e "$end" -e "$oend" "$cfg" && hasend=1
  grep -qxF "$obegin" "$cfg" && BOOT_RENAMED=1
  # (blank lines are held back so the ones before the old block and at the end don't pile up)
  awk -v b="$begin" -v ob="$obegin" -v e="$end" -v oe="$oend" -v hasend="$hasend" '
    $0 == b || $0 == ob { skip = 1; blanks = ""; next }
    skip && ($0 == e || $0 == oe || (hasend == 0 && $0 == "dtoverlay=czero-audio")) { skip = 0; next }
    skip { next }
    /^[ \t]*$/ { blanks = blanks "\n"; next }
    { printf "%s", blanks; blanks = ""; print }' "$cfg" > "$cfg.vibe-new"
  cat "$SRC/hw/boot/config-vibe.txt" >> "$cfg.vibe-new"
  mv "$cfg.vibe-new" "$cfg"
  # config.txt asks for the new overlays now, so the old ones are no longer needed (not before:
  # a reboot with the old config.txt and no old overlays would be a black screen)
  if ! grep -q '^dtoverlay=czero' "$cfg"; then
    rm -f /boot/firmware/overlays/czero.dtbo /boot/firmware/overlays/czero-audio.dtbo \
          /usr/lib/firmware/czero-lcd.bin
  fi
  sed -i -e 's/console=serial0,115200 //' -e 's/ quiet//' "$cmd"
  grep -q consoleblank "$cmd" || sed -i 's/$/ consoleblank=0/' "$cmd"
  echo "--- config.txt (tail)"; tail -14 "$cfg"
  echo "--- cmdline.txt"; cat "$cmd"
}

step_settings() {
  log "System settings"
  local cs=/etc/default/console-setup host oldhost
  sed -i 's/^XKBLAYOUT=.*/XKBLAYOUT="us"/' /etc/default/keyboard
  grep -q '^FONTFACE=' "$cs" && sed -i 's/^FONTFACE=.*/FONTFACE="Terminus"/' "$cs" || echo 'FONTFACE="Terminus"' >> "$cs"
  grep -q '^FONTSIZE=' "$cs" && sed -i 's/^FONTSIZE=.*/FONTSIZE="6x12"/' "$cs" || echo 'FONTSIZE="6x12"' >> "$cs"

  # the image always gets a name; a live Pi keeps the one its owner chose unless asked
  host="${VIBE_HOSTNAME:-}"
  [ -n "$host" ] || [ "$MODE" = live ] || host=cardputer
  if [ -n "$host" ]; then
    oldhost=$(cat /etc/hostname)
    echo "$host" > /etc/hostname
    sed -i "s/127\.0\.1\.1.*$oldhost/127.0.1.1\t$host/" /etc/hosts
  fi
  if [ -n "${VIBE_WIFI_COUNTRY:-}" ]; then
    raspi-config nonint do_wifi_country "$VIBE_WIFI_COUNTRY" || true
  fi
  if [ -n "${VIBE_TIMEZONE:-}" ]; then
    ln -sf "/usr/share/zoneinfo/$VIBE_TIMEZONE" /etc/localtime
    echo "$VIBE_TIMEZONE" > /etc/timezone
  fi
}

step_units() {
  log "Services"
  local user shell
  # bluealsa: its package enables it too, but vibe-bt-audio (Bluetooth headsets) hangs off it
  systemctl enable vibe-early.service vibe-splash.service vibed.service vibe-firstboot.service \
                   bluealsa.service vibe-bt-audio.service keyd.service \
                   vibe-cloud-init-off.service vibe-ssh-close.service
  systemctl mask userconfig.service
  # Nothing for them to do on this board (no LVM, no bootloader EEPROM), at the busiest point of boot
  systemctl disable e2scrub_reap.service rpi-eeprom-update.service || true
  # its work is in ExecStop, so it has to be running by the reboot at the end of a live install
  if [ "$MODE" = live ] && systemd_running; then systemctl start vibe-ssh-close.service || true; fi
  systemctl list-unit-files 'vibe*' keyd.service userconfig.service --no-pager || true

  if [ "$MODE" = live ]; then
    # The account, Wi-Fi and SSH were set up when the card was flashed; the wizard would only
    # repeat them. With no usable uid 1000 user it still runs and creates one.
    user=$(getent passwd 1000 | cut -d: -f1 || true)
    shell=$(getent passwd 1000 | cut -d: -f7 || true)
    case "$shell" in
      ""|*/nologin|*/false) echo "no login user with uid 1000: the first-boot wizard will run" ;;
      *) echo "configured by install.sh for $user" > "$STATE/firstboot.done"
         echo "first-boot wizard skipped for $user" ;;
    esac
  fi
}

step_record() {
  local ver
  ver=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$SRC/rootfs/opt/vibe/lib/vibe/__init__.py" | head -1)
  {
    date -u +"%Y-%m-%d %H:%M:%S UTC"
    echo "mode: $MODE"
    echo "source: $SRC_LABEL"
    echo "kit version: ${ver:-unknown}"
  } > "$STATE/installed"
}

step_finish() {
  [ "$MODE" = live ] || return 0
  # the detached run's own sources are in use until here
  if [ "${VIBE_SRC_DOWNLOADED:-}" = 1 ] && [ "$SRC" = "$SRC_DIR" ]; then
    cd /
    rm -rf "$SRC_DIR"
  fi
  log "VibeCardZero is installed"
  cat <<'EOF'
Next the Cardputer reboots into the boot banner and then the vibe launcher.
Hold Esc for Home at any time; Ctrl+C in the launcher gives a shell.
EOF
}

schedule_reboot() {
  [ "$MODE" = live ] || return 0
  if [ "$NO_REBOOT" = 1 ]; then
    echo "Not rebooting (--no-reboot). Reboot to finish: sudo reboot"
  elif systemd_running; then
    echo "Rebooting in a few seconds."
    # a timer unit, so the reboot doesn't depend on this process staying alive
    systemd-run --quiet --on-active=6s systemctl reboot
  else
    echo "Reboot to finish: sudo reboot"
  fi
}

on_exit() {
  local rc=$?
  if [ "$DETACHED" = 1 ]; then
    mkdir -p "$STATE"
    [ "$rc" = 0 ] || RESULT=failed
    echo "$RESULT" > "$STATE/install-result"
  fi
  return $rc
}

run_install() {
  [ -f "$SRC/rootfs/opt/vibe/lib/vibe/__init__.py" ] || die "Source tree not found."
  [ -n "$SRC_LABEL" ] || SRC_LABEL="local checkout"
  export DEBIAN_FRONTEND=noninteractive
  step_packages
  step_tailscale
  step_old_kernels
  step_files
  step_overlays
  # config.txt right after the overlays it names. On a system from before the rename, the
  # initramfs follows at once too: config.txt now asks for vibe-lcd.bin early in boot, which only
  # the new initramfs carries, and the audio driver's build below can still fail.
  step_boot_config
  [ "$BOOT_RENAMED" = 0 ] || step_initramfs
  step_dkms
  step_initramfs
  step_settings
  step_units
  step_record
  step_finish
  RESULT=ok
  # the result file is written by the EXIT trap, so it exists before the reboot starts
  if [ "$DETACHED" = 1 ]; then
    mkdir -p "$STATE"; echo ok > "$STATE/install-result"
  fi
  schedule_reboot
}

main() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --image) MODE=image ;;
      --no-reboot) NO_REBOOT=1 ;;
      --force) FORCE=1 ;;
      --detached) DETACHED=1 ;;
      -h|--help) usage; exit 0 ;;
      *) usage >&2; die "Unknown option: $1" ;;
    esac
    shift
  done
  # when piped from curl, bash reads this script from stdin: keep every command off it
  exec </dev/null
  trap on_exit EXIT

  if [ "$MODE" = image ]; then
    find_local_src || die "--image needs a checkout of the repository next to install.sh."
    SRC_LABEL="local checkout"
    check_crlf
    run_install
    return 0
  fi

  [ "$(id -u)" = 0 ] || die "Run this as root: put sudo in front of bash, as in the install command."

  if [ "$DETACHED" = 1 ]; then
    find_local_src || die "--detached needs the source tree next to install.sh."
    [ -n "${VIBE_SRC_DOWNLOADED:-}" ] && SRC_LABEL="$VIBE_REPO@$VIBE_REF" || SRC_LABEL="local checkout"
    run_install
    return 0
  fi

  ensure_curl
  preflight
  if systemd_running && systemctl is-active --quiet "$UNIT" 2>/dev/null; then
    die "An install is already running. Watch it with: tail -f $LOG_FILE"
  fi
  if find_local_src; then
    SRC_LABEL="local checkout"
  else
    fetch_src
  fi
  check_crlf

  if systemd_running; then
    detach
  else
    run_install
  fi
}

main "$@"
