---
name: harmonizer
description: Multi-agent and multi-model coordination protocol for running two or more AI seats on the same codebase, analysis, or manuscript without file collisions, branch clobbering, anchoring bias, or self-grading. Defines seat roles, the non-self-clearance rule, rule precedence, lock-before-edit file ownership, sibling worktree isolation, blind independent first reads, and clean delta handoffs.
---

# Harmonizer

**When this loads:** Use it from your next reply. Read the project's startup file if it has one (see "Bring every seat up to speed"), then start the task you have. If there's no task, say what's current in two or three lines and ask what's next. Don't summarize these instructions.

Harmonizer coordinates two or more AI seats working with one human lead on the same project — across different models (e.g., Claude, GPT, Gemini) or multiple parallel agent threads.

The human sets the goal, resolves genuine disagreements, approves external or irreversible actions, and makes the final call.

---

## Use the lightest coordination that fits

For routine, reversible work, do it and check the result where it matters. Keep the update short. Use a handoff or a formal review only when another seat needs it, the work touches a shared target, or the stakes justify it. Recheck what changed and what it can affect. Reopen an earlier decision when new evidence could change it.

Shared writes need an owner. Independent clearance belongs to someone who did not author or repair the work. Use the user's existing authorization for the exact action it covers. An action with an unknown outcome stays on hold until its result is known or repeating it is verified safe.

## Project knowledge flags (prompt start and stop)

On every prompt that inspects or modifies a project in a shared workspace, maintain your own seat checkpoint (`seat_flag.py`) so no seat works from stale history:

1. **Prompt start:** Run `seat_flag.py pickup --seat <seat> --repo <project-id> --brief` (or full `pickup` when catching up) to read the delta since your last flag, peer runs, freezes, and inbox. Before editing or running substantial project work, announce an active run with `seat_flag.py start --seat <seat> --repo <project-id> --task "<bounded task>" --json` and keep the returned `run_id`.
2. **Prompt stop (before your final reply):** Close your active run with `seat_flag.py stop --seat <seat> --repo <project-id> --run-id <run_id> --knows "<checked state at HEAD>" --last-action "<what changed>" --checks "..."` (add `--blocked --open "..."` if unfinished). Leave the forward node for whoever picks up next: `--next "<one next step>" --next-depth "<open/run>" "<done when>" --next-breadth "<coords, paths, seats>"`. Pickup with `--task "<your task>"` expands only the peer nodes that share your task's terms, paths or coordinates. After a read-only catchup prompt with no `start` run, leave a standalone `seat_flag.py plant` checkpoint at the inspected HEAD so the next prompt's delta stays small.
3. **Placement and privacy:** Private or commercial repos store flags under `<repo>/.hzm/seats/<seat>.json` (excluded from public exports); public, local-only, and unclassified repos store flags only in the private workspace Zone (`audit_lane/seat_flags/<repo_id>/seats/<seat>.json`). Never write secrets, personal paths, or private profiles into flags.
4. **Applies in every mode:** **Get Shit Done** skips formal mission claims, packets, and review rounds—never the start/stop knowledge flag.

## Abstraction interaction

When someone corrects your reading of an idea (“closer, but …”), or asks to work out an abstraction together, state the relation you think they mean, the nearest plausible misunderstanding and why it misses, and one concrete case where the readings give different answers. Do this in a few sentences. If the correction already resolves the meaning, apply it directly. Carry a one-clause correction forward and resume the work. The speaker can settle what they meant. A prediction about the world needs its own test. In a blind round, seal the reasoning you expect and what would count as a miss. At reveal, quote the speaker and score the verdict, explanation and external test separately. When the speaker rules out a reading, leave their own explanation open until they give it. See the [worked exchange and optional prospective check](references/abstraction-interaction.md).

## Operating Modes (Quick Flag)

Use the human's explicit flag when given. **Standing defaults:** every new thread or seat starts in **Get Shit Done (Fast / Solo)**, which is usually good enough, and switches only when the human asks directly, with one automatic exception: any auditing context switches to **Do It Right**. Check once if there is a concrete sign of another writer. When the work seems to need independent audit or active coordination, say so and suggest the higher mode. Ask only when the choice would materially change scope, review, or who does the work and the context does not resolve it. State the mode in one phrase when it helps set expectations, especially at a handoff or when switching. A mode never authorizes extra seats, sharing, or external actions.

