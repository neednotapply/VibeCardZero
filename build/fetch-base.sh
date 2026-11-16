#!/usr/bin/env bash
# Download (once) and verify the official Raspberry Pi OS Lite 64-bit image.
# Usage: fetch-base.sh [cache_dir]   -> prints the path of the verified .img.xz
set -euo pipefail

CACHE="${1:-/root/czero-build/cache}"
mkdir -p "$CACHE"
cd "$CACHE"

LATEST="https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
URL="$(curl -fsIL -o /dev/null -w '%{url_effective}' "$LATEST")"
FILE="$(basename "$URL")"

if [ ! -f "$FILE" ]; then
    echo "Downloading $URL" >&2
    curl -fSL --retry 3 -o "$FILE.part" "$URL"
    mv "$FILE.part" "$FILE"
fi
curl -fsSL -o "$FILE.sha256" "$URL.sha256"
sha256sum -c "$FILE.sha256" >&2

echo "$CACHE/$FILE"
