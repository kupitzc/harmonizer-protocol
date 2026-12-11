# Harmonizer Protocol Specification (`v0.1-rfc`)

**Status:** Working Draft (Milestone 0 — Pre-Audit RFC)  
**License:** Apache-2.0  
**Normative Language:** The key words `MUST`, `MUST NOT`, `REQUIRED`, `SHALL`, `SHALL NOT`, `SHOULD`, `SHOULD NOT`, `RECOMMENDED`, `MAY`, and `OPTIONAL` in this document are to be interpreted as described in RFC 2119 and RFC 8179.

---

## 1. Purpose, Scope, and Relationship to Existing Standards

Harmonizer Protocol defines a **user-owned, local-first, platform-agnostic control plane** for coordinating AI agents, skills, tools, repositories, storage, human profiles, and software entitlements across competing AI providers and commercial storefronts.

### 1.1 Design Principles
1. **Wrap, Never Fork:** Harmonizer Protocol builds directly atop existing open standards instead of replacing them:
   - **Skill packaging:** Agent Skills (`SKILL.md`, AAIF / `agentskills.io`).
   - **Tool connectivity & authorization:** Model Context Protocol (`MCP`) and the MCP Authorization Specification (OAuth 2.1, PKCE `S256`, RFC 8707 Resource Indicators, RFC 9728 Protected Resource Metadata).
   - **Version control:** Git (including `git worktree` and native hooks).
   - **Human authentication & verifiable attributes:** WebAuthn / FIDO2 Passkeys, OpenID Connect (OIDC), and OpenID for Verifiable Presentations (`OpenID4VP` / SD-JWT VC).
   - **Cryptography:** Ed25519 signatures (RFC 8032), SHA-256 digests, and UCAN-compatible capability/entitlement receipts.
   - **Cloud storage transport:** Pluggable CLI/storage backends (native local filesystem, `rclone`, or provider-sanctioned CLIs).
2. **Human Sovereignty & Final Clearance:** A human lead owns the root identity, storage boundaries, and release decisions. Automated agents `MUST NOT` grant final clearance for public-facing, published, or commercial/selling operations.
3. **Fail-Closed Privacy & Visibility Firewalls:** Unclassified or ambiguous artifacts `MUST` default to the strictest visibility tier (`local-only` or `private`). Crossing a visibility boundary toward a more public target `MUST` fail closed unless explicitly authorized and sanitized.
4. **Honest Cryptography (No Fake DRM):** Plain-text instructions (`SKILL.md`) cannot be DRM-protected against a holder who can read them. Harmonizer uses cryptography for **tamper-evident provenance**, **portable offline entitlement verification**, and **automated redistribution/leak prevention** — never phoning home to a rent-seeking license server.

### 1.2 Explicit Non-Goals
See [`SECURITY.md`](SECURITY.md) for the complete threat model. In brief, Harmonizer Protocol explicitly does **not**:
- Attempt DRM or copy-prevention on cleartext Markdown skill files.
- Proxy, scrape, or automate consumer web-UI session cookies (e.g., ChatGPT web or Claude.ai web sessions) in violation of provider Terms of Service.
- Replace OAuth 2.0 / OIDC relying-party policies of third-party platforms (Google, Meta, X, OpenAI, Anthropic).
- Require a centralized Harmonizer cloud server, account, telemetry endpoint, or fee.

---

## 2. Visibility Lattice & Boundary Firewall (Layer 4)

Every project, skill source, profile artifact, and target destination in a Harmonizer workspace `MUST` declare one of four ordered visibility tiers:

| Rank | Tier | Definition | Allowed Outbound Destinations |
|---:|---|---|---|
| `0` | `local-only` | Sensitive personal, legal, medical, financial, credential, or raw-private records | **Local disk only.** `MUST NOT` be initialized as a Git repo, committed, pushed, or synced to cloud targets. |
| `1` | `private` | Owner-private repos, proprietary IP, personal voice skills, personal knowledge/cognition profiles | Private Git remotes and explicitly authorized private local/cloud Zone targets. `MUST NOT` be mirrored into `commercial` or `public` targets. |
| `2` | `commercial` | Clean-room proprietary/paid packages distributed under commercial terms (zero owner-private leakage) | Private source repos and explicitly authorized storefront/distribution build targets. `MUST NOT` be pushed to `public` repos or redistributed without matching entitlement rights. |
| `3` | `public` | Open-source code, public specifications, and public sites | Public Git remotes, public registries, and any lower-rank consumer target. |

### 2.1 Boundary Invariant (Monotonic Flow Rule)
Let $\text{rank}(\text{local-only}) = 0 < \text{rank}(\text{private}) = 1 < \text{rank}(\text{commercial}) = 2 < \text{rank}(\text{public}) = 3$.

