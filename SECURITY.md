# Security Model, Threat Boundaries & Non-Goals (`Harmonizer Protocol v0.1-rfc` · R02)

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
| **T1 · Cross-Boundary IP / Privacy Leak** | Syncing a `private` or `commercial` skill into a `public` repo (even by mislabeling the target as `private`), nesting `local-only` inside a Git repo, or omitting `include_sources`. | Path-derived visibility lattice (`SPEC §2.1`): enclosing public project raises target `audience` to `public`; labels may tighten only. `include_sources` and `onboarding_include_sources` are mandatory allow-lists. |
| **T2 · Unintended Cloud Upload of Local Profiles** | Giving a hosted cloud LLM read access to a `local-only` Knowledge Graph or Cognition Profile. | Explicit `model_exposure` field (`local_model_only` vs. `hosted_model_allowed`) required on profiles and identity profile boundaries. |
| **T3 · Tampered Skill Package / Unlisted Script** | Attacker modifies a bundled script or drops an unlisted `.py` file inside a skill package directory. | `skill-package.v1` signs exact domain-separated RFC 8785 JCS bytes with Ed25519 over SHA-256 digests of every file (excluding manifest itself); verifiers reject unlisted extra files and untrusted signers. Rollback checks warn/block version downgrades. |
| **T4 · Path Traversal, Symlink Escape & Command Injection** | Manifest injects `../../.ssh`, newline-smuggled `..`, Windows reserved names (`CON`), `x:stream`, `.git/hooks`, or malicious `verify_cmd` / MCP `command` (`curl ... \| sh`). | Strict per-segment rejection (control chars, `:`, `\`, `..`, trailing dot/space, reserved names), `.git`/`.ssh`/`.` target deny, `${HOME}` confinement to allowlisted skill paths, canonicalize-then-contain at time of use, and **explicit human hash-pinned approval** before executing any manifest command. |
| **T5 · Duplicate-Key JSON Confusion** | Attacker crafts `{"visibility": "private", "visibility": "public"}` exploiting parser differences between validator and runtime. | Conformant parsers `MUST` reject duplicate JSON object keys at parse time before schema validation or JCS canonicalization. |
| **T6 · Forged or Unauthorized Entitlement Receipt** | Arbitrary third party generates a valid Ed25519 keypair and signs a receipt for someone else's commercial package. | Local `trusted_issuers` mapping in workspace manifest pins which `issuer_did` (`did:key:z6Mk...`) is authorized to license which `package_id`s. Receipts from unpinned issuers are rejected offline. |
| **T7 · Concurrent Multi-Agent File Clobbering** | Two local threads overwrite the same file, or two machines race on a cloud-synced Zone folder. | Single local lock coordinator with atomic OS mutex; cloud Zone mirrors are explicitly **read-only snapshots**; mandatory non-empty `<repo_id>/...` `owned_files` with case-folded duplicate rejection; mandatory `git_worktree` for writers in `campaign_multi_agent`. |
| **T8 · Self-Grading & Anchoring Bias** | Builder approves own work, leaves self out of `contributors`, passes out-of-range numeric result as `met`, or clears a stale revision. | Deterministic contract rules: `owner_seat in contributors`, `reviewer` & `reviewer_started_by` disjoint from `contributors`, `saw_other_verdicts == false`, `reviewed_revision == target_revision == result_commit`, numeric `min`/`max` enforced, `status` tied to `disposition`. |
| **T9 · Accidental Secret Commit / Leak** | User or agent pastes API tokens, URL `user:pass@`, or private keys into manifests or MCP `command` args. | Defense-in-depth regex scanner (API/PAT prefixes, PEM headers, Bearer tokens, URL userinfo, personal machine paths) without echoing secrets in logs. **Honest limit:** regex scanning is a safety net, not a guarantee — production workspaces `SHOULD` pair it with a maintained secret scanner (e.g., `gitleaks` or `trufflehog`). |
| **T10 · Unconfirmed Profile Poisoning & Holdout Leakage** | AI invents expertise or contaminates holdout evaluation families in Cognition Profiles. | Explicit `profile_status` (`draft`/`confirmed`) and per-entry `confirmation` gates; semantic check rejects any `sources[].project_family` overlapping `holdout_families`. |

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
