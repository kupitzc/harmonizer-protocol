# HZP-0004: Per-seat knowledge flags and shared project delta springboards

**Status:** Proposal · non-normative · reference tool in `harmonizer-cockpit` (`seat_flag.py`)
**Targets:** a milestone after Milestone 1 (no change to `v0.1-rfc` schemas or `hzm check` behavior)
**Date:** 2026-12-12

This note defines two lightweight, VCS-friendly handoff artifacts that let heterogeneous AI seats (for example, Gemini, ChatGPT, and Claude) switch in and out of a shared workspace with minimal cold-boot overhead and zero merge conflicts:

1. **Shared project delta springboard (`harmonizer.project_delta.v1`, `PROJECT_DELTA.md`)**: one concise, living baseline of what any LLM seat needs to know about a project (build/test commands, live invariants, recent milestones, verified landmines, and open next steps).
2. **Per-seat knowledge flag (`harmonizer.seat_flag.v1`, `seats/<seat>.json`)**: one small JSON checkpoint per seat recording the exact Git revision (`repo_head`) that seat last synced to, what it just completed, touched Matrix coordinates, open threads, left-untouched paths, and verified checks.

## 1. Problem

When a human lead switches between AI providers on an active project:

- Each incoming seat burns multiple turns re-scanning logs, directory trees, and build scripts to reconstruct basic project knowledge.
- Prose handoff briefs go stale quickly and create Git conflicts when two seats update the same summary file concurrently.
- A seat cannot tell in one step which commits landed *since that specific seat* was last active, or which working paths another seat deliberately left untouched.

## 2. Visibility-safe placement rule (mandatory firewall)

Seat knowledge flags and project deltas contain internal coordination metadata and `MUST` respect the visibility lattice ([SPEC §2](../../SPEC.md#2-visibility-lattice--path-derived-firewall-layer-4)):

- **`private` and `commercial` repositories:** stored inside the repository at `<repo>/.hzm/PROJECT_DELTA.md` and `<repo>/.hzm/seats/<seat>.json` so both local and remote seats can read them on pull.
- **`public` and `local-only` repositories:** `MUST NOT` be written inside the repository tree. Store them under the private workspace Zone at `<zone>/seat_flags/<repo_id>/` instead.
- All flag and delta text `MUST` exclude hardcoded personal user paths, credentials/tokens, local-only personal records, and private owner-voice rules.

## 3. Per-seat knowledge flag (`harmonizer.seat_flag.v1`)

Because each seat writes only its own file (`seats/<seat>.json`), concurrent seats never collide in Git when planting or refreshing flags.

```json
{
  "schema_version": "harmonizer.seat_flag.v1",
  "seat": "neon",
  "repo_id": "npg-project",
  "visibility": "private",
  "placement": "in_repo",
  "updated_utc": "2026-12-12T13:55:00Z",
  "repo_head": "96cd573",
  "branch": "main",
  "knows_up_to": "R29 live, drop-in rows/*.json landed, two-box tally synced",
  "last_action": "Published R28+R29 live and caught up through 96cd573",
  "touched_coords": ["R28", "R29"],
  "open_threads": ["Regenerate EPUB/PDF archives on next full book pass"],
  "left_untouched": ["books/honestly_auditing_modern_society/social_drafts/"],
  "verified_checks": ["build_blog.py --skip-books PASS", "repo_guard.py audit PASS"]
}
```

## 4. Cold-boot pickup flow (`pickup`)

When an incoming seat opens a project, a single read-only `pickup --seat <seat> --repo <repo_id>` call:

1. Resolves the visibility-safe state directory (`<repo>/.hzm/` or `<zone>/seat_flags/<repo_id>/`).
2. Loads the shared `PROJECT_DELTA.md` springboard.
3. Loads every seat's flag (`seats/*.json`).
4. Computes the live Git commit delta (`git log <your_last_head>..HEAD --oneline`) since `<seat>` last planted its flag.
5. Surfaces any active non-expired matrix freezes ([HZP-0003](HZP-0003-matrix-cell-freeze-and-dropin-rows.md)).

When finishing a meaningful work unit, the seat updates its own flag (`plant`) and refreshes `PROJECT_DELTA.md` only when baseline invariants, gotchas, or open next steps materially changed.

## 5. Trust boundary and non-goals

Like `zone-mission-lock.v1` and `matrix_freeze.v1`, seat flags and project deltas are **cooperative orientation records**, not authorization or audit clearance (`release_authorized` remains `false`). Seats `MUST` still verify live Git state and real files before making mutations.
