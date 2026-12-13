# Harmonizer Seat-to-Seat Handoff Checklist

Use this 60-second checklist whenever passing work between **Builder**, **Auditor**, and **Third-Man (Helper / Background)** seats (in **Thorough / Audit-Prep** or **Full Campaign / Multi-Agent** mode; skip in **Fast / Solo** mode).

## Before Editing (Builder / Repairer)
- [ ] Received a recorded grant from the sole coordinator or atomic registry, keyed by repository and normalized relative resource.
- [ ] Recorded grant ID, owner, worktree, baseline and an explicit non-empty resource list before writing. Without a grant, use isolated proposals or read-only review.
- [ ] Created a sibling git worktree (`<repo>__wt_<seat>_<slug>`) if another seat is active in the same repo on a different branch.
- [ ] Confirmed no other seat holds a singleton build/manifest target (`BOARD.md`, lockfile, sitemap, index).

## Before Handing Off (Builder → Auditor)
- [ ] Ran the project's real test suite / linter (no synthetic "looks good" sign-off).
- [ ] Recorded exact commit SHA, files modified, checks run, and any **unchecked** scope.
- [ ] Released the grant through its coordinator and recorded readiness for review.

## Delivery / release transfer (any mode when a seat actually hands off an artifact)

- [ ] Record the objective, revision or release ID, exact versioned filename/path or authorized link, bytes and SHA-256 if available, next owner, and per-item destination identity and authorization.
- [ ] Identify superseded artifacts explicitly. A generic filename, newer date, or previous successful upload cannot establish identity. Receiver verifies the manifest/bytes before acting; mismatches hold the affected item.
- [ ] Record one row per destination: intended source identity, destination identity, receipt or asset ID, fresh destination readback, and disposition. Reopen the actual served surface and check content, not only the editor or upload confirmation. If the service transforms media, check representative playback/content markers and duration, plus returned asset identity when available.
- [ ] Distinguish prepared, transferred, submitted, deployed and verified, blocked, and outcome unknown. An inaccessible readback is not verified. Never repeat a potentially completed non-idempotent action without reconciling its outcome.
- [ ] The sender's verification is not independent clearance. The receiver reports every unresolved item, even if others passed. Keep receipts in the authorized workspace; do not leak credentials or private source material.

## During Review (Auditor / Third-Man)
- [ ] Inspected the actual diff/files in a fresh context before reading any other seat's verdict (blind first read), and recorded exposure. Did not write or repair any work in this revision.
- [ ] Classified findings by severity: **P0** (blocks correctness/safety/claim), **P1** (material weakness needing repair), **P2** (optional polish/style — never blocks closure).
- [ ] Kept any real methodological or scope disagreement explicit for the human lead instead of flattening it.
- [ ] On delta rounds, checked only affected repairs and dependencies; closed the round once P0/P1 findings passed and only wording churn remained.
- [ ] For any public-facing, published, or commercial/selling operation, routed final clearance to the **human lead** (including when all available AI seats already contributed — report authorship and findings honestly instead of deadlocking).
