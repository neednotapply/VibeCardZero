#!/usr/bin/env python3
"""Copy saved Wi-Fi networks, with their passwords, to a Cardputer: a one-time import.

    python tools/wifi-export.py [ssh-host]           this Windows PC's networks
    python tools/wifi-export.py --phone [ssh-host]   an Android phone's networks, over ADB
    ... --list                                       only show what would be sent (no passwords)
    ... --save FILE                                  write a bundle instead; import it on the
                                                     Cardputer with sudo czero-ctl wifi import FILE

The default ssh-host is cardputer. The Cardputer adds only networks it doesn't have yet
(`sudo czero-ctl wifi import -`), so when the phone and the PC both know a network, the one
sent first wins. Open networks get the low preference there, since many have a sign-in page.
Networks that sign in with a username (WPA2-Enterprise, Passpoint) are skipped.

PC: passwords come from Windows' own Wi-Fi service (wlanapi), in memory. No admin needed.

Phone: Android 10 or later with Wireless debugging (or USB debugging) on, and adb connected.
Android lets its ADB shell read saved Wi-Fi passwords, so the phone needs no root and no app:
this builds tools/android/WifiDump.java (needs a JDK and the Android SDK's build-tools and a
platform), runs it once on the phone with app_process, and deletes it. Pass --serial when adb
sees more than one device.

Nothing is written to disk unless you ask for --save, and that file holds the passwords in
plain text: delete it once imported.
"""
import argparse
import ctypes
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "rootfs", "opt", "czero", "lib"))
from czero import wifi  # noqa: E402

PLAINTEXT_KEY = 4        # WLAN_PROFILE_GET_PLAINTEXT_KEY


# Windows ---------------------------------------------------------------------------------
def windows_profiles():
    """The XML of every Wi-Fi profile on every Wi-Fi adapter, with keys in clear."""
    from ctypes import wintypes as wt

    class GUID(ctypes.Structure):
        _fields_ = [("a", wt.DWORD), ("b", wt.WORD), ("c", wt.WORD), ("d", ctypes.c_ubyte * 8)]

    class IFACE(ctypes.Structure):
        _fields_ = [("guid", GUID), ("desc", ctypes.c_wchar * 256), ("state", ctypes.c_uint)]

    class IFACE_LIST(ctypes.Structure):
        _fields_ = [("count", wt.DWORD), ("index", wt.DWORD), ("items", IFACE * 1)]

    class PROFILE(ctypes.Structure):
        _fields_ = [("name", ctypes.c_wchar * 256), ("flags", wt.DWORD)]

    class PROFILE_LIST(ctypes.Structure):
        _fields_ = [("count", wt.DWORD), ("index", wt.DWORD), ("items", PROFILE * 1)]

    api = ctypes.WinDLL("wlanapi")
    api.WlanOpenHandle.argtypes = [wt.DWORD, ctypes.c_void_p, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.HANDLE)]
    api.WlanEnumInterfaces.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(IFACE_LIST))]
    api.WlanGetProfileList.argtypes = [wt.HANDLE, ctypes.POINTER(GUID), ctypes.c_void_p,
                                       ctypes.POINTER(ctypes.POINTER(PROFILE_LIST))]
    api.WlanGetProfile.argtypes = [wt.HANDLE, ctypes.POINTER(GUID), wt.LPCWSTR, ctypes.c_void_p,
                                   ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD)]
    api.WlanFreeMemory.argtypes = [ctypes.c_void_p]
    api.WlanCloseHandle.argtypes = [wt.HANDLE, ctypes.c_void_p]

    def ok(err, what):
        if err:
            raise OSError(f"{what} failed: {ctypes.FormatError(err)} ({err})")

    handle, version = wt.HANDLE(), wt.DWORD()
    ok(api.WlanOpenHandle(2, None, ctypes.byref(version), ctypes.byref(handle)), "WlanOpenHandle")
    out = []
    try:
        ifaces = ctypes.POINTER(IFACE_LIST)()
        ok(api.WlanEnumInterfaces(handle, None, ctypes.byref(ifaces)), "WlanEnumInterfaces")
        try:
            n = ifaces.contents.count
            for iface in ctypes.cast(ctypes.byref(ifaces.contents.items), ctypes.POINTER(IFACE * n)).contents:
                plist = ctypes.POINTER(PROFILE_LIST)()
                ok(api.WlanGetProfileList(handle, ctypes.byref(iface.guid), None, ctypes.byref(plist)),
                   "WlanGetProfileList")
                try:
                    m = plist.contents.count
                    for p in ctypes.cast(ctypes.byref(plist.contents.items), ctypes.POINTER(PROFILE * m)).contents:
                        xml, flags, access = wt.LPWSTR(), wt.DWORD(PLAINTEXT_KEY), wt.DWORD()
                        err = api.WlanGetProfile(handle, ctypes.byref(iface.guid), p.name, None,
                                                 ctypes.byref(xml), ctypes.byref(flags), ctypes.byref(access))
                        if err:
                            print(f"  {p.name}: couldn't read it ({ctypes.FormatError(err)})", file=sys.stderr)
                            continue
                        out.append(xml.value)
                        api.WlanFreeMemory(ctypes.cast(xml, ctypes.c_void_p))
                finally:
                    api.WlanFreeMemory(plist)
        finally:
            api.WlanFreeMemory(ifaces)
    finally:
        api.WlanCloseHandle(handle, None)
    return out