A conformant Rectifier `MUST` enforce:
$$\text{copy}(\text{source} \to \text{target}) \text{ is PERMITTED only if } \text{rank}(\text{source}) \ge \text{rank}(\text{target}),$$
unless an explicit **Sanitization Transform** (such as stripping private voice/profile layers when building a shareable onboarding pack) is declared, verified by clean-room policy rules, and explicitly permitted by the workspace manifest.

Additionally:
- Any path declared `local-only` `MUST` fail audit if a `.git` directory or cloud-mirror mapping targets it.
- Any `public` target `MUST` reject mirroring of `private`, `commercial`, or `local-only` skills, private keys, `.env` files, or forbidden content patterns.
- Any `commercial` skill installed via an **Entitlement Receipt** whose `redistribution` policy is `"none"` `MUST NOT` be committed into a `public` Git repository or redistributed into shared team mirrors exceeding its seat scope.

---

## 3. Declarative Workspace Manifest & Rectifier (Layer 4)

Schema: [`schemas/workspace-manifest.v1.schema.json`](schemas/workspace-manifest.v1.schema.json) (`schema_version: "harmonizer.workspace.v1"`).

A workspace has **one single source of truth** manifest declaring:
1. **Projects & Repositories:** Repo ID, workspace-relative path, visibility tier, expected Git remote URL (optional for `local-only`), and verification command.
2. **Canonical Skill Sources:** Ordered layers (`layer` integer precedence: lower number wins on rule conflict), source type (`git_repo`, `local_dir`, `signed_package`), canonical path, visibility tier, and optional entitlement receipt reference.
3. **Agent Sync Targets:** Target agent/runtime identifier (`claude-code`, `antigravity`, `codex`, `cursor`, `gemini-cli`, `custom`), target path, maximum allowed visibility tier, sync mode (`mirror_copy` or `symlink`), and bridge notice enforcement.
4. **MCP Server Registry References:** Declarative MCP server entries referencing transport (`stdio` or `streamable_http`), OAuth 2.1 resource URI (`resource`, per RFC 8707), required scopes, and a **credential slot ID** (never an inline secret).
5. **The Zone Configuration:** Local Zone root path, optional cloud storage adapter (`none`, `rclone`, `gdrive-cli`, `custom`), remote folder identifier, and maximum allowed visibility tier for cloud mirrors.

