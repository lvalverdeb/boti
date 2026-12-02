"""pytest plugin: install a control ``lifecycle.py`` as ``boti.core.lifecycle``.

Loaded with ``-p _control_swap`` by ``lifecycle_control_run.py --existing``
before any conftest imports boti, so the existing tests, which import
``boti.core.lifecycle`` directly, run against the known-bad revision.
"""

from __future__ import annotations

import importlib.util
import os
import sys

_path = os.environ["BOTI_LIFECYCLE_CONTROL_FILE"]
_spec = importlib.util.spec_from_file_location("boti.core.lifecycle", _path)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
sys.modules["boti.core.lifecycle"] = _module
_spec.loader.exec_module(_module)
