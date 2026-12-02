"""
Pickle support for classes composed from bare ``LifecycleCore``.

``LifecycleCore`` deliberately defines no ``__getstate__``/``__setstate__``
of its own (the security-gated pair lives in
``boti.core.pickle_security.PickleSecurityMixin``, part of the heavier
``ManagedResource`` composition), so its locks/events/GC finalizer go
straight into ``pickle.dumps()`` and fail. Orchestrator classes that compose
bare ``LifecycleCore`` — no fsspec/pickle ownership of their own, e.g.
``boti_data.gateway.DataGateway``, ``boti_data.helper.DataHelper`` — but
wrap objects that *are* ``ManagedResource``-based already enforce the real
``allow_pickle``/``trusted_unpickle_scope`` security gate on those wrapped
objects. This mixin only applies ``LifecycleCore``'s own
``_state_without_runtime()``/``_restore_state()`` pair so pickling such an
orchestrator (and thus its wrapped, security-gated resources) isn't
short-circuited by an unrelated ``TypeError`` on a bare lock object.
"""

from __future__ import annotations

from typing import Any

__all__ = ["PicklableLifecycleCoreMixin"]


class PicklableLifecycleCoreMixin:
    """Strip/rebuild ``LifecycleCore``'s non-picklable runtime state."""

    def __getstate__(self) -> dict[str, Any]:
        state: dict[str, Any] = self._state_without_runtime()  # type: ignore[attr-defined]
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._restore_state(state)  # type: ignore[attr-defined]