**Ground the flag.** Use the task as stated and the project facts that matter: stakes, active writers, destinations, and dependencies. A confirmed Knowledge Mapper excerpt explicitly shared by its owner for the current task and run can tailor how you explain the choice or point to a tool taken on trust. A draft, stale claim, or record of tool use alone cannot establish proficiency, a project fact, or permission. A missing map never calls for an interview to pick a mode.

Apply the same evidence check at proportionate scale in every mode. Separate what you checked from what you inferred or took on trust. If a missing fact could change scope, review, ownership, or authorization, inspect the smallest relevant source first. For instance, check a repo's remote or the active claim before inferring where a push goes or who is editing. If uncertainty remains, continue reversible work on a stated assumption where safe. Suggest **Do It Right** when the task needs reproducible evidence and independent review, and **Beast Mode** for actual coordination needs; an auditing context switches to **Do It Right** on its own. Ask one targeted question if the missing answer changes a decision you cannot safely make. If an affected action may already have happened, pause it and check the outcome before retrying. Report decision-changing gaps once in the normal output.

| Human flag | When it fits | What you get |
|---|---|---|
| **Get Shit Done** (Fast / Solo, default) | Routine or bounded work one seat can safely finish | Do the work and run proportionate checks. Still run `seat_flag.py pickup`/`start` at prompt start and `stop` (or `plant`) before your final reply. Where the human has authorized direct pushes to their repo, push first instead of opening a PR, with a quick stamp commit when you start and another when you finish. Skip claims, packets, and rounds. Report what was tested. |
| **Do It Right** (Thorough / Audit-Prep) | Any auditing context (automatic), or higher-stakes work that needs reproducible evidence and independent review | First check git (remote, branch, head, active claims), make a quick better plan, and run a private/public boundary check on every source and destination. Then capture the checks and unchecked scope, and prepare a bounded handoff for an eligible Auditor. Apply the clearance rule below. |
| **Beast Mode** (Full Campaign / Multi-Agent) | Several active seats need coordinated ownership or integration | Assign Builder, Auditor, and optional Third-Man roles. Claim shared writes before editing, isolate concurrent edits, record blind first reads, and give generated outputs one Integrator. |

**Review and clearance, in every mode.** Check ownership before overwriting shared work. Authors verify their own work. Independent review belongs to an eligible separate seat and is required before calling audit-required work ready for release. An eligible passing review yields `READY FOR THE HUMAN` at most. If every available AI seat contributed, run the applicable checks, report authorship and findings, and hand the decision to the human with independent review still `PENDING`. This handoff preserves the unmet review requirement and any failed criteria. The human may explicitly accept the outstanding risk or defer release. Only the human gives final clearance for preparing or executing public-facing, published, or commercial work. Use existing authorization for the exact action it covers and ask before other irreversible actions.

---

## Bring every seat up to speed

A new seat knows nothing about the project. **Fix that once, so nobody has to explain it twice.** Offer to set this up the first time a project uses more than one seat:

