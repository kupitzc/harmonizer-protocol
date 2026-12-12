# HZP-0001: Conflict status, validity windows and separated apply

**Status:** Proposal · non-normative · not implemented
**Targets:** a milestone after Milestone 1 (no change to `v0.1-rfc` schemas or `hzm check` behavior)
**Date:** 2026-12-11

This note proposes three additions. None of them changes what Milestone 1 accepts or rejects today.

1. A **CONFLICT** result for documents that make incompatible claims, kept separate from FAIL.
2. **Validity windows** on claims that can expire, evaluated against an explicit `as_of` date.
3. A **change proposal** record that separates writing a change, reviewing it and applying it.

## Prior art and credit

The CONFLICT status and half-open validity windows follow the design of the Titanos store in [Resileos-QAI](https://github.com/jackyreaps/Resileos-QAI) (Apache-2.0), README sections "Titanos" and "Temporal overlay". Its `SeparatedCycle` hands the writer a capture shim in place of the real write function, and that is the model for proposal 3. This note adopts the ideas, not the code.

Related standards practice: validity periods resemble `notBefore`/`notAfter` in X.509 and `validFrom`/`validUntil` in the [W3C Verifiable Credentials data model 2.0](https://www.w3.org/TR/vc-data-model-2.0/). Separated apply resembles protected-branch review in Git hosting, with the difference that the record is checkable offline.

## 1. CONFLICT is not FAIL

### Problem

Today `hzm check` reports colliding mission IDs or path ownership among supplied locks as an error: `HZM.LOCK conflicting mission ID or path ownership`, which gives FAIL with exit 1. FAIL currently mixes two different situations:

- **A rule was broken.** One document is wrong on its own, for example a private source routed to a public target.
- **Two documents disagree.** Each may be valid alone, but they cannot both be true. Examples are two locks claiming the same file, two review records giving different dispositions for the same revision, or two knowledge-graph documents assigning different tiers to the same node ID.

The fix for a broken rule is to edit the document. The fix for a disagreement is to decide which source wins, and that decision belongs to a person or a declared precedence rule, not the checker. Reporting both as FAIL hides which kind of work is needed.

### Proposal

Add a fourth status:

| Status | Exit | Meaning |
|---|---|---|
| PASS | 0 | No violation in the requested checks. |
| FAIL | 1 | Invalid input or a broken rule within a document. |
| UNKNOWN | 3 | Required evidence is incomplete. |
| **CONFLICT** | **4** (proposed) | Two or more supplied documents make incompatible claims about the same key. |

Rules:

- CONFLICT, like UNKNOWN, **never satisfies `.ok`**.
- When both a FAIL and a CONFLICT are present, FAIL wins: fix broken documents before resolving disagreements.
- The checker **never picks a winner**. The report names each conflicting key and the supplied documents that disagree (by input position or schema-declared ID only, consistent with the zero-echo rule), and returns no merged value.
- A relation explicitly declared multi-valued (for example a list of contributors) is not a conflict when two documents add different members.

### Candidate keys

| Document type | Conflict key | Conflicting claim |
|---|---|---|
| Zone mission lock | normalized `owned_files` path | two active missions own the same path |
| Zone mission lock | `mission_id` (case-folded) | two locks, different `status` or `owner_seat` |
| Review record | (`mission_id`, `target_revision`) | different `disposition` |
| Knowledge graph | node `id` | different `tier` or `confirmation.status` in overlapping validity (see §2) |
| Entitlement receipt | (`package`, `subject`) | overlapping validity, different grant |

### Compatibility

Exit 4 is new. Automation that treats any non-zero exit as failure keeps working. Automation that branches on exit 1 specifically would see conflicts move from 1 to 4, so this needs a version note like the 0.1.0a5 compatibility change.

## 2. Validity windows and `as_of`

### Problem

Some claims are true for a period: a proficiency tier before a skill goes rusty, a taken-on-trust component before someone verifies it, a lock while a mission is active, an entitlement until it expires. The schemas express this unevenly today. Entitlement receipts have `issued_utc`/`expires_utc`, and `strong_rusty` nodes have a single `cutoff_date`. A document cannot record that a claim held between two dates, and a check cannot ask what held on a given date.

### Proposal

An optional pair on claims that can expire:

```json
"validity": { "valid_from": "2024-01-01", "valid_to": "2026-06-01" }
```

- The interval is **half-open**: `[valid_from, valid_to)`.
- `null` `valid_from` means unbounded at the start. `null` `valid_to` means still in force.
- Omitting `validity` means `(null, null)`, so existing documents keep their meaning.
- `valid_from` must be earlier than `valid_to` when both are present.

Checks accept `--as-of`:

- omitted: today's date, in UTC
- an ISO 8601 date: only claims valid on that date count
- `all`: validity is ignored and every claim counts (for audits and history)

Two claims for the same key conflict (§1) **only when both windows contain `as_of`** and the values differ. Back-to-back windows, such as `[2024-01-01, 2025-01-01)` and `[2025-01-01, null)`, never conflict, because the half-open rule keeps the boundary day in exactly one window.

### Mapping existing fields

| Existing field | As a window | Proposal |
|---|---|---|
| `expires_utc` (entitlement receipt) | `[issued_utc, expires_utc)` | Keep the field. Define it as equivalent and reject documents that set both forms differently. |
| `cutoff_date` (`strong_rusty` node) | the earlier tier ends at `cutoff_date` | Leave as is. A later schema version may express tier history as several windowed nodes. |

## 3. Separated apply

### Problem

Section 6.2 already requires a review record and human final clearance before a mission is `ready_for_human` or `closed`. It doesn't cover changes to shared documents themselves: the workspace manifest, a knowledge-graph profile or a skill-source list. The seat that drafts such a change can usually also write it, so the review is a convention, not a structural step.

### Proposal

A `harmonizer.change_proposal.v1` record:

```json
{
  "schema_version": "harmonizer.change_proposal.v1",
  "proposal_id": "WORKSPACE__ADD-TARGET__R01",
  "target_document": "workspace-manifest.json",
  "target_sha256": "<64 lowercase hex of the current document>",
  "proposed_by": "builder-seat",
  "patch": { "format": "json-patch", "operations": [] },
  "reviews": [
    { "seat": "auditor-seat", "verdict": "approve", "reviewed_sha256": "<same>" }
  ],
  "apply": { "required_reviews": 1, "human_clearance_required": true, "applied_by": null, "applied_utc": null }
}
```

Checkable rules:

- `proposed_by` must not appear among approving reviewers. A writer cannot approve its own change.
- Every review must name the same `target_sha256` that the patch was written against. A stale review does not count.
- `apply.applied_by` may be set only when the approving reviews meet `required_reviews` and, if `human_clearance_required` is true, a cleared human record is present.
- A missing or `need_more` review is not approval.
- The patch uses [RFC 6902 JSON Patch](https://www.rfc-editor.org/rfc/rfc6902). After applying it, the result must still pass `hzm check`; otherwise the proposal is FAIL even if every reviewer approved.

As in §6.2, this is a **cooperative audit record** in `v0.1`. It does not stop a process running under the same OS user from writing the file directly. What it adds is evidence: a document that changed without a matching applied proposal can be flagged.

## Out of scope

- Resolving conflicts automatically, or any "last writer wins" rule.
- A live store, query language or SPARQL-style `AS OF`. These are document checks only.
- Showing that two models reached a claim independently. The README already excludes this. One rotation-based way to measure cross-model agreement, the closed-form Procrustes alignment in Hazy Research's "Plato's Key" (Stanford, November 2026), is noted here for future research only and is not part of this proposal.

## Fixtures to add if accepted

| Fixture | Expected |
|---|---|
| two locks, same path, both active | CONFLICT, exit 4 |
| two locks, same path, back-to-back windows | PASS |
| one invalid lock plus one conflicting pair | FAIL (FAIL wins) |
| two knowledge graphs, same node, different tier, overlapping windows, `--as-of` inside the overlap | CONFLICT |
| same pair, `--as-of` outside the overlap | PASS |
| `valid_from` later than `valid_to` | FAIL |
| change proposal approved only by its author | FAIL |
| review against a stale `target_sha256` | FAIL |
| approved proposal whose patched result fails `hzm check` | FAIL |

## Open questions

1. Should CONFLICT get its own exit code (4) or reuse 3 with a different status string? A separate code is clearer for automation, but it is one more value for callers to handle.
2. Should `--as-of` default to today, or require an explicit value whenever a document contains validity windows? Defaulting to today matches how people read "is this valid"; requiring it makes reruns on another day reproducible.
3. Is JSON Patch the right patch format, or should proposals carry the full replacement document plus its hash?
