# Hierarchical project knowledge and bounded boot

Draft extension to [HZP-0004](HZP-0004-seat-knowledge-flags-and-project-delta.md). Informative adapter contract; not a claim that the checker enforces it.

## Canonical matrix

Maintain one versioned project knowledge graph with three primary axes: KNOW (observations, claims, uncertainty), DO (objectives, tasks, ownership, state), WHY (rationale, assumptions, alternatives and rejection reasons). Authority is a separate scoped record, never inferred from any axis. The publication matrix is a separate audience-filtered projection.

Each topic expands independently through these resolutions:

| Level | KNOW | DO | WHY |
|---|---|---|---|
| L0 | core facts and unknowns | purpose and current objective | governing rationale |
| L1 | relevant findings | next actions, owners, blockers | decision rationale |
| L2 | models and dependencies | architecture and methods | assumptions and tradeoffs |
| L3 | evidence and results | artifacts and tests | derivations and alternatives |
| L4 | knowledge evolution | revision history | superseded and rejected approaches |

Levels are views, not independent truth stores. Every projected claim references canonical record IDs and revisions. Preserve negation, uncertainty, provenance and validity; never promote a summary into independent evidence. A correction invalidates affected projections and downstream dependencies transitively. Missing or stale dependencies are explicit; rebuild or retrieve before relying on them.

## Boot contract

1. Read the smallest control kernel: current authority, privacy, role, task and stop conditions. Resolve project and seat identity and current revision using existing HZP-0004 pickup.
2. Read L0 and task-relevant L1 cells plus the seat checkpoint and changed dependencies. Use a compact generated index of topic IDs, levels, dependencies, source locators, skill IDs and estimated retrieval costs. Do not read a skill or archive merely to discover another locator.
3. Expand only cells needed for the next decision, verification or action. Retrieve L2–L4 by stable IDs and pinned revisions. If required evidence is inaccessible, mark the affected decision blocked or uncertain. Never substitute an old summary.
4. Use Knowledge Mapper only as a private, owner-selected calibration overlay for the current project, seat, model, purpose and run. Never automatically load the complete profile. Use confirmed relevant excerpts to adjust explanation depth, identify trust dependencies and route verification. A seat's checkpoint is not a human proficiency map. No personal map contents in shared indices, flags or project deltas.
5. Reserve context for execution, verification and recovery. Use measured host budgets when available; otherwise use bounded retrieval batches and checkpoint before substantial expansion. Do not assume the host exposes exact remaining tokens or supports context eviction.
6. Work under existing reservation, review and authority rules. Close or plant the existing seat flag on exit.

## Knowledge admission and exit

Inbound dispositions: admit, conditional (with trigger), quarantine, exclude. Outbound dispositions: retain, handoff, defer, discard (redundant/recoverable working copy only), retract (mark superseded or revoked; no destructive deletion implied). Each consequential record carries ID, revision, source locator, epistemic status, validity, scope, dependency IDs and disposition reason. Flags are orientation metadata, not authorization.

Record new observations, decisions, corrections, retractions, unresolved questions, commitments and next action as deltas against an identified baseline. Preserve rejected approaches with their rationale and reconsideration trigger. Unchanged state is referenced, not recopied. Integrator validates provenance, base revision, privacy and dependency closure before updating shared canonical state. Concurrent conflicts remain unresolved until reconciled; no last-writer-wins truth. Follow existing HZP-0004 placement and run-ID rules. No private material in public records.

## Acceptance and migration

Keep existing flags and project delta readable. Introduce the matrix index as an optional adapter view; do not silently reinterpret legacy records or change checker semantics. Begin with one synthetic project. Compare existing boot with hierarchical boot on identical tasks and model settings. Record total input/output tokens where observable, retrieval calls, wall time, decision accuracy, correction retention and unauthorized disclosure. Include cold and warm pickup, divergent revision, stale dependency, revoked knowledge, conflicting claims, rejected approach, missing evidence, privacy scope change and interrupted handoff. Test that a deep correction invalidates both higher summaries and dependent actions; unrelated branches remain unopened. Require zero unauthorized disclosures in fixtures and no regression on critical decisions before recommending default adoption. Report actual measurements, not assumed savings.

This document defines the proposed behavior; runtime implementation, packaging, independent review and release remain separate milestones.
