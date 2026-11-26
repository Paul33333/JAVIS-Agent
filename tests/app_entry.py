"""
The FastAPI entry for tests: one read-only handle over the app's modules.

The entry used to be a single 2800-line module, so tests read everything off
it (`mod.share_conversation`, `mod.create_conversation`, `mod.config`) and
patched it in place. Since the split into routers/*.py, a name lives in the
router that defines it and is *bound* into every router that imports it —
patching it anywhere else silently does nothing. So this handle resolves reads
across the routers (then the entry, then db), and refuses writes: patch the
router that uses the name instead, e.g.

    monkeypatch.setattr(routers.research, "stream_qa", fake)
"""

import importlib.util
import os
from types import ModuleType

from core import db

_ENTRY_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "server.py")
_entry_module = None


def entry_module() -> ModuleType:
    """The entry module itself (`app`, `lifespan`), executed once. Executing it
    imports every router together, so they all capture one `config`."""
    global _entry_module
    if _entry_module is None:
        spec = importlib.util.spec_from_file_location("dra_entry", _ENTRY_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _entry_module = mod
    return _entry_module


class _Entry:
    def __init__(self):
        entry = entry_module()
        from routers import (
            accounts,
            common,
            conversations,
            files,
            projects,
            research,
            shares,
            tasks,
        )
        object.__setattr__(self, "_modules", (
            research, conversations, projects, tasks, files, shares, accounts, common, entry, db))

    def __getattr__(self, name):
        for m in self._modules:
            if hasattr(m, name):
                return getattr(m, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        users = [m.__name__ for m in self._modules if hasattr(m, name)]
        raise AttributeError(
            f"don't patch {name!r} on the entry handle — patch the module that uses it "
            f"(bound in: {', '.join(users) or 'nowhere'})")

    __delattr__ = __setattr__


_entry = None


def entry() -> _Entry:
    global _entry
    if _entry is None:
        _entry = _Entry()
    return _entry
