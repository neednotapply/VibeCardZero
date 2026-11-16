#!/usr/bin/env python3
"""Extract Bosch's BMI270 feature-engine config blob (BSD-3-Clause) from the official
BMI270_SensorAPI source and save it as hw/firmware/bmi270-config.bin, together with
Bosch's license header in hw/firmware/bmi270-config.LICENSE.

Usage: fetch-bmi270-config.py <repo_root>
"""
import pathlib
import re
import sys
import urllib.request

URL = "https://raw.githubusercontent.com/boschsensortec/BMI270_SensorAPI/master/bmi270.c"


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    src = urllib.request.urlopen(URL, timeout=60).read().decode("utf-8", "replace")

    m = re.search(r"bmi270_config_file\[\]\s*=\s*\{(.*?)\};", src, re.S)
    if not m:
        raise SystemExit("bmi270_config_file[] not found in Bosch source")
    data = bytes(int(x, 16) for x in re.findall(r"0x([0-9a-fA-F]{2})", m.group(1)))
    if len(data) != 8192:
        raise SystemExit(f"unexpected config size {len(data)} (want 8192)")

    lic = re.match(r"\s*/\*\*?(.*?)\*/", src, re.S)
    out = root / "hw" / "firmware"
    out.mkdir(parents=True, exist_ok=True)
    (out / "bmi270-config.bin").write_bytes(data)
    (out / "bmi270-config.LICENSE").write_text(
        "bmi270-config.bin is bmi270_config_file[] from Bosch Sensortec's BMI270_SensorAPI\n"
        f"({URL}).\nLicense header of that file:\n\n" + (lic.group(1).replace("\r", "") if lic else "(not found)") + "\n",
        encoding="utf-8")
    print(f"wrote {out / 'bmi270-config.bin'} ({len(data)} bytes), first bytes {data[:4].hex()}")


if __name__ == "__main__":
    main()