def pc_networks():
    if os.name != "nt":
        sys.exit("This reads Windows' Wi-Fi profiles: run it on the Windows PC (or use --phone).")
    nets, seen = [], set()
    for xml in windows_profiles():
        net = wifi.from_windows(xml)
        if net["ssid"] not in seen:          # the same profile on two adapters
            seen.add(net["ssid"])
            nets.append(net)
    return nets


# Android phone over ADB ---------------------------------------------------------------------
def _version_key(path):
    return [int(x) for x in re.findall(r"\d+", os.path.basename(os.path.dirname(path)))] or [0]


def _sdk_dirs():
    dirs = [os.environ.get(k) for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT")]
    adb = shutil.which("adb")
    if adb:
        dirs.append(os.path.dirname(os.path.dirname(os.path.realpath(adb))))  # .../platform-tools/adb
    dirs.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk"))
    return [d for d in dirs if d and os.path.isdir(d)]


def _find(pattern, what):
    hits = [p for d in _sdk_dirs() for p in glob.glob(os.path.join(d, pattern))]
    if not hits:
        sys.exit(f"Couldn't find {what} in the Android SDK ({pattern}). Set ANDROID_HOME, or "
                 "install it with: sdkmanager \"build-tools;36.0.0\" \"platforms;android-36\"")
    return max(hits, key=_version_key)


def build_dex(workdir):
    """Compile tools/android/WifiDump.java into classes.dex in workdir."""
    android_jar = _find(os.path.join("platforms", "android-*", "android.jar"), "an Android platform")
    d8 = _find(os.path.join("build-tools", "*", "d8.bat" if os.name == "nt" else "d8"), "build-tools (d8)")
    java_home = os.environ.get("JAVA_HOME")
    javac = os.path.join(java_home, "bin", "javac") if java_home else None
    if not javac or not shutil.which(javac):
        javac = shutil.which("javac")
    if not javac:
        sys.exit("Couldn't find javac: install a JDK (17 or later), or set JAVA_HOME.")
    env = dict(os.environ, JAVA_HOME=os.path.dirname(os.path.dirname(os.path.realpath(javac))))
    classes = os.path.join(workdir, "classes")
    os.makedirs(classes)

    def run(*cmd):
        r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if r.returncode:
            sys.exit(f"Building the phone helper failed:\n{r.stdout}{r.stderr}")

    run(javac, "--release", "11", "-nowarn", "-Xlint:-options", "-cp", android_jar,
        "-d", classes, os.path.join(HERE, "android", "WifiDump.java"))
    run(d8, "--release", "--min-api", "29", "--lib", android_jar, "--output", workdir,
        *glob.glob(os.path.join(classes, "*.class")))
    dex = os.path.join(workdir, "classes.dex")
    if not os.path.exists(dex):
        sys.exit(f"Building the phone helper failed: d8 wrote no {dex}")
    return dex


def _adb(serial, *args, **kw):
    adb = shutil.which("adb") or os.path.join(_sdk_dirs()[0], "platform-tools", "adb")
    return subprocess.run([adb, *(["-s", serial] if serial else []), *args],
                          capture_output=True, timeout=kw.pop("timeout", 60), **kw)


def pick_phone(serial):
    r = _adb(None, "devices", "-l", text=True)
    devices = [f[0] for f in (line.split() for line in r.stdout.splitlines()[1:])
               if len(f) > 1 and f[1] == "device"]
    if serial:
        if serial not in devices:
            sys.exit(f"adb doesn't see {serial}. It sees: {', '.join(devices) or 'nothing'}")
        return serial
    if not devices:
        sys.exit("adb sees no phone. On the phone: Settings > System > Developer options > "
                 "Wireless debugging, then `adb pair` and `adb connect` with what it shows.")
    if len(devices) > 1:
        names = [f"  {d}  {_adb(d, 'shell', 'getprop ro.product.model', text=True).stdout.strip()}"
                 for d in devices]
        sys.exit("adb sees more than one device; pick the phone with --serial:\n" + "\n".join(names))
    return devices[0]


def phone_networks(serial):
    serial = pick_phone(serial)
    model = _adb(serial, "shell", "getprop ro.product.model", text=True).stdout.strip() or serial
    print(f"Reading the saved networks of {model}...")
    remote = f"/data/local/tmp/czero-wifidump-{uuid.uuid4().hex[:8]}.dex"
    with tempfile.TemporaryDirectory() as work:
        dex = build_dex(work)
        r = _adb(serial, "push", dex, remote, text=True)
        if r.returncode:
            sys.exit(f"Couldn't copy the helper to the phone: {r.stderr.strip()}")
        try:
            r = _adb(serial, "exec-out", f"CLASSPATH={remote} app_process / WifiDump")
        finally:
            _adb(serial, "shell", "rm", "-f", remote)
    out = r.stdout.decode("utf-8", "replace")
    line = next((x for x in out.splitlines() if x.startswith('{"sdk"')), None)
    if not line:
        sys.exit(f"The phone didn't list its networks:\n{out.strip()[-2000:]}")
    dump = json.loads(line)
    if not dump["networks"]:
        sys.exit("The phone listed no saved networks. Is Location on? Android hides saved "
                 "networks from apps without it.")
    return wifi.from_android(dump), f"Android phone ({model})"


# both -------------------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("host", nargs="?", default="cardputer", help="SSH host of the Cardputer")
    p.add_argument("--phone", action="store_true", help="an Android phone's networks, over ADB")
    p.add_argument("--serial", help="which phone, when adb sees more than one device")
    p.add_argument("--list", action="store_true", help="only show what would be sent")
    p.add_argument("--save", metavar="FILE", help="write a bundle file instead of sending")
    a = p.parse_args()
    for stream in (sys.stdout, sys.stderr):      # an emoji in a name, on a cp1252 pipe
        stream.reconfigure(errors="replace")
    if a.phone:
        nets, source = phone_networks(a.serial)
    else:
        nets, source = pc_networks(), "Windows PC"
    for n in nets:
        why = wifi.problem(n) or ("Xfinity: set up in Settings > Network > Xfinity WiFi"
                                  if n["ssid"] in wifi.XFINITY_NAMES else "")
        mark = "skip" if why else "send"
        print(f"  {mark}  {wifi.ssid_text(n['ssid'])[:32]:32}  {wifi.security_name(n['security']):10}"
              f"{'' if n.get('auto', True) else '  by hand'}{'  hidden' if n['hidden'] else ''}"
              f"{'  (' + why + ')' if why else ''}")
    usable = [n for n in nets if not wifi.problem(n)]
    print(f"{len(usable)} of {len(nets)} networks can go to the Cardputer.")
    if a.list or not usable:
        return
    bundle = wifi.to_bundle(usable, source=source)
    if a.save:
        fd = os.open(a.save, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(bundle)
        print(f"Saved to {a.save}. It holds the passwords in plain text: delete it once imported.")
        return
    ssh = shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
    r = subprocess.run([ssh, a.host, "sudo czero-ctl wifi import -"], input=bundle.encode(),
                       capture_output=True, timeout=180)
    sys.stdout.write(r.stdout.decode(errors="replace"))
    if r.returncode:
        sys.exit(f"The Cardputer said: {r.stderr.decode(errors='replace').strip()}")


if __name__ == "__main__":
    main()
