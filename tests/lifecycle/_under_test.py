"""Resolve the ``LifecycleCore`` implementation this suite exercises.

``BOTI_LIFECYCLE_IMPL`` names either an importable module (default
``boti.core.lifecycle``) or a path to a ``lifecycle.py`` file. A file is
loaded on its own, without importing the ``boti`` package, so the suite can run
against a historical revision (the control run), a mutated copy, or on an
interpreter where boti's heavier dependencies do not install.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

IMPL_SPEC = os.environ.get("BOTI_LIFECYCLE_IMPL", "boti.core.lifecycle")
_FILE_MODULE_NAME = "boti_lifecycle_under_test"
_PICKLE_FILE_MODULE_NAME = "boti_lifecycle_pickle_under_test"


def _load_file(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path.resolve())
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # pickle and tracebacks need it registered
    spec.loader.exec_module(module)
    return module


def _load(spec: str) -> ModuleType:
    if spec.endswith(".py") or os.sep in spec:
        return _load_file(Path(spec), _FILE_MODULE_NAME)
    return importlib.import_module(spec)


def _load_pickle_mixin(core: ModuleType) -> type:
    """``PicklableLifecycleCoreMixin`` from next to a file-loaded core, else from boti."""
    if core.__name__ == _FILE_MODULE_NAME:
        sibling = Path(core.__file__ or "").with_name("lifecycle_pickle.py")
        if sibling.exists():
            return _load_file(sibling, _PICKLE_FILE_MODULE_NAME).PicklableLifecycleCoreMixin
    from boti.core.lifecycle_pickle import PicklableLifecycleCoreMixin

    return PicklableLifecycleCoreMixin


lifecycle = _load(IMPL_SPEC)
LifecycleCore = lifecycle.LifecycleCore
# Both the current and the historical module keep their fallback logger here.
MODULE_LOGGER_NAME: str = lifecycle._module_log.name
PicklableLifecycleCoreMixin = _load_pickle_mixin(lifecycle)
IS_FILE_IMPL = lifecycle.__name__ == _FILE_MODULE_NAME
