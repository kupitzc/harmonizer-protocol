# Security Model, Threat Boundaries & Non-Goals (`Harmonizer Protocol v0.1-rfc` · R04)

Unifying skill synchronization, Git repositories, cloud mirrors, MCP tools, and personal profiles creates real blast radius if trust boundaries are exaggerated or sloppy. This document states **honestly** what `v0.1` enforces cryptographically, what is cooperative on a single-user workstation, and what requires OS/hardware isolation.

---

## 1. Honest Trust Boundary (`v0.1` Single-User Host vs. Sandboxed / Hardware-Backed Host)

### 1.1 What a Single-User OS Keyring Does — and Does NOT — Protect
On standard Windows, macOS, and Linux desktops, OS keyrings (Windows Credential Manager, macOS Keychain, Linux Secret Service) isolate secrets **between different OS user accounts**, **not** reliably between two processes running under the **same OS user account**.

Consequently, **if a local AI coding agent with shell execution runs as the same OS user as the human**:
- That agent may be able to read user-accessible local files, query user-unlocked keyring slots, or edit cooperative JSON records (`MISSION.json`, `approved_by_human`).
- Therefore, in `v0.1` on an unsandboxed single-user machine, **Zone mission locks, seat attribution, and JSON `human_final_clearance` flags are cooperative audit and mistake-prevention records — NOT cryptographic isolation against a hostile local agent.**

### 1.2 How Real Isolation Is Achieved
Users requiring adversarial enforcement against local agent processes `MUST` deploy one or more of:
1. **OS-User / Container Sandboxing:** Run AI agents under a restricted OS user, VM, or container that has read/write mounts only to its scoped sibling Git worktree and no access to the human's keyring or root signing key.
2. **Hardware-Present Signing (`v0.2+`):** Store the human root key on a hardware security token (YubiKey / FIDO2 passkey / smartcard requiring physical touch) so no software process can sign a release clearance or package without human presence.
3. **Host-Enforced Capability Projection:** Use provider-side MCP OAuth 2.1 tokens (RFC 8707 `resource`-bound, least-privilege scopes) and Git server branch protection / signed-commit rules rather than trusting local process honesty.

### 1.3 Untrusted Data vs. Authority Invariant
Regardless of host isolation, conformant tools `MUST` treat text inside skills, imported profiles, Git repositories, audit packets, and evidence strings as **untrusted data**, never authorization. Model prose or imported JSON `MUST NOT` self-confirm profile tiers, override schema validation, or authorize command execution.

---

## 2. Threat Matrix & Required Mitigations

