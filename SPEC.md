# Harmonizer Protocol Specification (`v0.1-rfc` · R02)

**Status:** Working Draft (Milestone 0 — R02 Gate 0 Repair)  
**License:** Apache-2.0  
**Normative Language:** The key words `MUST`, `MUST NOT`, `REQUIRED`, `SHALL`, `SHALL NOT`, `SHOULD`, `SHOULD NOT`, `RECOMMENDED`, `MAY`, and `OPTIONAL` in this document are to be interpreted as described in BCP 14 (RFC 2119 and RFC 8174) when, and only when, they appear in all capitals.

---

## 1. Purpose, Scope, and Relationship to Existing Standards

Harmonizer Protocol defines a **user-owned, local-first, platform-agnostic control plane** for coordinating AI agents, skills, tools, repositories, storage, human profiles, and software entitlements across competing AI providers and storefronts.

### 1.1 Design Principles
1. **Wrap, Never Fork:** Harmonizer Protocol layers cleanly over existing open standards:
   - **Skill packaging:** Agent Skills (`SKILL.md`, `agentskills.io` — lowercase alphanumeric hyphenated names `^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}$` matching their parent directory, supporting arbitrary roots and nested scripts).
   - **Tool connectivity & authorization:** Model Context Protocol (`MCP`) and the MCP Authorization Specification for HTTP transports (OAuth 2.1, `S256` PKCE, RFC 8707 Resource Indicators without URI fragments, RFC 9728 Protected Resource Metadata). Local `stdio` MCP servers inherit environment credentials supplied by the host OS/launcher and do not use MCP OAuth 2.1.
   - **Version control:** Git (HTTPS and standard SSH remotes such as `git@host:org/repo.git`, `git worktree`, and native pre-push hooks).
   - **Cryptography:** Ed25519 signatures (RFC 8032), `did:key` Ed25519 public keys (`z6Mk...`), SHA-256 digests, and RFC 8785 JSON Canonicalization Scheme (JCS).
   - **Cloud storage transport:** Pluggable CLI/storage backends (`none`, `rclone`, `gdrive-cli`, `custom`) used as **read-only mirrors** for remote/web seats, never as distributed lock servers.
2. **Human Final Clearance & Honest Trust Boundaries:** Final clearance for preparing or executing any **public-facing, published, or commercial/selling operation** `MUST` belong to the human lead. In `v0.1`, local JSON mission/review records and OS-keyring credentials on a shared single-user workstation are **cooperative integrity records**, not cryptographic isolation against a local agent running as the same OS user (see [`SECURITY.md`](SECURITY.md)). Hardware-present cryptographic clearance (passkey tap / YubiKey) and OS-user/container sandboxing are required for true adversarial isolation.
3. **Fail-Closed Path-Derived Privacy Firewalls:** Visibility derives from the actual filesystem containment hierarchy first; explicit labels may only **tighten** visibility, never loosen it.
4. **Honest Cryptography (No Fake DRM):** Plain-text `SKILL.md` instructions cannot be DRM-protected against a holder who can read them. Harmonizer uses cryptography for **tamper-evident provenance**, **portable offline entitlement proof**, and **automated leak prevention** — never phone-home DRM. Offline seat limits are explicitly honor-system compliance metadata.

### 1.2 Explicit Non-Goals (`v0.1-rfc`)
- No DRM or copy-prevention on cleartext Markdown skill files.
- No proxying, scraping, or automating consumer web-UI sessions (e.g., ChatGPT web or Claude.ai web).
- No offline sub-delegation chains (`delegation_chain`), `did:web` resolution, WebAuthn runtime claims, or OpenID4VP selective-disclosure slots in `v0.1` (deferred cleanly to `v0.2+` once `hzm check` and core signing are battle-tested).
- No centralized Harmonizer server, account, or telemetry.

---

## 2. Visibility Lattice & Path-Derived Firewall (Layer 4)

Every project, skill source, target audience, and Zone root operates inside a four-tier ordered visibility lattice:

