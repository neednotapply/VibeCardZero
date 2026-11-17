#!/usr/bin/python3
"""Claude: the AI assistant that builds, changes and fixes apps on this device."""
TITLE = "Claude"

# Opens Claude Code in your apps folder (~/.local/share/czero/apps). Everything after the
# app name goes to claude: `czero claude -c` continues the last chat, `czero claude update`
# updates it. How Claude works here is set system-wide in /etc/claude-code/ (CLAUDE.md, the
# czero-app skill, managed-settings.json), so every session already knows the app method.
import os
import shutil
import subprocess
import sys

CLAUDE = os.path.expanduser("~/.local/bin/claude")
WORKDIR = os.path.expanduser("~/.local/share/czero/apps")
INSTALLER = "https://claude.ai/install.sh"


def find_claude():
    if os.access(CLAUDE, os.X_OK):
        return CLAUDE
    return shutil.which("claude")


def install():
    print("Claude Code isn't installed for this user yet.\n"
          "Installing downloads it from claude.ai (about 370 MB on disk, a few minutes).")
    if input("Install now? [y/N] ").strip().lower() != "y":
        return None
    if subprocess.call(["bash", "-c", f"curl -fsSL {INSTALLER} | bash"]) != 0:
        input("Install failed (see above). Press Enter.")
        return None
    return find_claude()


def main():
    if os.geteuid() == 0:
        sys.exit("Run Claude as your own user, not root.")
    exe = find_claude() or install()
    if not exe:
        return
    os.makedirs(WORKDIR, exist_ok=True)
    os.chdir(WORKDIR)
    os.execv(exe, [exe] + sys.argv[1:])


if __name__ == "__main__":
    main()
