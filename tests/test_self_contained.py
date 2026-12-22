"""Self-containment guard: the package imports only the standard library, numpy, pandas and itself; no broker, vendor or network library."""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = [d for d in ROOT.iterdir() if d.is_dir() and (d / "__init__.py").exists() and d.name != "tests"]
ALLOWED = {"numpy", "pandas", "tzdata"}
BANNED_WORDS = ("ib_async", "ibapi", "ib_insync", "requests", "websockets", "signalrcore", "datavendor")


def _imports(path):
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            yield from (a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            yield n.module.split(".")[0]


def test_exactly_one_package_is_exported():
    assert len(PACKAGES) == 1, PACKAGES


def test_only_stdlib_numpy_pandas_and_the_package_itself_are_imported():
    own = {p.name for p in PACKAGES} | {"tests"}
    bad = []
    for pkg in PACKAGES:
        for f in pkg.rglob("*.py"):
            bad += [(f.name, m) for m in _imports(f) if m not in sys.stdlib_module_names and m not in own and m not in ALLOWED and m != "__future__"]
    assert not bad, bad


def test_no_banned_library_is_imported_anywhere():
    for pkg in PACKAGES:
        for f in list(pkg.rglob("*.py")) + list((ROOT / "tests").glob("*.py")):
            assert not (set(_imports(f)) & set(BANNED_WORDS)), f
