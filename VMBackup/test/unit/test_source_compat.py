"""Guards that every shipped source file can load on the running Python.

The extension runs on whatever Python the VM has (2.7 through 3.14 in CI), so
these checks cover files that have no unit tests of their own.
"""

import os
import re
import sys
import unittest
import warnings

try:
    from configparser import RawConfigParser
except ImportError:
    from ConfigParser import RawConfigParser


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
_COVERAGERC = os.path.join(_VMBACKUP_DIR, ".coveragerc")

# PEP 263 encoding declaration, valid only on the first two lines.
_CODING_RE = re.compile(br"^[ \t\f]*#.*?coding[:=][ \t]*[-\w.]+")

ALLOWED_OMITS = set([
    "*/main/WaagentLib.py",
    "${VMBACKUP_COVERAGE_TEMP}/vmbackup-test-ext-*/main/Utils/__init__.py",
])


def _main_sources():
    for root, _, files in os.walk(_MAIN_DIR):
        for name in sorted(files):
            if name.endswith(".py"):
                yield os.path.join(root, name)


def _read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def _relative(path):
    return os.path.relpath(path, _VMBACKUP_DIR)


class SourceCompatTests(unittest.TestCase):

    def test_all_main_sources_compile(self):
        sources = list(_main_sources())
        self.assertIn(os.path.join(_MAIN_DIR, "handle.py"), sources)
        failures = []
        for path in sources:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    compile(_read_bytes(path), path, "exec")
                except SyntaxError as error:
                    failures.append("%s: %s" % (_relative(path), error))
        self.assertEqual(
            [], failures,
            "Sources that don't compile on Python %d.%d:\n%s" % (
                sys.version_info[0], sys.version_info[1], "\n".join(failures)))

    def test_non_ascii_sources_declare_encoding(self):
        # Python 2 refuses to load a non-ASCII source file without a PEP 263
        # declaration. That took the extension down on 2.7 VMs after #2124.
        undeclared = []
        for path in _main_sources():
            data = _read_bytes(path)
            try:
                data.decode("ascii")
                continue
            except UnicodeDecodeError:
                pass
            if not any(_CODING_RE.match(line) for line in data.splitlines()[:2]):
                undeclared.append(_relative(path))
        self.assertEqual(
            [], undeclared,
            "Non-ASCII sources need '# -*- coding: utf-8 -*-' on line 1 or 2 "
            "(or ASCII-only text): " + ", ".join(undeclared))

    def test_coverage_omits_only_allowed_files(self):
        parser = RawConfigParser()
        parser.read(_COVERAGERC)
        omits = set(
            line.strip()
            for line in parser.get("run", "omit").splitlines()
            if line.strip())
        self.assertEqual(ALLOWED_OMITS, omits)


if __name__ == "__main__":
    unittest.main()
