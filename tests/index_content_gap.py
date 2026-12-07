"""Portable gap between SQLite quick_check and integrity_check.

Official quick_check text:
https://sqlite.org/pragma.html#pragma_quick_check
quick_check does not verify that index content matches table content.
Emptying an index leaf is a different defect. Hosted CPython 3.13.15 already
rejects that page during quick_check with ``wrong # of entries in index``
(mempalace PR 79, Actions run 38326044856). Rewriting one table value and
restoring the original index btree keeps the entry count and page header.
"""

import sqlite3
from contextlib import closing


def _identifier(name):
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError(f"SQL identifier required, got {name!r}")
    return name


def rewrite_indexed_column(database, *, table, index_name, column, rowid, new_value):
    """Change one indexed column and leave its secondary index btree unchanged."""
    table = _identifier(table)
    column = _identifier(column)
    index_name = _identifier(index_name)
    with closing(sqlite3.connect(database)) as writer:
        row = writer.execute(
            "SELECT tbl_name, rootpage, sql FROM sqlite_schema WHERE type='index' AND name=?",
            (index_name,),
        ).fetchone()
        if row is None:
            raise ValueError(f"index not found: {index_name}")
        tbl_name, rootpage, sql = row
        writer.execute("PRAGMA writable_schema=ON")
        deleted = writer.execute(
            "DELETE FROM sqlite_schema WHERE type='index' AND name=?",
            (index_name,),
        ).rowcount
        if deleted != 1:
            raise ValueError("index schema row was not removed")
        writer.commit()
    with closing(sqlite3.connect(database)) as writer:
        changed = writer.execute(
            f"UPDATE {table} SET {column}=? WHERE rowid=?",
            (new_value, rowid),
        ).rowcount
        if changed != 1:
            raise ValueError("indexed row was not rewritten")
        writer.commit()
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA writable_schema=ON")
        writer.execute(
            "INSERT INTO sqlite_schema(type, name, tbl_name, rootpage, sql) VALUES (?, ?, ?, ?, ?)",
            ("index", index_name, tbl_name, rootpage, sql),
        )
        writer.execute("PRAGMA writable_schema=RESET")
        writer.commit()
