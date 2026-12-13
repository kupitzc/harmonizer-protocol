# Personal Knowledge Map (Template)

**Version:** 1 · **Updated:** YYYY-MM-DD · **Privacy:** Local Personal Artifact (keep out of public repos)  
**Sources:** `self_reported` = stated by user · `artifact_verified` = checked against code/papers/tests · `inferred` = tentative guess (confirm or edit).

> **Short calibration summary:** *(2–3 sentences describing your baseline reasoning depth, where to skip basics, and where silent assumptions are most likely to slip past you.)*

---

## 1. Domain Proficiency Map

| Tier | Domains | Source | Cutoff | AI Behavior |
|---|---|---|---|---|
| **Expert / Peer** | *(e.g., distributed databases, clinical trial design)* | `self_reported` | — | Argue as a peer; skip basics |
| **Strong** | *(e.g., Python, SQL, linear algebra)* | `self_reported` | — | Go straight to assumptions |
| **Strong, Rusty** | *(e.g., convex optimization, C++ templates)* | `self_reported` | `2021` | 1-paragraph refresher + post-cutoff shifts |
| **Gets the Idea, Not the Build** | *(e.g., cryptography, transformer kernels)* | `self_reported` | — | Trust concept; check math & edge cases |
| **Faded Detail** | *(e.g., organic chemistry, anatomy)* | `self_reported` | — | Explain mechanism; skip name quizzes |
| **Reads Widely, Untrained** | *(e.g., macroeconomics, philosophy of mind)* | `self_reported` | — | Check prior literature & best objection |
| **Novice / Edge** | *(e.g., patent law, securities compliance)* | `self_reported` | — | Explain from zero; require specialist check |
| **Intentionally Unfollowed** | *(e.g., celebrity pop culture)* | `self_reported` | — | Don't lean on analogies from here |

---

## 2. High-Risk Cross-Tier Dependencies

| Active Work (`expert` / `strong`) | Depends On (`rusty` / `conceptual` / `edge`) | Silent Failure Risk |
|---|---|---|
| *(e.g., Production ML service)* | *(e.g., Kubernetes networking — `edge`)* | *(e.g., silent timeout retries masking overload)* |

---

## 3. Taken-on-Trust Machinery *(Question These First)*

| Component | Plain-English Function | Question to Ask | Graduation Check | Status |
|---|---|---|---|---|
| *(e.g., Custom optimizer wrapper)* | *(What it actually computes)* | *(How could it silently fail?)* | *(Finite-diff / unit test check)* | `unverified` |

---

## 4. Communication & Calibration Preferences

- **Explanation pattern:** *(e.g., What it does → why here → what breaks it; 3 sentences over tutorials.)*
- **Bridge anchors:** *(2–4 concepts you know cold to anchor new ideas.)*
- **Modal preferences:** *(e.g., concrete worked numbers, tables, code diffs; specify if visual-imagery prompts don't work.)*
- **Skip / avoid:** *(e.g., textbook intros, generic etiquette caveats, jargon without mechanism.)*

---

## 5. Living Update Rule

When the map and the human disagree, fix the map immediately. A `taken_on_trust` entry graduates to `verified` only after an inspectable check (with date + short receipt) is logged above.
