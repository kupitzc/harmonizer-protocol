# HZP-0002: Source-bounded derivative publishing

**Status:** Informative proposal · not implemented · no change to Milestone 1 schemas or checker semantics  
**Date:** 2026-12-12  
**Related:** [HZP-0001](HZP-0001-conflict-validity-separated-apply.md), separated apply and conflict status.

## Problem

Filling a missing representation of existing work (a summary, expanded explanation, or reference bridge) can be useful without granting authority to invent evidence, erase provenance, or impersonate the source author. Structural validity, a successful build, and human permission to distribute are each weaker claims than faithful derivation and content approval.

## Proposed workflow profile

A task explicitly scoped as derivative-only identifies an immutable source revision or digest, target identity, and permitted transform. It retains the source's claims, numeric values and conditions, uncertainty and caveats. It does not add a factual claim or stronger inference. A contradiction or missing source is surfaced for resolution. New analysis, external research or corrections belong to a separately authorized scope.

Reference entries selected for the derivative are copied literally from the matching source, preserving attribution and link targets. An entry that appears wrong is flagged for a separate repair, not silently rewritten or treated as independently verified. Source-specific output restrictions are inherited, including prohibitions on reproducing certain material verbatim or in quotation. Drafting style must not misrepresent human authorship: plain language is the default for unattended derivation. An explicitly requested voice-matched draft still requires truthful provenance and exact-version approval.

Every derivative carries visible drafting provenance and human-review state near its beginning. Source approval does not automatically attach to the derivative. Release authorization and human endorsement of the content are distinct. Independent review is not supplied by the author of the derivative. Parent mission scope, visibility and write ownership remain binding for child tasks.

## Candidate evidence receipt (illustrative, not a schema)

```json
{
  "mode": "derivative_only",
  "source": [{"artifact_id": "source-a", "revision": "pinned-revision"}],
  "target": {"artifact_id": "summary-a", "revision": "target-revision"},
  "drafter": "agent-seat",
  "human_review": "pending",
  "constraints": {
    "new_claims": false,
    "references": "verbatim_subset",
    "source_restrictions": "inherit",
    "voice": "plain_distinct"
  },
  "evidence": {
    "reference_comparison": "not_checked",
    "numeric_and_claim_review": "not_checked",
    "rendered_provenance": "not_checked",
    "independent_review": "pending"
  }
}
```

A future read-only checker could validate identifiers, required declarations, digest binding, literal reference equality and the presence of an explicitly defined disclosure in a supplied rendered representation. It cannot infer that a paraphrase is entailed by a source, that a citation supports a claim, that a voice is non-imitative, or that a human approved a revision merely because a declaration says so. These require scoped review and suitable evidence; unknown evidence stays unknown. No claim of enforcement, release authorization or proof of human identity follows from this proposal.

## Acceptance cases

- Verbatim reference subset, exact source binding and pending human review: structurally eligible; semantic review still separate.
- Changed numeric result or unsupported claim: derivative review fails; route to a new claim or correction task.
- Added or modified reference entry: literal subset test fails unless a new source revision or authorized citation repair changes the comparison basis.
- Source review carried forward to a new target revision: reject inherited approval.
- Removed visible provenance or inherited restriction: derivative check fails; never infer readiness from build success.
- A separately authorized original work task: use the existing review and publication controls, not the derivative-only constraint.
- Unknown source or conflicting parent ownership: block integration of the affected target without blocking unrelated work.

This is a coordination proposal for future tooling, not a new capability of `hzm check`.