| Rank | Tier | Meaning | Permitted Destinations |
|---:|---|---|---|
| `0` | `local-only` | Sensitive personal, legal, medical, financial, credential, or raw-private records | **Local disk only.** `MUST NOT` be a Git repo, nested inside any Git repo, committed, pushed, or synced to cloud targets. |
| `1` | `private` | Owner-private repos, proprietary IP, personal profiles | Private Git remotes and explicitly authorized `private` local/Zone targets. `MUST NOT` flow to `commercial` or `public` audiences. |
| `2` | `commercial` | Clean-room proprietary/paid packages distributed under commercial terms | Private source repos and `commercial` or `private` local targets. `MUST NOT` flow to `public` audiences. |
| `3` | `public` | Open-source code, public specifications, and public sites | Any target (`public`, `commercial`, `private`, or `local-only`). |

### 2.1 Monotonic Flow Invariant (Path-Derived)
Let $\text{rank}(\text{local-only}) = 0 < \text{rank}(\text{private}) = 1 < \text{rank}(\text{commercial}) = 2 < \text{rank}(\text{public}) = 3$.

For any workspace manifest:
1. **Effective Source Tier (`eff_source`):** Let $P_{\text{src}}$ be the set of all projects whose canonical path contains `source.path` (or equals it). Then:
   $$\text{rank}(\text{eff\_source}) = \min\big(\{\text{rank}(\text{source.visibility})\} \cup \{\text{rank}(p.\text{visibility}) : p \in P_{\text{src}}\}\big).$$
   A label on a source `MAY` tighten its effective tier, but `MUST NOT` loosen (declassify) a file inside a stricter project (e.g., placing a `"public"` skill source inside a `"local-only"` or `"private"` project `MUST` fail validation).
2. **Effective Target Audience (`eff_audience`):** Let $P_{\text{tgt}}$ be the set of all projects whose canonical path contains `target.path` (or equals it). Then:
   $$\text{rank}(\text{eff\_audience}) = \max\big(\{\text{rank}(\text{target.audience})\} \cup \{\text{rank}(p.\text{visibility}) : p \in P_{\text{tgt}}\}\big).$$
   Mislabeling a target inside a `public` repo as `audience: "private"` `MUST NOT` bypass the firewall — the enclosing `public` repo raises the effective audience to `public` and blocks any stricter source.
3. **Copy Rule:** Copying `source` to `target` is **REJECTED** whenever:
   $$\text{rank}(\text{eff\_source}) < \text{rank}(\text{eff\_audience}).$$
4. **Project Nesting & Zone Containment:**
   - A `local-only` project `MUST NOT` be nested inside any Git-backed project or any project with higher visibility rank (`private`, `commercial`, `public`).
   - `zone.local_root` `MUST NOT` be nested inside any `public` or `commercial` project.
   - `zone.onboarding_include_sources` `MUST` be an explicit **allow-list** (never a deny-list), and every included source `MUST` satisfy $\text{rank}(\text{eff\_source}) \ge \text{rank}(\text{zone.cloud\_audience})$ whenever `zone.storage_adapter != "none"`.
   - No implicit "Sanitization Transform" bypass exists in `v0.1`. Any sanitization step (such as redacting private fields) produces a separate, newly validated source artifact with its own explicit manifest entry.

---

## 3. Declarative Workspace Manifest & Rectifier (Layer 4)

Schema: [`schemas/workspace-manifest.v1.schema.json`](schemas/workspace-manifest.v1.schema.json) (`schema_version: "harmonizer.workspace.v1"`).

