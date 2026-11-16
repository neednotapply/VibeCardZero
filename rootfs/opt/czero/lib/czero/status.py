"""Live status snapshot maintained by czerod in /run/czero/status.json.

Reading this is cheap (no I2C traffic), so status bars and apps should use it:

    from czero import status
    s = status.read()          # {'battery': {...}, 'layers': [...], 'updated': ...}
"""
import json
import os
import tempfile
import time

RUN_DIR = "/run/czero"
PATH = os.path.join(RUN_DIR, "status.json")


def read():
    try:
        with open(PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write(data):
    os.makedirs(RUN_DIR, exist_ok=True)
    data = dict(data, updated=time.time())
    fd, tmp = tempfile.mkstemp(dir=RUN_DIR, prefix=".status.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, PATH)
