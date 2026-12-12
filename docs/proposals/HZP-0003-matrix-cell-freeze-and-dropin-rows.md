# HZP-0003: Matrix cell/row freezes and drop-in row manifests

**Status:** Proposal · non-normative · reference tool in `harmonizer-cockpit` (`matrix_freeze.py`)
**Targets:** a milestone after Milestone 1 (no change to `v0.1-rfc` schemas or `hzm check` behavior)
**Date:** 2026-12-12

This note extends the informative matrix working model ([SPEC §1.0](../../SPEC.md#10-working-model-informative)) and [HZP-0001](HZP-0001-conflict-validity-separated-apply.md) with two lightweight primitives for concurrent multi-seat editing:

1. **Granular matrix freeze leases (`harmonizer.matrix_freeze.v1`)** so seats can lock a single cell (`R29·T1`), a whole row (`R29`), a tier column (`T4`), a new-row slug (`NEW:<slug>`), or a build singleton (`SINGLETON:<name>`) without spinning up a heavyweight mission lock.
2. **Per-row drop-in manifests (`harmonizer.matrix_row.v1`)** so two seats adding new rows concurrently write disjoint files instead of colliding on one central registry script.

## 1. Problem

When two seats improve one shared informational matrix at the same time (for example, one seat drafting a new row while another seat adds a second row or polishes an adjacent tier), two avoidable collisions occur:

- **Coarse file locks miss coordinate semantics and hidden file aliases.** Two matrix coordinates (for example `R3·T2` and `R21·T2`) can point at the same shared source document. Locking only a coordinate string misses the shared file; locking an entire directory blocks parallel edits on disjoint tiers of the same row.
- **Central registry singletons force merge conflicts.** When every new row must edit the same central build script and regenerate the same sequential coordinate table (`R1..RN`), two concurrent new rows always collide in Git even though their content files are 100% disjoint.

## 2. Granular freeze leases (`harmonizer.matrix_freeze.v1`)

A freeze lease is a small, time-bounded, cooperative local JSON record stored under the workspace Zone (e.g., `<zone>/matrix_freezes/leases/<lease_id>.json`) and acquired under an atomic local lockfile (`O_CREAT | O_EXCL` with stale-lock cleanup).

```json
{
  "schema_version": "harmonizer.matrix_freeze.v1",
  "lease_id": "neon__r29-t1",
  "seat": "neon",
  "scopes": ["R29·T1"],
  "resolved_files": ["books/.../posts/example.md"],
  "created_utc": "2026-12-12T11:25:00Z",
  "expires_utc": "2026-12-12T12:25:00Z",
  "git_branch": "main",
  "worktree": null,
  "note": "polish T1 prose"
}
```

### Scope grammar and overlap rules

Accepted scopes (case-insensitive; `.`, `-`, `:`, `/` normalize to `·` for cells):

- `R<n>·T<k>`: single matrix cell.
- `R<n>`: whole row (overlaps `R<n>` and `R<n>·T*`).
- `T<k>`: whole tier column (overlaps `T<k>` and `R*·T<k>`).
- `NEW:<slug>`: reservation for a brand-new drop-in row slug (overlaps only the same `NEW:<slug>`, never a different `NEW:<other>`).
- `SINGLETON:<name>`: short-lived lock for true shared singletons (e.g., `SINGLETON:build_blog`, `SINGLETON:public_site`).
- `FILE:<rel/path>`: safe relative POSIX path (traversal and absolute paths rejected).

Two active leases held by **different seats** report `CONFLICT` (exit `4`, per HZP-0001) whenever:

1. Any requested scope overlaps any held scope (`R<n>` vs `R<n>·T<k>`, `T<k>` vs `R<n>·T<k>`, `R<n>` vs `T<k>`, or exact match), **or**
2. Their resolved underlying source file sets intersect (catching aliased coordinates that map to the same file).

Leases held by the **same seat** renew idempotently.

### Validity windows and auto-expiry

Every lease is evaluated on a half-open interval `[created_utc, expires_utc)` against `--as-of` (default: current UTC time), matching [HZP-0001 §2](HZP-0001-conflict-validity-separated-apply.md#2-validity-windows-and-as_of). Expired leases never block a seat and are pruned automatically, preventing deadlocks after a crashed session.

### Operations

- `freeze`: atomically check conflicts, prune expired leases, and write the lease (exit `0` = acquired, `4` = `CONFLICT`, `1` = invalid input).
- `check`: strictly read-only pre-flight check (exit `0` = clear, `4` = `CONFLICT`).
- `thaw`: release a seat's lease(s) by `--scope` or `--all` (force-thawing another seat requires `--force --reason`).
- `status` / `prune`: inspect active leases with remaining TTL or remove expired leases.

## 3. Drop-in row manifests (`harmonizer.matrix_row.v1`)

To let multiple seats add new rows concurrently without touching the central build script:

- Matrix builders `SHOULD` support auto-discovering per-row JSON manifests from a `rows/` directory (`rows/<slug>.json`) sorted deterministically by `(order, created_utc, filename)`.
- Each manifest declares its row's tier entries (T1–T4), cell labels, provisional/LLM-drafted flags, and feed timestamps.
- Sequential display coordinates (`R1..RN`) and the generated coordinate table (`MATRIX_COORDINATES.md`) remain derived build artifacts regenerated cleanly at build/integration time, not manually edited sources of truth.

## 4. Trust boundary and non-goals

Like `zone-mission-lock.v1`, local freeze leases are **cooperative coordination records** for seats sharing a workstation or Zone mirror—not OS-level mandatory access control. They do not authorize public pushes or releases (`release_authorized` remains `false`).
