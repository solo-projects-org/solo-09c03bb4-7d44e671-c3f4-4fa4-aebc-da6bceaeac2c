"""WSGI entry point (also usable as `python wsgi.py` for local runs)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qc import store  # noqa: E402
from qc.app import app  # noqa: E402

store.init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
