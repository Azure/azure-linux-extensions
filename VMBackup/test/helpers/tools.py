"""Shared helpers for VMBackup unit tests."""

import contextlib
import inspect
import os
import sys
import types


VMBACKUP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
UTILS_DIR = os.path.join(VMBACKUP_DIR, "main", "Utils")


def purge_modules(*names):
    """Remove modules so import-time behavior can be tested again."""
    for name in names:
        sys.modules.pop(name, None)


def patch_attr(test, obj, name, value):
    """Set ``obj.name`` to ``value`` until ``test`` finishes.

    For classes the raw ``__dict__`` entry is restored, so static and class
    methods keep their descriptors and inherited attributes are un-shadowed.

    TODO: switch to unittest.mock.patch.object once Python 2.7 support ends.
    """
    missing = object()
    if inspect.isclass(obj):
        original = obj.__dict__.get(name, missing)
    else:
        original = getattr(obj, name, missing)
    setattr(obj, name, value)
    if original is missing:
        test.addCleanup(delattr, obj, name)
    else:
        test.addCleanup(setattr, obj, name, original)


LINUX_ONLY_MODULES = ("fcntl", "pwd")


def _unavailable_module(name):
    module = types.ModuleType(name)

    def __getattr__(attr):
        raise AttributeError(
            "%s.%s is Linux-only; run this test on Linux" % (name, attr))

    module.__getattr__ = __getattr__
    return module


@contextlib.contextmanager
def linux_only_module_stubs():
    """Let Windows import modules that import Linux-only stdlib modules.

    On Linux this does nothing, so the real modules are used. On Windows the
    stubs are only importable inside the block; any attribute access fails,
    so tests that reach Linux-only behavior fail instead of passing silently.
    """
    added = []
    if sys.platform == "win32":
        for name in LINUX_ONLY_MODULES:
            if name not in sys.modules:
                sys.modules[name] = _unavailable_module(name)
                added.append(name)
    try:
        yield
    finally:
        for name in added:
            sys.modules.pop(name, None)
