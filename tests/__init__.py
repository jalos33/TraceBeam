"""TraceBeam tests. Run from the repo root: python -m unittest discover -t . -s tests

Stdlib unittest only, so the suite adds no dependencies. tracebeam.database
opens its SQLite file at import time, so the data/config dirs are redirected
here, before any test module imports the app: tests never touch the real
database or a user's own config.yaml.
"""

import atexit
import shutil
import tempfile

import platformdirs

TMP_DIR = tempfile.mkdtemp(prefix="tracebeam-tests-")
platformdirs.user_data_dir = lambda *a, **k: TMP_DIR
platformdirs.user_config_dir = lambda *a, **k: TMP_DIR

from tracebeam import database  # noqa: E402

if str(database.DB_PATH.parent) != TMP_DIR:
    raise RuntimeError(f"refusing to run tests against {database.DB_PATH}")


@atexit.register
def _cleanup():
    database.engine.dispose()      # Windows can't delete an open file
    shutil.rmtree(TMP_DIR, ignore_errors=True)