### 3.1 Rectifier Invariants
A conformant Rectifier (`rectify` / `check`) `MUST`:
- **Canonicalize paths** relative to the workspace root, resolving `.` / `..` segments, symlinks, and filesystem case-folding (case-insensitive on Windows/macOS) before evaluating ownership or boundary rules.
- **Reject path traversal and symlink escapes** outside declared source or target roots.
- **Refuse to overwrite foreign unmanaged skills** in a target directory (a skill directory not recorded in the target's bridge manifest).
- **Verify byte-for-byte SHA-256 parity** between canonical sources and every synced target after rectification and on every `--check` invocation.
- **Preserve zero hardcoded user paths** inside portable workspace manifests (using workspace-relative paths, environment variables, or `${HOME}` placeholders).

---

## 4. Provenance, Licensing & Portable Entitlements (Layer 3)

### 4.1 Signed Skill Package Manifest
Schema: [`schemas/skill-package.v1.schema.json`](schemas/skill-package.v1.schema.json) (`schema_version: "harmonizer.skill_package.v1"`).

Wraps one or more AAIF `SKILL.md` directories with:
- Package identity (`package_id`, semantic `version`, `authors`, `skills[]` entry paths).
- Machine-readable licensing (`spdx_license` or `"LicenseRef-Proprietary"`, `license_tier`: `open_source` | `free_proprietary` | `commercial`, `redistribution`: `allowed` | `internal_team` | `none`, optional `commercial_terms_url`).
- Deterministic file integrity map (`file_sha256`: POSIX relative path → lowercase 64-hex SHA-256 digest covering every file in the package except the signature field itself).
- Cryptographic provenance (`publisher_did` using `did:key` Ed25519 public key, `signed_utc`, and `signature` over the RFC 8785 Canonical JSON Serialization — JCS — of the unsigned payload).

### 4.2 Portable Offline Entitlement Receipt
Schema: [`schemas/entitlement-receipt.v1.schema.json`](schemas/entitlement-receipt.v1.schema.json) (`schema_version: "harmonizer.entitlement.v1"`).

Enables **storefront-agnostic commercial licensing** without centralized DRM servers:
- **Issuer:** Storefront or author (`issuer_did`, `issuer_name`, e.g., Agensi, Stripe checkout issuer, GitHub Sponsors, direct author key).
- **Holder:** Human or organization root public key (`holder_did` — bound to the user's Layer 2 identity, never locked to one proprietary IDE).
- **Grant:** Exact `package_id`, `version_range` (SemVer range), `seat_limit`, `redistribution` rule, `issued_utc`, optional `expires_utc`, and `purchase_ref` (opaque storefront transaction reference).
- **Optional Delegation (`delegation_chain`):** Supports UCAN-style attenuated sub-delegation (e.g., an organization delegating 1 seat from a 10-seat receipt to a developer's `did:key` offline).
- **Offline Verification:** Any conformant local runtime verifies the Ed25519 signature chain against pinned or trusted issuer public keys in microseconds with **zero network calls**.

---

## 5. Human Identity, Credential Isolation & Cognitive Profiles (Layer 2)

### 5.1 Human Identity Boundary Manifest
Schema: [`schemas/human-identity-boundary.v1.schema.json`](schemas/human-identity-boundary.v1.schema.json) (`schema_version: "harmonizer.identity.v1"`).

Separates **who the human is** from **which corporate identity silos they talk to**:
- **Root Identity (`human_did`):** A local Ed25519 `did:key` generated on the human's device. Its private key `MUST` be stored strictly inside the OS Keyring (Windows Credential Manager, macOS Keychain, Linux Secret Service) or a hardware-backed authenticator — **never** in plaintext JSON or inside any repository.
- **Human Unlock Methods (`auth_methods`):** One or more standard authenticators used to unlock the local broker:
  - `webauthn_passkey` (FIDO2/WebAuthn via Apple/Google Passkeys, 1Password, Bitwarden, YubiKey, Windows Hello).
  - `os_keyring` (OS-native biometric/user-session unlock).
  - `oidc_provider` (optional self-hosted OIDC provider such as Pocket ID or Authentik, or an enterprise OIDC issuer, referenced strictly by `issuer_url` and `client_id` — never secrets).
- **Pluggable Verifiable Credential Slot (`verifiable_credentials`):** Optional `OpenID4VP` / `SD-JWT VC` verifier/holder adapter declarations for future unlinkable attribute proofs (e.g., age or domain-credential checks without cross-context tracking).
- **Scoped Provider Bindings (`provider_bindings`):** Declares *non-secret metadata* for connected services (`mcp_oauth21`, `git_ssh`, `git_cli`, `cloud_storage`, `llm_api`) referencing a `credential_slot` managed exclusively by the local broker or OS keyring.
- **Hard Secret Prohibition:** A conformant validator `MUST` reject any `human-identity-boundary` file containing raw tokens, passwords, private keys, or consumer web-session cookies.

### 5.2 Open Portable Human Profile Schemas
To prevent platform lock-in of a human's own intellectual calibration, Harmonizer Protocol standardizes two **open, vendor-neutral personal profile formats**:

1. **Human Knowledge Graph** ([`schemas/knowledge-graph.v1.schema.json`](schemas/knowledge-graph.v1.schema.json), `schema_version: "knowledge_mapper.graph.v1"`):
   - Captures confirmed proficiency tiers (`expert`, `strong`, `strong_rusty`, `conceptual`, `faded_detail`, `wide_reader`, `edge`, `ignored`, `unknown`), epistemic provenance (`self_reported`, `artifact_verified` with mandatory receipt/date, `inferred`), cross-tier dependency edges, a **Taken-on-Trust Machinery Ledger**, staleness cutoffs, and communication preferences.
   - Backward-compatible with existing `knowledge_mapper.graph.v1` artifacts, plus an optional `visibility` field defaulting to `"local-only"`.
2. **Human Cognition Profile** ([`schemas/cognition-profile.v1.schema.json`](schemas/cognition-profile.v1.schema.json), `schema_version: "harmonizer.cognition_profile.v1"`):
   - Captures evidence-backed reasoning moves (what the human generates, questions, verifies, revises, or stops on), source locators, stated vs. inferred reasons, decision timing (`when_it_matters`), scope/counterexamples, explicit human confirmation status (`pending`, `confirmed`, `corrected`, `rejected`), and holdout separation metadata.
   - **Hard Epistemic Limit:** Neither profile grants action permissions, overrides current human intent, or upgrades an unconfirmed guess to confirmed status. Both default to `local-only` / `private` under the Layer 4 firewall.

---

## 6. The Zone: Multi-Seat Coordination & Handoff Protocol (Layer 5)

Schema: [`schemas/zone-mission-lock.v1.schema.json`](schemas/zone-mission-lock.v1.schema.json) (`schema_version: "harmonizer.zone_mission.v1"`).

**The Zone** is the single human-controlled interfacing workspace (local directory, optionally mirrored to a human-chosen cloud folder such as Google Drive, Dropbox, OneDrive, or Nextcloud via a pluggable storage adapter) where multiple AI seats — both local CLI agents and web-only models — coordinate cleanly.

### 6.1 Three Quick-Flag Operating Modes
Every task operates in one of three explicit (or context-inferred) modes:
1. **`fast_solo` ("Get Shit Done"):** One seat right now, zero Zone ceremony (no claims, packets, or review rounds). Run proportionate real checks and report `"tested"`, never `"cleared"`.
2. **`audit_prep` ("Do It Right"):** Careful single-builder execution producing clean diffs, reproducible check receipts, explicit unchecked scope, and a bounded handoff packet in The Zone requiring independent review before shipping.
3. **`campaign_multi_agent` ("Beast Mode"):** Multi-seat orchestration across explicit **Builder / Auditor / Third-Man (Helper / Background)** roles with mandatory atomic lock-before-edit claims, sibling Git worktrees, blind first reads, and one designated Integrator for generated singletons.

### 6.2 Atomic Concurrency & Collision Invariants
When two or more seats operate on a repository in `campaign_multi_agent` (or overlapping `audit_prep`) mode:
1. **Lock-Before-Edit (Atomic Serialization):** Claims `MUST` be serialized through an atomic OS lock / sole coordinator before any seat writes. A claim `MUST` declare a non-empty `owned_files` list resolved to canonical workspace-root-relative paths (`<repo_id>/<rel_path>`). Empty claims `MUST` be rejected.
2. **Sibling Git Worktree Isolation:** Concurrent writers on the same Git repository `MUST` work in disjoint sibling worktrees (`<repo>__wt_<seat>_<slug>`) — never switching branches inside another seat's checkout.
3. **Single Integrator on Generated Singletons:** Shared generated artifacts (dashboards, lockfiles, sitemaps, onboarding packs, `main` branch merges) `MUST` have at most one designated Integrator.
4. **Blind Independent First Reads & Non-Self-Clearance:** A seat that authored or repaired a revision (or was spawned by the author) is **ineligible** to independently clear that revision. Blind reviewers `MUST` record their findings before seeing other seats' verdicts; exposure to prior verdicts downgrades the read to an `informed_review` (`PENDING` independent clearance).
5. **Human Final Clearance:** An eligible passing AI review produces `READY FOR THE HUMAN` at most. Final clearance for preparing or executing any **public-facing, published, or commercial/selling operation** `MUST` always belong to the human lead. When all available AI seats have contributed, seats run all applicable checks, disclose exact authorship and findings (`PENDING` independent AI review), and hand directly to the human rather than deadlocking.
6. **Sanitized Onboarding Packs for Web-Only Seats:** To include web-based AI seats that lack direct filesystem access without scraping consumer logins, The Zone builds a deterministic, privacy-filtered onboarding bundle containing startup state + allowed skills while strictly omitting `local-only` data, raw credentials, and excluded private layers.

---

## 7. Companion Semantic Checks (Required Beyond JSON Schema)

JSON Schema Draft 2020-12 validates structural types, enums, patterns, and local conditionals. Conformant Harmonizer validators `MUST` additionally enforce these cross-field semantic checks:
1. **No Raw Secrets:** Reject credential patterns (PEM private-key headers, GitHub/API token prefixes, or `Bearer ` tokens) anywhere inside manifests, profiles, or Zone packets.
2. **Canonical Path Safety:** Reject absolute OS user paths (`C:\Users\...`, `/Users/...`, `/home/...`), `..` traversal segments, and null bytes in portable relative path fields.
3. **Visibility Lattice Enforcement:** Reject any `workspace-manifest` sync target or Zone cloud mirror whose `max_visibility` is stricter than (or incompatible with) a mapped source, or any `local-only` project declaring `git_repo: true` or a non-null `remote_url`.
4. **Cross-Reference Integrity:** In `knowledge-graph.v1`, enforce unique `nodes[].id` and `taken_on_trust[].id`, disallow overlapping IDs across `nodes` and `taken_on_trust`, and verify every `edges[].from_id`, `edges[].to_id`, and non-null `taken_on_trust[].domain_id` resolves to an existing node ID.
5. **Non-Self-Clearance & Revision Match:** In `zone-mission-lock.v1`, a review contract recording `disposition: "READY_FOR_HUMAN"` `MUST` verify that `reviewer` is not in `contributors`, `reviewer_started_by` is not in `contributors`, `saw_other_verdicts` is `false`, `reviewed_revision == target_revision`, and zero criteria are `not_met` or `unknown`.
6. **Cryptographic Verification:** In `skill-package.v1` and `entitlement-receipt.v1`, validate `signature` over RFC 8785 JCS canonical bytes using the declared Ed25519 `did:key`, and verify `expires_utc` (if non-null) and delegation chain attenuation.
