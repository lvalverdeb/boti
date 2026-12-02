"""
Pickle-security gating for Boti resources.

Provides ``PickleSecurityMixin``, a composable mixin that guards a
resource's pickling behind an explicit opt-in (``config.allow_pickle``) and
gates unpickling behind ``BOTI_ALLOW_TRUSTED_RESOURCE_UNPICKLE`` or
``trusted_unpickle_scope()``.

The gate is an acknowledgement, not a sanitiser: it makes accidental
unpickling fail, so a resource cannot be deserialised in a process that never
meant to accept pickles. It inspects nothing — ``pickle`` runs the payload's
``__reduce__`` before any class-level hook here can see it — so unpickling a
payload from an untrusted source remains arbitrary code execution even with
the gate open. Only enable it where every producer is trusted.
"""

from __future__ import annotations

import contextlib
import logging
import os
import pickle
import threading
import warnings
from typing import Any, ClassVar

from boti.core.models import ResourceConfig

__all__ = ["PickleSecurityMixin"]

# Module-level fallback for staticmethods with no instance logger available.
# Debug level only — this is an expected/best-effort probe.
_module_log = logging.getLogger(__name__)


class PickleSecurityMixin:
    """
    Pickle-security gating for resources.

    Requires ``config.allow_pickle`` to serialize, and requires
    ``BOTI_ALLOW_TRUSTED_RESOURCE_UNPICKLE`` or ``trusted_unpickle_scope()``
    to deserialize. The deserialize gate stops a process from unpickling a
    resource by accident; it does not make a hostile payload safe —
    ``__reduce__`` runs before ``__setstate__`` is reached, so the trust
    decision has to be made about the payload's source, not here.
    """

    _TRUSTED_UNPICKLE_ENV = "BOTI_ALLOW_TRUSTED_RESOURCE_UNPICKLE"
    # Thread-local storage for trusted_unpickle_scope so the scope is
    # confined to the calling thread and does not bleed into sibling threads.
    _thread_local: threading.local = threading.local()
    # Process-wide dedupe for the trusted-unpickle startup warning: worker
    # processes that enable the env var create many resources, and repeating
    # the same SECURITY message on every init drowns out real log content.
    _trusted_unpickle_warning_emitted: ClassVar[bool] = False

    @staticmethod
    def _is_pickleable_state(value: Any) -> bool:
        try:
            pickle.dumps(value)
        except Exception:
            _module_log.debug("pickle.dumps() failed in _is_pickleable_state", exc_info=True)
            return False
        return True

    @classmethod
    @contextlib.contextmanager
    def trusted_unpickle_scope(cls) -> Any:
        """Temporarily enable ManagedResource unpickling for the current thread only.

        Uses thread-local state so that concurrent threads are not affected.
        The process-wide environment variable ``BOTI_ALLOW_TRUSTED_RESOURCE_UNPICKLE``
        remains supported for worker processes that enable it at startup, but
        ``trusted_unpickle_scope`` no longer mutates ``os.environ``.
        """
        previous = getattr(cls._thread_local, "trusted_unpickle", False)
        cls._thread_local.trusted_unpickle = True
        try:
            yield
        finally:
            cls._thread_local.trusted_unpickle = previous

    @classmethod
    def _trusted_unpickle_enabled(cls) -> bool:
        # Thread-local scope takes precedence; fall back to the process-wide env var
        # for worker processes that set it globally at startup.
        if getattr(cls._thread_local, "trusted_unpickle", False):
            return True
        value = os.environ.get(cls._TRUSTED_UNPICKLE_ENV, "")
        return value.lower() in {"1", "true", "yes"}

    def _warn_if_trusted_unpickle_active(self) -> None:
        """Emit a loud warning at resource initialization if the trusted-unpickle env var is set.

        This env var enables ManagedResource deserialization for distributed workflows.
        Accidentally enabling it in a public-facing service would allow RCE via a crafted
        pickle payload.  The warning is emitted once per process: worker processes that
        enable the mode at startup create many resources, and repeating it on every init
        would bury real log content.
        """
        if not self._trusted_unpickle_enabled():
            return
        if PickleSecurityMixin._trusted_unpickle_warning_emitted:
            return
        # Benign race: two concurrent first inits may both warn; that is acceptable.
        PickleSecurityMixin._trusted_unpickle_warning_emitted = True
        msg = (
            f"[SECURITY] {self.__class__.__name__}: "
            f"{self._TRUSTED_UNPICKLE_ENV} is ENABLED on this process. "
            "Trusted-unpickle mode allows ManagedResource deserialization. "
            "Ensure this process is only accessible from trusted internal workers — "
            "never expose it to public or untrusted networks."
        )
        warnings.warn(msg, RuntimeWarning, stacklevel=4)
        if self.logger is not None:  # type: ignore[attr-defined]
            with contextlib.suppress(Exception):
                self.logger.warning(msg)  # type: ignore[attr-defined]

    def __getstate__(self) -> dict[str, Any]:
        """Drop runtime-only state so subclasses remain pickleable.

        Progressively degrades ``state`` (dropping the config logger, then an
        owned filesystem, then the fs factory) checking picklability after
        each step, and returns as soon as one succeeds — falling back to the
        most-degraded state if none do.
        """
        if not self.config.allow_pickle:  # type: ignore[attr-defined]
            raise TypeError(
                f"Pickle serialization is disabled for {self.__class__.__name__}. "
                "Set allow_pickle=True only for trusted distributed workflows."
            )

        state = self._state_without_transient_runtime_attrs()
        for degrade in (
            PickleSecurityMixin._clear_config_logger,
            PickleSecurityMixin._clear_owned_fs,
            PickleSecurityMixin._clear_fs_factory,
        ):
            if self._is_pickleable_state(state):
                return state
            degrade(state)

        return state

    def _state_without_transient_runtime_attrs(self) -> dict[str, Any]:
        try:
            state: dict[str, Any] = self._state_without_runtime()  # type: ignore[attr-defined]
        except AttributeError:
            raise TypeError(
                f"Cannot pickle {self.__class__.__name__}: subclasses using __slots__ "
                "must override __getstate__/__setstate__."
            ) from None
        # The fs init lock is per process and the logger is rebuilt from
        # config by __setstate__; neither travels.
        for attr in ("_fs_init_lock", "logger"):
            state.pop(attr, None)
        return state

    @staticmethod
    def _clear_config_logger(state: dict[str, Any]) -> None:
        config = state.get("config")
        if isinstance(config, ResourceConfig) and config.logger is not None:
            state["config"] = config.model_copy(update={"logger": None})

    @staticmethod
    def _clear_owned_fs(state: dict[str, Any]) -> None:
        if state.get("_owns_fs") or state.get("fs") is not None:
            state["fs"] = None

    @staticmethod
    def _clear_fs_factory(state: dict[str, Any]) -> None:
        if state.get("_fs_factory") is not None:
            state["_fs_factory"] = None
            state["_owns_fs"] = False

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Rebuild transient runtime state after unpickling."""
        config = state.get("config")
        if not isinstance(config, ResourceConfig) or not config.allow_pickle:
            raise pickle.UnpicklingError(
                "ManagedResource pickle payloads must opt into trusted serialization."
            )
        if not self._trusted_unpickle_enabled():
            raise pickle.UnpicklingError(
                "ManagedResource unpickling is disabled by default. "
                f"Set {self._TRUSTED_UNPICKLE_ENV}=1 only in trusted runtimes."
            )

        # Installs the state, rebuilds the LifecycleCore runtime and attaches
        # the leak finalizer; the logger is rebuilt from config below.
        self._restore_state(state)  # type: ignore[attr-defined]
        self._fs_init_lock = threading.Lock()
        try:
            self._configure_logger()  # type: ignore[attr-defined]
            self._restore_runtime_state()
        except Exception:
            # Nothing usable was restored, so there is nothing to report as
            # leaked (same rule as SecureResource.__init__).
            self._detach_finalizer()  # type: ignore[attr-defined]
            raise

    def _restore_runtime_state(self) -> None:
        """Hook for subclasses to rebuild transient runtime dependencies after unpickling."""
        pass
