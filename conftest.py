"""Pytest bootstrap: make the repository root importable.

This lets the suite run both as ``python -m pytest`` and as a bare
``pytest`` entry point, regardless of the caller's ``PYTHONPATH``.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
