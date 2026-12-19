"""Offline entry point. Use python3 -I -B run.py ... in automation."""

import hashlib
import sys
from zipimport import zipimporter
from pathlib import Path

if sys.version_info < (3, 10):
    print("QueryTroll requires Python 3.10+", file=sys.stderr)
    sys.exit(3)


ROOT = Path(__file__).resolve().parent
WHEEL = ROOT / "vendor/sqlglot-28.10.1-py3-none-any.whl"
try:
    digest = hashlib.sha256(WHEEL.read_bytes()).hexdigest()
except OSError:
    digest = None
if (
    digest
    != "214aef51fd4ce16407022f81cfc80c173409dab6d0f6ae18c52b43f43b31d4dd"
):
    print("SQL parser integrity check failed. Restore the bundled wheel", file=sys.stderr)
    sys.exit(3)


class _SourceWheel(zipimporter):
    # CPython's default get_filename compiles each module before get_code
    # compiles it again. This pinned wheel contains only Python source.
    def get_filename(self, fullname):
        path = WHEEL.joinpath(*fullname.split("."))
        return str(path / "__init__.py" if self.is_package(fullname) else path.with_suffix(".py"))


# Scope the optimization to the verified bundle, including lazy dialect imports.
for package in ("", "sqlglot", "sqlglot/dialects", "sqlglot/optimizer"):
    location = str(WHEEL / package)
    sys.path_importer_cache[location] = _SourceWheel(location)

sys.path[:0] = [str(WHEEL), str(ROOT)]
from gate.cli import main  # noqa: E402 - load only after the offline bundle is verified

if __name__ == "__main__":
    sys.exit(main())
