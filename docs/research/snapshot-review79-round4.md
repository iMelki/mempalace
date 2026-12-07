# Snapshot review 79 round 4

This repair finishes three defects on the PR #79 head `4c324b7b`. It does not
install a runtime, run a production backup, or change a scheduler or live lease.

## Research before implementation

Original upstream was checked first and not ported:

- [Backup request #1120](https://github.com/MemPalace/mempalace/issues/1120)
- [Backup proposal #448](https://github.com/MemPalace/mempalace/issues/448)
- [Repair retry #2628](https://github.com/MemPalace/mempalace/pull/2628) opens a writable connection. That is a repair design, not copy-only verification.
- [Release v3.10.0](https://github.com/MemPalace/mempalace/releases/tag/v3.10.0)

The timestamp rule follows
[Python datetime.fromisoformat](https://docs.python.org/3/library/datetime.html#datetime.datetime.fromisoformat).
Null and numbers have no string methods, and a naive timestamp cannot be compared
with an aware UTC clock.

`origin/dev` `stage_palace_snapshot(..., verify=False)` records
`sqliteSnapshot` as method, page counts and duration only. It has no
`structure` witness. Comparing that absence with the staged structure labeled a
healthy deferred copy `snapshot SQLite structural check mismatch`. Absence is
the legacy proof path. A present witness that differs still fails closed.
`quick_check` still runs first.

The corruption-gap tests emptied an index leaf. Local CPython 3.13.2 /
SQLite 3.45.3 accepts that leaf in `quick_check`. Hosted CPython 3.13.15
rejects it (`wrong # of entries in index`) in
[Actions run 38326044856](https://github.com/iMelki/mempalace/actions/runs/38326044856).
[SQLite quick_check](https://sqlite.org/pragma.html#pragma_quick_check) skips
the index-content comparison and still checks page structure. The portable
fixture rewrites one table value and puts the original index btree back, so
the entry count and page header stay intact. The full check still reports
`row 1 missing from index`. Upstream had no snapshot fixture to adopt.

## Repairs

| Finding | Repair |
| --- | --- |
| Non-string or naive weekly timestamps crash readback | `parse_timestamp` requires a non-empty timezone-aware string and the existing invalid path catches `ValueError`. A later weekly run replaces the sidecar. A complete sidecar is parsed for `generatedAt` as well as `finishedAt`. `weekly_result` already writes both. |
| Healthy dev deferred manifests become structural errors | Missing `structure` is `legacy-manifest-without-recorded-structure`. A recorded mismatch is still an error. |
| Emptied-leaf gap tests fail on hosted runners | Tests and negative fixtures use the index-content gap. The production integrity gate is unchanged. |
