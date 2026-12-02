"""The interpreter is what the job claims it is.

``BOTI_EXPECT_FREE_THREADED=1`` (set by the free-threaded CI jobs) asserts
that the GIL is really disabled *after* the module under test and its
dependencies were imported: an extension module built without free-threading
support silently re-enables the GIL, which would make such a job test nothing.
"""

from __future__ import annotations

import os
import sys

import _under_test  # noqa: F401 - imports the implementation (and its dependencies)


def test_gil_state_matches_job_expectation() -> None:
    expected = os.environ.get("BOTI_EXPECT_FREE_THREADED")
    gil_enabled = getattr(sys, "_is_gil_enabled", lambda: True)()
    if expected is None:
        return  # no claim made about this interpreter
    if expected == "1":
        assert gil_enabled is False, "job expects a free-threaded interpreter but the GIL is on"
    else:
        assert gil_enabled is True, "job expects the GIL but runs free-threaded"
