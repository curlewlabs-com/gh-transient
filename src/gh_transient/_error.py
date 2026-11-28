"""The exception boundary that keeps child output out of rendered failures."""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from gh_transient.diagnostic import Diagnostic, render_diagnostic


class _ChildOutput(NamedTuple):
    stdout: bytes
    stderr: bytes


class GhError(RuntimeError):
    """A failed gh attempt with a log-safe, immutable diagnostic."""

    __slots__ = ("__child_output", "_diagnostic", "_named_secondary_limit")

    def __init__(
        self,
        diagnostic: Diagnostic,
        *,
        _stdout: bytes = b"",
        _stderr: bytes = b"",
        _named_secondary_limit: bool = False,
    ) -> None:
        super().__init__(render_diagnostic(diagnostic))
        self._diagnostic = diagnostic
        self.__child_output = _ChildOutput(_stdout, _stderr)
        self._named_secondary_limit = _named_secondary_limit

    @property
    def diagnostic(self) -> Diagnostic:
        return self._diagnostic

    def unsafe_child_output(self) -> _ChildOutput:
        """Return exact child bytes, including partial output when available.

        They may contain credentials and signed URLs and must not be logged.
        """
        return self.__child_output

    def __reduce__(
        self,
    ) -> tuple[Callable[[Diagnostic, bool], GhError], tuple[Diagnostic, bool]]:
        # Process boundaries need the safe diagnostic and retry metadata.
        # The captured child output belongs to the original exception.
        return (_restore_error, (self.diagnostic, self._named_secondary_limit))


def _restore_error(diagnostic: Diagnostic, named_secondary_limit: bool) -> GhError:
    return GhError(diagnostic, _named_secondary_limit=named_secondary_limit)
