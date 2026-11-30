"""czero: the old name of the vibe kit, kept so apps written before the rename still run.

Until 2026-11-29 the kit was called `czero`. Apps that exist only on someone's device (Claude wrote
them there) say `import czero`, `from czero import tui` or `python3 -m czero.apps`, and nobody
should have to edit them. So this package makes `czero` and every `czero.X` another name for the
very same module object as `vibe` / `vibe.X`: `czero.tui is vibe.tui`. That matters because the
kit keeps module-level state (the app log, Home), which a second copy of a module would split in two.

How: importing this package replaces itself in sys.modules with the vibe package, and a finder
on sys.meta_path answers `czero.X` by importing `vibe.X` and handing that module back.
New code uses `vibe`. This package is never imported by the kit itself.
"""
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys

import vibe

PREFIX = "czero."


class _Alias(importlib.abc.Loader):
    """Loads czero.X by returning the already imported vibe.X, untouched."""

    def __init__(self, target):
        self.target = target
        self.real_spec = None

    def create_module(self, spec):
        mod = importlib.import_module(self.target)
        # The import machinery overwrites __spec__ of the module it is given (not __name__ or
        # __loader__); keep the real one to put back in exec_module.
        self.real_spec = getattr(mod, "__spec__", None)
        return mod

    def exec_module(self, module):
        if self.real_spec is not None:
            module.__spec__ = self.real_spec

    def get_code(self, fullname):
        # `python3 -m czero.apps` asks the loader for the code to run (runpy)
        real = importlib.util.find_spec(self.target)
        loader = getattr(real, "loader", None)
        if loader is None or not hasattr(loader, "get_code"):
            raise ImportError(f"no code for {fullname}", name=fullname)
        return loader.get_code(self.target)

    def is_package(self, fullname):
        real = importlib.util.find_spec(self.target)
        return bool(real and real.submodule_search_locations is not None)


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(PREFIX):
            return None
        target_name = "vibe." + fullname[len(PREFIX):]
        try:
            real = importlib.util.find_spec(target_name)
        except (ImportError, ValueError):
            return None
        if real is None:
            return None
        # origin: runpy takes the script's __file__ from it, and apps.py needs __file__
        return importlib.machinery.ModuleSpec(
            fullname, _Alias(target_name), origin=real.origin,
            is_package=real.submodule_search_locations is not None)


if not any(isinstance(f, _Finder) for f in sys.meta_path):
    sys.meta_path.insert(0, _Finder())

# Last: the import of `czero` itself ends with whatever is in sys.modules["czero"], which is vibe.
sys.modules[__name__] = vibe

# A literal line, written the way a kit from before the rename reads one (its share.py looks for
# this at the start of a line in czero/__init__.py). It keeps old app packs from replacing this
# package with their own copy of the kit: they only do that for an older version. It must never be
# lower than 2026.11.29.1, the last kit that was called czero; raise it only together with vibe's.
__version__ = "2026.11.29.2"
