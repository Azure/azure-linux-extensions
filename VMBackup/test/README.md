# VMBackup tests

## Running

From the `VMBackup` folder:

```
python -m unittest discover -s test -p "test_*.py" -v
```

Any test file can also be run directly, for example
`python test/unit/utils_tests/test_handler_util.py`.

CI (`.github/workflows/vmbackup-tests.yml`) runs the suite on Python 2.7 and
3.8-3.14, and measures coverage on Python 3.12. The coverage settings and the
`fail_under` floor are in `VMBackup/.coveragerc`.

## Layout

Each production module gets one test file named `test_<module_in_snake_case>.py`.
The file goes in the folder that mirrors the module's folder under `main/`:

| Source folder | Test folder |
|---|---|
| `main/` | `test/unit/` |
| `main/Utils/` | `test/unit/utils_tests/` |
| `main/patch/` | `test/unit/patch_tests/` |
| `main/workloadPatch/` | `test/unit/workload_patch_tests/` |
| `main/IaaSExtensionSnapshotService/` | `test/unit/snapshot_service_tests/` |

For example, `main/Utils/DiskUtil.py` is tested in
`test/unit/utils_tests/test_disk_util.py`. One exception: the per-distro
`main/patch/*Patching.py` classes differ only in command paths, so they share
the table-driven `test/unit/patch_tests/test_distro_patching.py`.

Test folders end in `_tests` on purpose. On Python 2.7 a test package named
`Utils` or `patch` would shadow the production package of the same name.

`test/unit/test_source_compat.py` holds checks that apply to every file in
`main/`, such as compiling on the running Python.

Other folders:

- `helpers/`: shared test code. Add a fake here only once two or more test
  files need it; otherwise keep it in the test file.
- `manual/`: scripts for manual testing on a VM. They aren't run by CI.

## Writing tests

- Use the standard library `unittest` only. Code must run on Python 2.7 and
  3.8-3.14, so no `unittest.mock`, f-strings, `pathlib` or type hints.
- At module level, add the `VMBackup` folder to `sys.path` so the file can
  run directly and import `test.helpers`.
- Import production modules inside `with linux_only_module_stubs():` so the
  tests also import on Windows.
- Use the real `waagent`. To replace a single attribute (on `waagent` or any
  other module) for one test, use `patch_attr(self, obj, name, value)` from
  `test.helpers.tools`; it restores the original with `addCleanup`.
- Use `Cls.__new__(Cls)` to skip heavy constructors, then set only the
  attributes the code under test uses.
- Use `tempfile.mkdtemp()` with `addCleanup(shutil.rmtree, path)` for file
  I/O.
- Mark tests that need real Linux behavior with
  `@unittest.skipUnless(sys.platform.startswith("linux"), ...)`.
