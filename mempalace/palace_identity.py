"""One verified identity for a palace directory, captured once and carried everywhere.

A palace path is resolved a single time, when a palace is opened, into a
:class:`PalaceIdentity`: the resolved directory, the case-folded key used for every cache,
handle registry and lock, and the directory's file identity (``st_dev`` / ``st_ino``).
The client lookup, a reopen and the write lock then all take that identity instead of the
caller's spelling. None of them resolves a path again, and each one calls
:meth:`PalaceIdentity.verify` and refuses when the stored directory is no longer the one
that was opened (a symlink or junction was retargeted, or the directory was replaced).

Platform limit: ``os.path.samestat`` needs a file identity. Where the filesystem reports
none (``st_ino == 0``) verification falls back to "the stored path still resolves to
itself", which still catches a link or junction swapped in place of the directory.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field


class PalaceIdentityError(ValueError):
    """The directory a palace was opened on can no longer be verified, so the caller must refuse."""


def resolve_palace_path(path) -> str:
    """Resolve a palace path (user-expanded, symlinks and junctions followed)."""
    return os.path.realpath(os.path.expanduser(os.fspath(path)))


def palace_key(path) -> str:
    """The single form every palace cache, registry and lock keys on and compares by.

    Resolved, then case-folded with ``normcase`` (a no-op on case-sensitive platforms). A
    directory that does not exist yet still gets the same key for every casing on a
    case-insensitive filesystem, because ``normcase`` folds the part ``realpath`` cannot.
    """
    return os.path.normcase(resolve_palace_path(path))


@dataclass(frozen=True)
class PalaceIdentity:
    """A palace directory as it was when it was opened."""

    path: str  # resolved directory; what is opened and locked
    key: str  # ``normcase(path)``; what caches, handle registries and lock names key on
    stat_result: os.stat_result = field(repr=False, compare=False)

    @property
    def has_file_id(self) -> bool:
        """True when the filesystem reports a file identity that ``samestat`` can compare."""
        return bool(self.stat_result.st_ino)

    def verify(self) -> "PalaceIdentity":
        """Return self when the stored directory is still the one opened, else refuse."""
        try:
            now = os.stat(self.path)
            resolved_now = os.path.realpath(self.path)
        except OSError as exc:
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} can no longer be read "
                f"({type(exc).__name__}); the directory opened earlier cannot be verified."
            ) from exc
        if os.path.normcase(resolved_now) != self.key:
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} no longer resolves to the directory "
                f"that was opened (it now resolves to {resolved_now}); a symlink or junction "
                "was retargeted or the directory was replaced."
            )
        if self.has_file_id and not os.path.samestat(self.stat_result, now):
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} is no longer the same directory it "
                "was when the palace was opened."
            )
        return self


def capture_palace_identity(path, *, create: bool = False) -> PalaceIdentity:
    """Resolve ``path`` once and capture the directory's identity.

    With ``create`` a missing directory is created first, at the resolved path. Raises
    ``FileNotFoundError`` / ``NotADirectoryError`` when there is no directory to capture,
    and :class:`PalaceIdentityError` when the path changed while it was being captured.
    """
    resolved = resolve_palace_path(path)
    if create:
        os.makedirs(resolved, exist_ok=True)
    before = os.stat(resolved)
    if not stat.S_ISDIR(before.st_mode):
        raise NotADirectoryError(resolved)
    # The resolved path must still name the directory just stat'd: resolve it again (an
    # existing directory now reports its on-disk casing) and stat it a second time.
    settled = os.path.realpath(resolved)
    after = os.stat(settled)
    if os.path.normcase(settled) != os.path.normcase(resolved) or (
        before.st_ino and not os.path.samestat(before, after)
    ):
        raise PalaceIdentityError(
            f"palace identity refused: {resolved} changed while it was being opened."
        )
    return PalaceIdentity(path=settled, key=os.path.normcase(settled), stat_result=after)