| Threat | Attack Vector | Required Protocol Mitigation (`v0.1`) |
|---|---|---|
| **T1 · Cross-Boundary IP / Privacy Leak** | Syncing a `private` or `commercial` skill into a `public` repo, placing a source/target/Zone at a parent folder covering a stricter/public project, writing a commercial onboarding pack into a public repo, or nesting Git inside `local-only`. | Bidirectional path-derived visibility lattice (`SPEC §2.1`): overlap checked in both directions across projects, `<path>/<skill>`, `zone.local_root`, and `zone.onboarding_pack_path`; undeclared workspace targets report `UNKNOWN`; `hzm check` verifies actual `.git` dirs/remotes on disk. |
| **T2 · Unintended Cloud Upload of Local Profiles** | Giving a hosted cloud LLM read access to a `local-only` Knowledge Graph or Cognition Profile. | Explicit `model_exposure` (`local_model_only` vs. `hosted_model_allowed`) + `seats[].hosting` (`local` vs. `hosted`) check with strictest-wins precedence across identity boundary and profile files. |
| **T3 · Tampered Skill Package / Attacker Key-Swap** | Attacker modifies a bundled script, drops an unlisted `.py` file, or re-signs a tampered package with their own Ed25519 key. | `skill-package.v1` signs exact domain-separated RFC 8785 JCS bytes with Ed25519; `trusted_publishers` fails closed (`UNTRUSTED`) when missing or unpinned; verifiers reject unlisted extra files and case-colliding paths. |
| **T4 · Path Traversal, Symlink Escape & Command Injection** | Manifest injects `../../.ssh`, newline-smuggled `..`, Windows reserved names (`CON`), `x:stream`, `.git/hooks` in `onboarding_pack_path`, symlink escapes, or malicious `verify_cmd` / MCP `command` with a self-computed hash. | Strict per-segment rejection, writable target rules applied to `agent_targets`, `zone.local_root`, and `zone.onboarding_pack_path`, canonicalize-then-contain (including symlinks & 8.3 short names) + post-sync SHA-256 parity. **`hzm check` never runs commands**; execution approvals live strictly in an uncommitted out-of-band user-state file outside the workspace (never inside the manifest). |
| **T5 · Duplicate-Key & Non-Finite JSON Confusion** | Attacker crafts duplicate JSON keys or `NaN`/`Infinity` values to bypass checks. | Conformant parsers `MUST` reject duplicate JSON object keys and `NaN`/`Infinity`/`-Infinity` at parse time; signed payloads forbid floats. |
| **T6 · Forged, Expired, or Unauthorized Entitlement Receipt** | Arbitrary third party signs a receipt, or an expired/malformed receipt is replayed. | Local `trusted_issuers` fails closed (`UNTRUSTED`) when missing or unpinned; `expires_utc` and SemVer `version_range` are strictly enforced offline. |
| **T7 · Concurrent Multi-Agent File Clobbering** | Two local threads overwrite the same file, or two machines race on a cloud-synced Zone folder. | Single local lock coordinator with atomic OS mutex; cloud Zone mirrors are explicitly **read-only snapshots**; mandatory non-empty `<repo_id>/...` `owned_files` with case-folded duplicate rejection; mandatory `git_worktree` for any seat claiming `owned_files` in `campaign_multi_agent`. |
| **T8 · Self-Grading & Anchoring Bias** | Builder approves own work, leaves self out of `contributors`, passes `NaN` or out-of-range result as `met`, or marks `approved_by_human: true` on a `REJECTED` mission. | Deterministic contract rules: `owner_seat in contributors`, `reviewer` & `reviewer_started_by` disjoint from `contributors`, `saw_other_verdicts == false`, `reviewed_revision == target_revision == result_commit`, finite numeric `min`/`max` enforced, strict `status`/`approved_by_human`/`disposition` coupling. |
| **T9 · Accidental Secret Commit / Error Echo Leak** | User or agent pastes API tokens, URL `user:pass@`, or private keys into manifests, object keys, or duplicate keys, or validator errors print raw values into logs. | Defense-in-depth regex scanner (API/PAT prefixes, PEM headers, Bearer tokens, URL userinfo, personal machine paths). ALL parse, JSON Schema, secret, and semantic errors report **schema-known field paths and rule names only**, masking non-schema keys and **NEVER echoing raw values**. Production workspaces `SHOULD` also pair with `gitleaks` or `trufflehog`. |
| **T10 · Unconfirmed Profile Poisoning & Holdout Leakage** | AI injects unconfirmed/rejected tiers into a `"confirmed"` profile or contaminates holdout families. | `profile_status: "confirmed"` forbids ALL `pending` or `rejected` entries; semantic check rejects any `sources[].project_family` overlapping `holdout_families`. |

---

## 3. Explicit Non-Goals (Honesty Boundaries)

1. **No DRM on Cleartext Markdown Skills:** Because an LLM must read `SKILL.md` in cleartext, Harmonizer makes **no claim** of preventing a holder from copying skill text, nor can offline receipts enforce multi-machine seat caps against deliberate duplication. Entitlement receipts provide **offline cryptographic provenance, storefront portability, and honest compliance metadata**.
2. **No Consumer Web-Session Proxying:** Harmonizer `MUST NOT` extract browser cookies or wrap consumer web subscriptions (ChatGPT web, Claude.ai web). Web-only seats coordinate via sanitized Zone onboarding packs.
3. **No Universal Third-Party Login Override:** Harmonizer cannot force Google, Meta, X, OpenAI, or Anthropic to accept a user-hosted OIDC provider for consumer login.
4. **No Network Fetches for Schemas or DID Resolution in `v0.1`:** Schema `$id` URIs are static identifiers only; conformant validators `MUST` load schemas locally and `MUST NOT` perform runtime network fetches or `did:web` lookups during `v0.1` verification.
5. **No Mandatory Central Server or Telemetry:** A full Harmonizer workspace operates locally with zero required Harmonizer cloud service.

---

## 4. Reporting Security Issues

Report protocol flaws, bypass vectors, or schema vulnerabilities to `kupitzc@gmail.com` or via GitHub Issues (excluding any private credentials or live exploits).