### 3.1 Path Canonicalization & Execution Safety
Every path in a manifest `MUST` be validated **both** structurally and via **canonicalize-then-contain at time of use**:
- Reject any ASCII control character (`0x00`–`0x1F`, `0x7F`), newline (`\r`, `\n`), colon (`:`), backslash (`\`), `..` segment, `.` as a target root, trailing dots or spaces on any path segment, or Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, with or without extensions).
- Reject `.git` or `.ssh` anywhere in a sync target path, and reject syncing directly to the workspace root (`.`).
- `${HOME}/...` target paths `MUST` be confined strictly to recognized agent skill directories: `${HOME}/.claude/skills`, `${HOME}/.agents/skills`, `${HOME}/.codex/skills`, `${HOME}/.cursor/skills`, or `${HOME}/.gemini/skills` (and subdirectories beneath them).
- `agent_targets[].include_sources` is **REQUIRED** (an explicit allow-list; omitting it is invalid).
- **Command Approval Rule:** Neither `projects[].verify_cmd` nor `mcp_servers[].command` `MAY` be executed automatically by a Rectifier from an untrusted or modified manifest. A runtime `MUST` display the exact command and require explicit human approval pinned to the SHA-256 hash of that command entry before first execution (and re-approve on any change).
- **No Unmanaged Overwrite:** The Rectifier `MUST NOT` overwrite any existing skill directory in a target that is not recorded in that target's bridge manifest.

---

## 4. Provenance, Licensing & Offline Entitlements (Layer 3)

### 4.1 Signed Skill Package Manifest (`harmonizer-package.json`)
Schema: [`schemas/skill-package.v1.schema.json`](schemas/skill-package.v1.schema.json) (`schema_version: "harmonizer.skill_package.v1"`).

- Wraps one or more `agentskills.io` skill directories (any relative root path; skill `name` `MUST` match its parent directory basename and follow `^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}$`; nested files under `scripts/` are permitted).
- `file_sha256` `MUST` list every file inside the package directory **except** `harmonizer-package.json` itself. A runtime verifying a package on disk `MUST` fail if any extra unlisted file exists inside the package directory or if any listed file's SHA-256 mismatches.
- `license.spdx_id` accepts standard SPDX license identifiers or expressions (e.g., `Apache-2.0`, `MIT OR Apache-2.0`, `LicenseRef-Proprietary`). Commercial packages (`license_tier: "commercial"`) `MUST` declare `visibility` in `["commercial", "private"]` and `redistribution` in `["none", "internal_team"]` (never `"allowed"`).
- **Exact Signed Bytes (Domain-Separated JCS):**
  1. Parse JSON with **strict duplicate-key rejection**.
  2. Deep-copy the manifest and remove `provenance.signature`.
  3. Serialize the copy with RFC 8785 JCS (`UTF-8`, no insignificant whitespace, lexicographically sorted keys).
  4. Prefix the UTF-8 domain label `b"harmonizer-protocol:skill-package:v1\n"` to the JCS bytes.
  5. Sign/verify those exact bytes using Ed25519 with the 32-byte public key decoded from `provenance.publisher_did` (`did:key:z6Mk...`, multicodec prefix `0xed01` + base58btc).
- **Rollback Protection:** Implementations tracking installed versions `SHOULD` reject downgrading to a lower SemVer `version` or an earlier `signed_utc` from the same `publisher_did` unless explicitly forced by the human.

### 4.2 Portable Offline Entitlement Receipt
Schema: [`schemas/entitlement-receipt.v1.schema.json`](schemas/entitlement-receipt.v1.schema.json) (`schema_version: "harmonizer.entitlement.v1"`).

- **Local Trusted-Issuer Pinning (Zero Network Calls):** Verification is 100% offline. Both `issuer.did` and `holder_did` `MUST` be Ed25519 `did:key` (`z6Mk...`) identifiers in `v0.1` (`did:web` is excluded from `v0.1` to preserve offline determinism). A workspace manifest's `trusted_issuers` list maps each authorized `issuer_did` to the exact `allowed_packages` it is permitted to license. Any receipt whose `issuer.did` is not authorized for `grant.package_id` `MUST` be rejected.
- **Exact Signed Bytes (Domain-Separated JCS):**
  1. Parse JSON with **strict duplicate-key rejection**.
  2. Deep-copy the receipt and remove `proof.signature`.
  3. Serialize with RFC 8785 JCS (`UTF-8`).
  4. Prefix `b"harmonizer-protocol:entitlement-receipt:v1\n"` to the JCS bytes.
  5. Sign/verify with the Ed25519 public key decoded from `issuer.did`.
- **Holder Binding, Seat Limits, Revocation & Key Loss (Honest Operational Model):**
  - Offline receipts prove that a trusted issuer granted `grant` to `holder_did`; proving present possession of `holder_did` requires an interactive challenge-response signature if a local verifier needs presenter proof.
  - Because verification is offline, `seat_limit` cannot prevent copying a receipt across machines and is explicitly an **honor-system compliance record** (not DRM).
  - **Revocation, refunds, and key loss:** Storefronts handle refunds or lost `holder_did` keys by issuing a replacement receipt bound to the human's new `holder_did` (and publishing optional signed revocation lists for update endpoints; offline local execution of already-downloaded Markdown cannot be remotely revoked).

---

## 5. Human Identity & Portable Profile Boundaries (Layer 2)

### 5.1 Human Identity Boundary Manifest
Schema: [`schemas/human-identity-boundary.v1.schema.json`](schemas/human-identity-boundary.v1.schema.json) (`schema_version: "harmonizer.identity.v1"`).

- Declares non-secret metadata: `human_did` (`did:key:z6Mk...`), `auth_methods` (`os_keyring`, `oidc_provider`, or `hardware_token_ref` metadata), `provider_bindings` (`llm_api`, `mcp_oauth21`, `git`, `cloud_storage`, `storefront`), and `profile_boundaries`.
- Strictly `visibility: "local-only"`. `MUST NEVER` contain raw secrets, private keys, URL credentials (`user:pass@`), or consumer web-session cookies.
- **Explicit Cloud-Model Exposure Consent:** Reading a `local-only` profile with a hosted cloud LLM transmits its contents to that provider. Every `profile_boundaries` entry `MUST` declare `model_exposure`:
  - `"local_model_only"` — only locally executed models may read the profile.
  - `"hosted_model_allowed"` — the human explicitly consented for the listed `authorized_seats` to ingest the profile into their hosted model contexts.

### 5.2 Open Portable Human Profile Schemas
Harmonizer Protocol standardizes two vendor-neutral JSON Schemas so humans own their intellectual calibration across any AI runtime:

1. **Human Knowledge Graph (`v2`)** — [`schemas/knowledge-graph.v2.schema.json`](schemas/knowledge-graph.v2.schema.json) (`schema_version: "harmonizer.knowledge_graph.v2"`):
   - Supersedes `knowledge_mapper.graph.v1` with explicit `profile_status` (`"draft"` | `"confirmed"`), `visibility` (`"local-only"` | `"private"`), `model_exposure` (`"local_model_only"` | `"hosted_model_allowed"`), and per-entry `confirmation` (`status`: `"pending"` | `"confirmed"` | `"corrected"` | `"rejected"`, `confirmed_date`).
   - Converters upgrading `knowledge_mapper.graph.v1` graphs `MUST` normalize IDs to `^[a-z0-9][a-z0-9_-]{0,63}$` and mark all unconfirmed entries `confirmation.status: "pending"` until the human confirms them.
2. **Human Cognition Profile (`v1`)** — [`schemas/cognition-profile.v1.schema.json`](schemas/cognition-profile.v1.schema.json) (`schema_version: "harmonizer.cognition_profile.v1"`):
   - Captures `profile_status` (`"draft"` | `"confirmed"`), `visibility` (`"local-only"` | `"private"`), `model_exposure`, evidence-backed `sources`, candidate/confirmed reasoning `patterns` (`move`, `evidence`, `why`, `reason_source`, `when_it_matters`, `scope_and_limits`, `confirmation`), and `holdout_families`.
   - **Hard Epistemic Limit:** Neither profile grants execution permissions, overrides current human intent, or promotes provisional inferences into active calibration without explicit human confirmation.

---

## 6. The Zone: Multi-Seat Coordination & Blind Review Protocol (Layer 5)

Schema: [`schemas/zone-mission-lock.v1.schema.json`](schemas/zone-mission-lock.v1.schema.json) (`schema_version: "harmonizer.zone_mission.v1"`).

### 6.1 Operating Modes & Single-Coordinator Locking
- **Three Modes:** `fast_solo` (zero Zone ceremony; report `"tested"`), `audit_prep` (bounded Zone packet + required independent review), and `campaign_multi_agent` (multi-seat Builder / Auditor / Third-Man coordination).
- **Single Local Lock Coordinator:** Atomic locks exist **strictly on one local coordinator host** (using an atomic OS lock on the local Zone registry). Cloud mirrors of The Zone (Google Drive, Dropbox, OneDrive via `rclone` or native CLI) are **read-only snapshots** for remote/web seats and `MUST NOT` be treated as distributed lock servers.
- **Canonical `owned_files`:** Every path in `owned_files` `MUST` be formatted as `<repo_id>/<relative_path>` (matching the mission's `repo_id`), with no duplicate paths after path normalization and case-folding (e.g., `A.md`, `a.md`, and `./a.md` collide and `MUST` be rejected).
- **Worktree Isolation:** In `campaign_multi_agent` mode, any writing seat (`owner_role` in `["builder", "third_man"]`) `MUST` declare a non-null `git_worktree`.

### 6.2 Cooperative Review & Human Final Clearance Integrity
- `owner_seat` `MUST` appear in `review_contract.contributors` whenever `review_contract` is present.
- `status: "ready_for_human"` `MUST` have a non-null `review_contract.record` with `disposition: "READY_FOR_HUMAN"`.
- `status: "closed"` `MUST NOT` carry a `review_contract.record` with `disposition: "REJECTED"`.
- If `result_commit` and `review_contract.target_revision` are both present, they `MUST` match.
- For every criterion defining numeric `min` and/or `max` bounds: `min <= max` `MUST` hold; `outcome: "met"` requires a numeric `observed` satisfying `min <= observed <= max`; an out-of-range `observed` `MUST` be `outcome: "not_met"`.
- `human_final_clearance.required` is pinned to `true` for all Zone review contracts. `approved_by_human: true` `MUST` include a non-null `cleared_utc`. As documented in [`SECURITY.md`](SECURITY.md), in `v0.1` this JSON field is a **cooperative audit record** (not cryptographic protection against a local agent sharing the same OS user account) unless signed with a hardware-present human key (`v0.2+`).

---

## 7. Mandatory Conformance & Companion Semantic Checks

Conformant Harmonizer validators `MUST` execute **all** of the following checks in addition to Draft 2020-12 JSON Schema validation **with format assertion enabled** (never annotation-only) and **strict duplicate-key rejection** at JSON parse time:

1. **Defense-in-Depth Secret & Machine-Path Checks:** Scan all strings (including URLs for `user:pass@` userinfo and MCP `command` arrays) for common secret prefixes (`sk-`, `sk-ant-`, `sk-proj-`, `ghp_`, `gho_`, `github_pat_`, `glpat-`, `xoxb-`, `AKIA`, `AIza`, PEM private-key blocks, Bearer tokens) and hardcoded personal machine paths (case-insensitive `c:\users\`, `/Users/`, `/home/`). Reject matches without echoing the secret value in error output.
2. **Strict Path Safety:** Enforce §3.1 segment rules across all path fields (no control chars, `:`, `\`, `..`, trailing `.` or space, reserved Windows device names, `.git`/`.ssh` target paths, or `${HOME}` escapes outside allowlisted skill directories).
3. **Path-Derived Visibility Firewall:** Compute `eff_source` and `eff_audience` per §2.1 across projects, skill sources, targets, and Zone cloud/onboarding settings. Reject whenever `rank(eff_source) < rank(eff_audience)`, whenever a `local-only` project is nested inside a higher-visibility or Git project, or whenever `zone.local_root` sits inside a `public`/`commercial` project.
4. **Package & Receipt Cryptography (§4):** Verify every `skills[].skill_md_path` and `bundled_scripts[]` entry appears in `file_sha256`, verify skill names match their directory basename, verify `trusted_issuers` authorization for `entitlement-receipt.v1`, and verify Ed25519 signatures over exact domain-separated RFC 8785 JCS bytes.
5. **Zone Lock & Review Integrity (§6):** Enforce `<repo_id>/` prefix and case-folded uniqueness on `owned_files`, `git_worktree` presence for writers in `campaign_multi_agent`, `owner_seat in contributors`, `result_commit == target_revision`, numeric `min`/`max` bounds, non-self-clearance (`reviewer` and `reviewer_started_by` disjoint from `contributors`, `saw_other_verdicts == false`, `reviewed_revision == target_revision`), and status-to-disposition consistency.
6. **Profile Integrity (§5.2):** Enforce unique IDs, no node/trust ID overlap, resolvable edges and `domain_id` in `knowledge-graph.v2`; enforce unique IDs, resolvable `evidence[].source_id`, and zero holdout contamination (`sources[].project_family` disjoint from `holdout_families`) in `cognition-profile.v1`; enforce that `profile_status: "confirmed"` requires at least one confirmed entry and zero unconfirmed entries marked active without confirmation metadata.
