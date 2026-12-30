"""Pytest session isolation: prevent any import from touching live data/pipeline.db."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_TMP_ROOT = tempfile.mkdtemp(prefix="kadro_pytest_")
os.environ["KADRO_DB_PATH"] = str(Path(_TMP_ROOT) / "test_default.db")


@atexit.register
def _cleanup_pytest_tmp() -> None:
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)