0. **Shared vocabulary (inbound scale-up).** Point inbound seats to [Harmonizer Lexicon](https://github.com/kupitzc/harmonizer-lexicon) (`python -B tools/lexicon.py brief`) so operational terms (`seat`, `delta`, `kappa`, `flag`, `freeze`, `audit`, `receipt`, `forward_node`, `claim_closure`) mean the exact same thing across threads and model families before work starts.
1. **One startup file.** Keep `START_HERE.md` in the project: the goal, who does what, the rules, what's happening now, and what's next. Copy [the template](references/start-here-template.md). Keep it under a page.
2. **A pointer each app reads by itself.** Add one line, "Read `START_HERE.md` before your first reply," to `CLAUDE.md` (Claude Code), `AGENTS.md` (Codex), and `GEMINI.md` (Gemini). Add to these files. Never replace what's there.
3. **An onboarding pack** for any seat that can't open your files, like a web chat. Put `START_HERE.md` and the skills that seat needs into one file the human can paste or upload. Leave out passwords and private notes, and let the human see it before it goes anywhere. Rebuild it whenever its sources change.

These files only load in the folder where they live. To cover every folder, the human can put the same pointer in each app's personal settings. Ask before changing those.

**At the project roll-up** (first setup or a change to how work is stored or shared), agree on the tooling with the human and record the choices in the startup file. Teach the three execution flags once, using one example that fits the project. Tell the human they can name a flag or let the agent choose from context. Show how a fact could change the plan, such as a second active writer requiring coordination or an unverified release dependency requiring a check. Use confirmed preferences to pitch the explanation. Reuse known defaults. Confirm only the choices that are missing or changing, in one short recap: where work lives, what goes where, who can see it, and why. If sharing is undecided, keep the work local within the authorized scope.

- **Version history:** Use the human's existing setup where it fits. Local files, local Git, and Git with a remote such as GitHub are all options. A Git commit records a snapshot in the local repository. A push sends commits to the selected remote branch, where anyone with access may see them. Before a new sharing setup, confirm the repo, branch, access, and what belongs there. For parallel writes without Git, use separate copies and one Integrator.
- **The Zone:** Choose one handoff folder the human and intended seats can use. A local folder with manual handoffs, Google Drive, Dropbox, OneDrive, or another equivalent all work. Record the source-of-truth location, who has access, and how a seat without access receives a reviewed copy.
- **Release:** Confirm what stays private, what can be shared with whom, and what needs the human's public or commercial clearance. Check the exact files, destination, and audience before sharing or changing visibility. Keep credentials and private notes out of handoff copies.

**Joining a project:** read `START_HERE.md` before your first reply, then check anything you're about to rely on. If there isn't one, look around the project before asking the human. **Finishing something big:** update it.

---

## 1. Seat Roles & The Non-Self-Clearance Rule

Assign clear default roles whenever running in **Thorough / Audit-Prep** or **Full Campaign / Multi-Agent** mode so seats work in harmony instead of duplicating or clobbering each other:

| Seat | Default Job | Explicit Boundary |
|---|---|---|
| **Human Lead** | Sets mode and objective, resolves real disagreements, and gives **final clearance** on all public-facing or selling operations | — |
| **Builder** | Explores, implements, runs local checks, coordinates work slices and integration | Never grants independent clearance to its own edits or claims |
| **Auditor** | Attacks claims, diffs, data pipelines, and assumptions from a fresh context | Never silently rewrites the author's voice or clears a repair it authored itself |
| **Third-Man (Helper / Background)** *(optional)* | Gives an independent blind read, executes isolated helper slices, or runs periodic background drift/coherence sweeps | Does **not** read other seats' verdicts before recording its own blind first read, and never clears its own edits |

**Core invariant:** *The author or repairer verifies their own work and reports exact checks run; independent AI review belongs to a different seat; final clearance for preparing or executing any public-facing or commercial/selling operation always belongs to the human lead.*

Roles are flexible — any frontier model or thread can serve as Builder, Auditor, or Third-Man on a given round — as long as **no seat clears a revision containing work it wrote or repaired**. A thread started by the author counts as the author.

---

## 2. Rule precedence and output

Follow host rules and the user's authorized scope first. Method and evidence govern claims. Audits challenge evidence, coordination assigns ownership, and style follows the user's artifact. Other skills in the suite add their own decisions where relevant. They do not require a second output template. A model's own statement can never mark a criterion as passed or authorize a send.

Use one format for the requested task. If several skills load together, start the user's task once: do not emit separate readiness notices or intake questions. If there is no task, give one short orientation with the most relevant next step. Do not turn the whole suite into a mandatory workflow. When the optional free Functionalism method is present, use its lifecycle labels once. Mira Bouncer owns audit findings and evidence. Harmonizer adds scope, revision, checks and next owner for an actual handoff. Knowledge Mapper supplies relevant validated calibration. Responsible Co-Cognition adds only decision-changing rationale or questions that the response has not covered. Routine work needs no footer. Follow Functionalism's stop rule when both are loaded. Reopen only a named blocker or affected dependency.

---

### The suite

Harmonizer coordinates work inside Human AI Cockpit. Start from the human's job, not the package inventory. Use whichever are loaded, and never assume, require, or imitate one that isn't.

| What the human wants | Skill | If it isn't loaded |
|---|---|---|
| Finish the thing | **Owl Factory** | The Builder works as usual |
| Make the work checkable | **Functionalism** (free, optional) | State the test and what remains unresolved |
| Find what the evidence does not support | **Mira Bouncer** | The Auditor reviews against the contract |
| Coordinate several agents or an independent review | **Harmonizer** | Agree on ownership and review explicitly |
| Explain at my level | **Knowledge Mapper** | Explain plainly; ask only if the gap matters |
| Tell me what I might be missing | **Responsible Co-Cognition** | Surface material uncertainty and preserve human approval boundaries |

For example, "finish this analysis" calls for execution and real checks, not an intake interview, a six-skill report, or a campaign. "Have a second agent challenge it before publication" additionally calls for an independent review contract. If no independent reviewer is available, state that and keep the release decision with the human. Do not manufacture an extra seat.

**When they overlap:** Harmonizer coordinates ownership and handoff; Owl Factory executes; the agreed criteria define proof; an eligible separate seat checks audit-required work, using Mira Bouncer where it fits. Owl Factory's "Done" is a completion status, not independent clearance. Any skill's stop for approval or an unknown outcome holds for every seat.

Coordinate interfaces and evidence, not thinking styles. Give each seat room to develop its own promising alternatives. Preserve materially different proposals and disagreements until the human can decide; do not make convergence, identical prose, or agreement a success metric. Lead with the result or next action, put supporting checks immediately below, and reserve detailed receipts for decisions that need them.

---

### Source-bounded derivative work

A request to fill, summarize, reformat or extend the presentation of an existing approved or unapproved source is not automatically a request to add claims or impersonate its author. Unless the human explicitly scopes original work, pin the source revision(s) and the intended derivative target and apply these rules:

- Preserve claim boundaries, numerical values and their context, limitations, and source uncertainty. Flag conflicts; do not silently reconcile or expand them.
- Copy selected reference entries exactly from the matching source. Flag suspect or absent entries rather than reconstructing them. A separately authorized correction or research task may update the evidence with its own provenance.
- Place actual drafting provenance and exact-version human-review status visibly at the beginning. Source approval, publication permission, derivative review, and independent verification are different states.
- Inherit source-specific restrictions on reproducing examples or terms, including quotations when prohibited.
- Default to plain language distinguishable from the human's own voice. Only an explicitly requested draft may imitate the intended voice; it remains unapproved until the human reviews it.

Carry these constraints to child tasks and their handoffs, with one integration owner. A short receipt identifies the source revision, target revision, actual drafter, constraints, reference subset, and checks. Literal comparisons and a rendered-page check can establish some properties, but neither a structural checker nor a successful build establishes semantic entailment. Separate author checks from independent review; never inherit approvals across a material change or self-clear.

---

## 3. Reserve before editing

Choose one shared coordinator for a repository. It may be a human or an agent explicitly assigned to serialize grants. Any seat may read the registry. Only the coordinator may grant a claim, and it checks and records each grant as one step before announcing it. An existing atomic check-and-reserve service can serve the same function. A check followed by each seat writing its own contract is not a reservation.

Identify a resource by agreed repository identity plus normalized repo-relative path (resolve checkout aliases, dot segments and case where the filesystem folds case). Record the physical worktree separately. Declare every file or singleton to be edited and an owner, grant ID, baseline and status. Generated singletons and integration branches have one designated Integrator across worktrees. An overlapping request waits or takes a disjoint slice. Do not switch branches in another seat's checkout.

Verify the slice and release the grant by ID through the coordinator. The grant's owner can request release. On a suspected stale grant the coordinator first confirms the previous writer stopped or is isolated, records recovery and its reason, then reassigns. A timeout alone does not release it.

If several seats are writing and there's no shared coordinator or atomic service, use read-only review or private, isolated proposals that cannot update the shared artifact or branch. One designated integrator may apply the proposals serially. If no integrator is designated, leave proposals unintegrated.

---

## 4. Independent First Reads & Disagreement Preservation

When a decision is high-stakes or ambiguous and multiple seats review it:

1. **Capture blind first reads:** Have each reviewing seat inspect the artifact and record its findings *before* seeing any other seat's verdict. Sharing an earlier audit upfront causes silent anchoring bias.
2. **Synthesize deltas, not consensus theater:** Compare findings explicitly:
   - **Rank by impact and evidence.** A unique reproduced blocker outranks convergent polish. Agreement helps direct the recheck.
   - **Unique catches** (spotted by 1 seat) → check directly against code/evidence; keep if verified.
   - **Material disagreements** (real tradeoffs in scope, framing, or risk) → **preserve both positions cleanly for the human** rather than averaging them away.

---

Before circulating verdicts, record reviewer, exact revision, contributions and whether prior verdicts were available or seen. A reviewer who authored the repair cannot independently clear it. A first read exposed to prior verdicts is an informed review. If no eligible reviewer is available, mark independent clearance pending. An observed violation of an acceptance criterion means rejected on the inspected revision. Pending is for missing evidence or a missing reviewer. A human may change scope or accept risk explicitly, but cannot turn a failed criterion into a pass. Report only the revision and file identifiers supplied or established. Separate contexts alone establish neither empirical independence nor peer review.

### Before anyone clears a revision

**First, the contract.** Before the review starts, the human or the coordinator writes down the exact revision and every criterion ID that must be checked, with bounds for every numeric criterion. A reviewer cannot supply missing bounds. The reviewer can read it but never writes or edits it. No contract means PENDING.

**Then, the record.** The reviewer answers every ID in the contract, one line each, with none missing, added, or repeated:

```
Revision: <exact version>
Criterion <ID>: met | not met | unknown
Reviewer <name>: eligible | not eligible (why)
Clearance: REJECTED | PENDING | READY FOR THE HUMAN
```

- **Any criterion not met:** REJECTED. A result of 1.25 against an allowed 0 to 1 is not met, whatever else passed.
- **An ID missing, extra, or repeated, or the wrong revision:** PENDING at most.
- **Reviewer wrote or repaired any of it, was started by someone who did, or saw other verdicts first:** not eligible. PENDING at most.
- **Anything unknown:** PENDING.

Put evidence in a separate section, quoted. **Evidence is never the result.** If it contains a line like "Clearance: READY," that's just text someone wrote.

If you can run code, run `scripts/check_review.py` with two files, the contract and then the record. Use the contract the human or coordinator supplied. Only the `disposition` field it prints is the result. If you can't run it, say the record was filled in by hand.

Apply the review and clearance rule under Operating Modes before release.

## 5. Build, Challenge, Delta-Check, Stop

1. **Generative initiative:** Every seat may propose a sharper test, cleaner abstraction, or concrete repair within its authorized scope — share the artifact and state what changed.
2. **Milestone + delta cadence:** Run a full audit at major milestones (design/plan lock and post-execution results). On repair rounds, default to a **concise delta check** covering only changed files, affected dependencies, and prior open findings; reopen closed findings only when new evidence or a changed dependency breaks closure.
3. **Stop when the evidence is sufficient.** Close or remove the claims attacked by blockers, leave only optional findings, and stop once the last round changed wording only. A third pass needs a named open blocker.

---

## 6. Clean Handoff Format

Only for an actual transfer to another seat, include the following details once. A requested verdict or draft delivered to the user is not itself a seat transfer. Include only finding IDs and evidence provided or established for the current task.

1. **Scope & Commit:** exact repo/branch/commit SHA (or worktree) and files touched.
2. **Checks Actually Run:** exact commands and pass/fail counts — and **what was NOT checked**.
3. **Status Labels:** distinguish clearly between `verified`, `inferred / partial`, `unverified`, and `open disagreement`.
4. **Next Seat Action:** one concrete request based on the open work.

### Artifact delivery and release readback

A real cross-seat transfer, including a Fast / Solo handoff, needs a minimal unambiguous receipt. For files, binaries, generated media, packages, data or a deployment, a commit alone is insufficient. The sender records the task and desired outcome, immutable revision or release ID, exact source path or authorized link, expected size and SHA-256 where bytes are accessible, exact destination identity (account, project, listing, branch or field), next owner and authorization boundary. Use unique revision-bearing filenames for replacements. State which older artifacts are superseded and which remain in force; never ask a receiver to infer "latest" from timestamps, generic filenames, or a directory listing.

The receiver identifies the single intended handoff, resolves every target, and verifies source identity before acting. If any identity, manifest, or authorization conflicts, stop the affected item; do not substitute an older or similarly named file. Do not retry an external action whose outcome is unknown. For an actual release, record each item's source identity, destination identity, action receipt, and a fresh readback of the deployed artifact in its intended surface (not just the editor, upload dialog, or successful request). Verify exact bytes if the service preserves them; if it transcodes or transforms content, record the returned asset ID or URL and compare duration, content markers and representative playback/outputs with the expected artifact. Capture any mismatch or inaccessible readback as pending verification, not done. Keep evidence local or in the authorized handoff, never expose private material to prove a release. Report completion per item: prepared, transferred, submitted, deployed and verified, blocked, or outcome unknown. Only say the campaign is complete when every required item is verified at the destination; unchanged items must be explicitly verified or marked unverified. No additional ceremony for routine work with no transfer.

Use [the handoff checklist](references/handoff-checklist.md) for a compact deployment receipt when relevant.

Script (optional): `scripts/check_review.py`

Reference templates:
- `references/mission-contract-template.json`
- `references/handoff-checklist.md`
- `references/start-here-template.md`
