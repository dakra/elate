"""Exception types for elate."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any


class ElateError(Exception):
    """Base class for all elate errors."""


class SessionNotFound(ElateError):
    pass


class SessionExists(ElateError):
    pass


class SessionDead(ElateError):
    pass


class TransportError(ElateError):
    """emacsclient / tmux invocation failed at the transport level."""


class ClientMissing(TransportError):
    """The emacsclient program is gone: nothing can reach the session."""


class EvalTimeout(ElateError):
    """The emacsclient subprocess hit its hard timeout (Emacs busy/blocked).

    Carries an optional ``sample`` -- a best-effort thread backtrace of the
    wedged Emacs captured by ``eval --on-timeout sample`` (see
    :mod:`elate.diagnostics`); ``None`` unless that was requested.
    """

    def __init__(self, message: str,
                 sample: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.sample = sample


class RpcError(ElateError):
    """The agent reported an elisp-level error."""

    def __init__(self, message: str, backtrace: str | None = None) -> None:
        super().__init__(message)
        self.backtrace = backtrace


class WaitTimeout(ElateError):
    """A wait command timed out. Carries a state dump for diagnosis."""

    def __init__(self, message: str, state: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.state = state or {}


class ScreenshotError(ElateError):
    """A GUI capture failed. Carries a machine-readable reason code.

    `reason` is one of "permission", "locked", "display_asleep", or
    "window_gone", so a caller can tell a missing Screen Recording grant
    apart from a locked/asleep Mac (which look identical to screencapture)
    without parsing the message.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class UsageError(ElateError):
    """A usage mistake (wrong context or arguments). Maps to CLI exit 2."""


class NotRunnable(ElateError):
    """A scenario or start rejected before any Emacs was launched for it.

    Maps to CLI exit 2, with the usual JSON error on stdout.
    """


@contextlib.contextmanager
def rejecting() -> Iterator[None]:
    """Raise the ElateErrors of the body (or decorated function) as
    NotRunnable."""
    try:
        yield
    except NotRunnable:
        raise
    except ElateError as exc:
        raise NotRunnable(str(exc)) from exc
