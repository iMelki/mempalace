"""One verified identity for a palace directory, captured once and carried everywhere.

A palace path is resolved a single time, when a palace is opened, into a
:class:`PalaceIdentity`: the resolved directory (kept to open it and to name it in messages)
and the directory's file identity, ``(st_dev, st_ino)``. That file identity, not a path
string, is the key of the client map, the freshness map, the handle registry and the lock
name. A path string cannot name a directory: ``normcase`` follows the operating system, not
the volume, so it merges two directories on a case-sensitive Windows directory and splits
one directory on a case-insensitive POSIX volume. Two spellings of one directory (relative
or absolute, a symlink or junction, a case variant on a case-insensitive volume) share one
file identity, and a directory replaced under the same path gets a new one.

The client lookup, a reopen, a close and the write lock all take the identity and call
:meth:`PalaceIdentity.verify`; none of them resolves the caller's path again. A stale
identity refuses, and it can only ever name the entries opened for its own directory.

Limits, stated so they are not mistaken for guarantees:

* A filesystem that reports no inode (``st_ino == 0``: FAT, exFAT, some network mounts)
  cannot prove continuity. Such a palace can be opened and read (its key falls back to the
  resolved path and ``verify`` compares that path), but a writer is refused.
* A directory deleted and recreated may be given the same ``(st_dev, st_ino)`` again by
  the filesystem, which this check cannot tell apart from the original.
* ChromaDB opens a palace by path, so a narrow window remains between the final
  :meth:`PalaceIdentity.verify` and chroma opening its files.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field


class PalaceIdentityError(ValueError):
    """The directory a palace was opened on can no longer be verified, so the caller must refuse."""


def resolve_palace_path(path) -> str:
    """Resolve a palace path (user-expanded, symlinks and junctions followed).

    For opening a directory and for messages. It is not a key: use the identity's ``key``.
    """
    return os.path.realpath(os.path.expanduser(os.fspath(path)))


def lock_digest(key: tuple) -> str:
    """The stable name of a palace write lock, derived from the identity key."""
    return hashlib.sha256(repr(key).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class PalaceIdentity:
    """A palace directory as it was when it was opened."""

    path: str  # resolved directory; opened and shown in messages, never a map key
    stat_result: os.stat_result = field(repr=False, compare=False)

    @property
    def has_file_id(self) -> bool:
        """True when the filesystem reports an inode that identifies this directory."""
        return bool(self.stat_result.st_ino)

    @property
    def file_id(self) -> tuple:
        return (self.stat_result.st_dev, self.stat_result.st_ino)

    @property
    def key(self) -> tuple:
        """What every client map, handle registry and lock is keyed on.

        The ``(st_dev, st_ino)`` of the opened directory. Without an inode there is nothing
        better than the resolved path, tagged so it cannot collide with a file identity.
        """
        return self.file_id if self.has_file_id else ("unverified-path", self.path)

    def require_file_id(self) -> "PalaceIdentity":
        """Refuse a writer on a filesystem that cannot prove which directory this is."""
        if not self.has_file_id:
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} has no stable file identity "
                "(st_ino is 0), so a writer cannot prove it keeps the directory it "
                "opened; this filesystem is read-only for writers."
            )
        return self

    def verify(self, *, for_write: bool = False) -> "PalaceIdentity":
        """Return self when the stored directory is still the one opened, else refuse.

        ``for_write`` also refuses an identity that has no inode to compare.
        """
        if for_write:
            self.require_file_id()
        try:
            now = os.stat(self.path)
        except OSError as exc:
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} can no longer be read "
                f"({type(exc).__name__}); the directory opened earlier cannot be verified."
            ) from exc
        if not stat.S_ISDIR(now.st_mode):
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} is no longer a directory."
            )
        if self.has_file_id:
            if (now.st_dev, now.st_ino) != self.file_id:
                raise PalaceIdentityError(
                    f"palace identity refused: {self.path} is no longer the directory that "
                    "was opened (a symlink or junction was retargeted, or the directory was "
                    "replaced)."
                )
        elif os.path.realpath(self.path) != self.path:
            raise PalaceIdentityError(
                f"palace identity refused: {self.path} no longer resolves to itself."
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
    # The resolved path must still name the directory just stat'ed: resolve it once more
    # (an existing directory now reports its on-disk casing) and stat that.
    settled = os.path.realpath(resolved)
    after = os.stat(settled)
    if not stat.S_ISDIR(after.st_mode) or (
        before.st_ino and (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
    ):
        raise PalaceIdentityError(
            f"palace identity refused: {resolved} changed while it was being opened."
        )
    return PalaceIdentity(path=settled, stat_result=after)


def require_file_ids_under(palace_path) -> None:
    """Refuse, before creating anything, a missing palace whose filesystem reports no inode.

    The directory would be created at the nearest existing ancestor's filesystem, so that
    ancestor is probed: ``st_ino == 0`` there means the new directory could not be
    identified either, and a writer is refused without leaving a directory behind.
    """
    ancestor = resolve_palace_path(palace_path)
    while not os.path.isdir(ancestor):
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            return
        ancestor = parent
    if not os.stat(ancestor).st_ino:
        raise PalaceIdentityError(
            f"palace identity refused: {ancestor} has no stable file identity (st_ino is 0), "
            "so a palace cannot be created and identified under it; this filesystem is "
            "read-only for writers."
        )
