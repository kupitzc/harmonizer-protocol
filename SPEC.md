# Harmonizer Protocol Specification (`v0.1-rfc` · Milestone 1)

**Status**  Working draft, M1 inspection profile `0.1.0a5.post1`

**License**  Apache-2.0

**Normative Language:** The key words `MUST`, `MUST NOT`, `REQUIRED`, `SHALL`, `SHALL NOT`, `SHOULD`, `SHOULD NOT`, `RECOMMENDED`, `MAY`, and `OPTIONAL` in this document are to be interpreted as described in BCP 14 (RFC 2119 and RFC 8174) when, and only when, they appear in all capitals.

---

## How to read this draft

This is a project working draft. The reference implementation ships one command, `hzm check`. It compares declarations and, in workspace mode, selected local evidence. The proposed rectifier, provider integrations, lock coordinator, signing service and cloud mirroring remain design requirements for future components. M1 does not control a process, log in, acquire a lock, launch a server, authorize a release or synchronize content. The numbered components below are internal to this protocol.

A result applies only to its requested scope. `--skip-disk` reads the named documents and leaves workspace evidence unchecked. A workspace check requires an accessible root. An error gives FAIL (exit 1), incomplete evidence without an error gives UNKNOWN (3) and satisfaction of the selected checks gives PASS (0). Invalid CLI usage exits 2. In every case `release_authorized` is false when a report is produced. [Local evidence and migration](docs/DISK.md) defines the supported trust, Git and filesystem profile. M1 keeps the seven existing schema identifiers and tightens some draft constraints. Pin a revision when checking historical evidence.

An informative future [source-bounded derivative publishing profile](docs/proposals/HZP-0002-source-bounded-derivation.md) separates provenance, citation fidelity, content constraints, and exact-version human review from structural validation. It does not change Milestone 1 checker behavior.

## 1. Purpose, Scope, and Relationship to Existing Standards

Harmonizer Protocol defines a **user-owned, local-first, platform-agnostic control plane** for coordinating AI agents, skills, tools, repositories, storage, human profiles, and software entitlements across competing AI providers and storefronts.

### 1.0 Working model (informative)

This subsection is informative and adds no requirements. A Harmonizer workspace exists to improve **one shared informational matrix**:

- **Rows** are topics. **Tiers** are resolutions of the same topic, for example a quick take, a long read, a working paper, and a bridge to outside references.
- Each cell has a coordinate within a given edition (row · tier), a review status, and per-version approval counts from humans and models.
- Seats can refer to a coordinate within that edition. When row order changes, resolve the source ID and version again. Their work changes cells: correcting them, linking them, raising their status, or filling a missing one.

The visibility lattice (§2) decides which cells and skills may reach which audiences. The manifest and rectifier (§3) instantiate skills into agent targets. The Zone (§6) carries handoffs between seats.

Deployments typically give each skill source a `layer` and order the layers by dependency: a source names or relies only on sources at its own layer or below, and the more private layers sit higher. §2's path-derived rule then decides where each layer may be instantiated. An onboarding pack is the allow-listed subset that a seat without disk access receives.

### 1.1 Design Principles
1. **Relationships to existing formats and protocols**
   - **Skill packaging:** Agent Skills (`SKILL.md`, `agentskills.io` — lowercase alphanumeric hyphenated names `^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}$` matching their parent directory, supporting arbitrary roots and nested scripts).
   - **Tool connectivity and authorization**. M1 checks MCP configuration metadata. Its conservative HTTP profile requires HTTPS and the exact endpoint or a same-origin segment ancestor for the resource indicator. Credentials, path escapes, query strings, fragments and a simultaneous stdio command are rejected. Stdio entries omit HTTP metadata and scopes. Any future HTTP client needs a separately tested [MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) implementation, including the applicable OAuth 2.1 draft profile, PKCE, RFC 8707 and RFC 9728.
   - **Version control**. Inspect repository-local Git metadata with Dulwich, including HTTPS and standard SSH remotes such as `git@host:org/repo.git`. The checker never invokes Git or installs hooks.
   - **Cryptography:** Ed25519 signatures (RFC 8032), `did:key` Ed25519 public keys (`z6Mk...`), SHA-256 digests, and RFC 8785 JSON Canonicalization Scheme (JCS).
   - **Cloud storage metadata**. A remote transport requires an explicit destination. The `rclone` profile requires a named remote and a safe relative subpath. A future mirror is a read-only snapshot for remote seats.
2. **Human Final Clearance & Honest Trust Boundaries:** Final clearance for preparing or executing any **public-facing, published, or commercial/selling operation** `MUST` belong to the human lead. In `v0.1`, local JSON mission/review records and OS-keyring credentials on a shared single-user workstation are **cooperative integrity records**, not cryptographic isolation against a local agent running as the same OS user (see [`SECURITY.md`](SECURITY.md)). Hardware-present cryptographic clearance (passkey tap / YubiKey) and OS-user/container sandboxing are required for true adversarial isolation.
3. **Path-derived visibility**. Explicit labels may only tighten the rules that apply to the declared hierarchy. Disk inspection checks additional evidence under a stable filesystem assumption. Enforce real access with separate host permissions.
4. **Honest Cryptography (No Fake DRM):** Plain-text `SKILL.md` instructions cannot be DRM-protected against a holder who can read them. Harmonizer uses cryptography for **tamper-evident provenance**, **offline grant checks** and **local diagnostics of unsafe routes**. Offline seat limits are explicitly honor-system compliance metadata.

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

### 2.1 Monotonic Flow Invariant (Bidirectional Path-Derived)
Let $\text{rank}(\text{local-only}) = 0 < \text{rank}(\text{private}) = 1 < \text{rank}(\text{commercial}) = 2 < \text{rank}(\text{public}) = 3$.

Define **path overlap** between normalized relative paths $a$ and $b$ bidirectionally:
$$\text{overlaps}(a, b) \iff \text{contains}(a, b) \lor \text{contains}(b, a).$$
Restrictive overlap checks normalize Unicode to NFC and apply case folding per segment. An exemption from a fallback policy requires a containing path with exact spelling.

For any workspace manifest:
1. **Effective Source Tier (`eff_source`):** For a skill source $s$, evaluate every path $q \in \{s.\text{path}\} \cup \{s.\text{path}/\text{skill} : \text{skill} \in s.\text{skills}\}$. Let $P_{\text{src}}$ be the set of all projects $p$ where $\text{overlaps}(p.\text{path}, q)$ for any such $q$. Then:
   $$\text{rank}(\text{eff\_source}) = \min\big(\{\text{rank}(s.\text{visibility})\} \cup \{\text{rank}(p.\text{visibility}) : p \in P_{\text{src}}\}\big).$$
   A label on a source `MAY` tighten its effective tier, but `MUST NOT` loosen (declassify) any path overlapping a stricter project: if $\exists p \in P_{\text{src}}$ with $\text{rank}(s.\text{visibility}) > \text{rank}(p.\text{visibility})$, validation `MUST` fail.
2. **Workspace Root Fallback (`workspace_root`) & Effective Target Audience (`eff_audience`):**
   - A manifest `MAY` declare `workspace_root: { git_repo, default_visibility }` describing the workspace root folder (`.`):
     - When `workspace_root.git_repo == true`, the workspace root IS a real Git repository and is evaluated as a declared Git project at `.` (full strict nesting, Git/`local-only` quarantine, and source/target overlap rules apply).
     - A non-Git root supplies a fallback audience. It does not act as a project for nesting or Git quarantine.
   - For a workspace target, take the maximum rank of its declared audience and every project overlapping the target or any of its included skill directories. If no project fully contains the target, include the non-Git root default in that maximum. A project nested inside the target cannot waive protection over the remaining paths. A target with no containing project and no root default fails declaration validation.
   - An allow-listed `${HOME}` path uses its declared audience in static checks. Disk inspection needs an explicit `--home-root` to inspect that destination. An absent home root leaves the affected check UNKNOWN.
     - Mislabeling a target overlapping a `public` repo as `audience: "private"` `MUST NOT` bypass the firewall.
3. **Copy Rule:** Copying `source` to `target` is **REJECTED** whenever:
   $$\text{rank}(\text{eff\_source}) < \text{rank}(\text{eff\_audience}).$$
4. **Project nesting, disk evidence and Zone containment**
   - **No stricter-inside-looser nesting:** For any two distinct projects $p_{\text{parent}}$ and $p_{\text{child}}$ (including `workspace_root` only when `git_repo == true`) where $\text{contains}(p_{\text{parent}}.\text{path}, p_{\text{child}}.\text{path})$: if $\text{rank}(p_{\text{child}}.\text{visibility}) < \text{rank}(p_{\text{parent}}.\text{visibility})$, validation `MUST` fail.
   - **Strict `local-only` Git quarantine:** No `local-only` project `MAY` overlap any Git-backed project (`git_repo == true`) in **either** direction (neither `local-only` inside a Git project nor a Git project inside a `local-only` project).
   - **Real Disk Inspection (`hzm check`):** A live runtime implementing `hzm check` `MUST` inspect the filesystem for actual `.git` directories and configured Git remotes rather than blindly trusting a manifest's `git_repo: false` declaration (including verifying that a non-Git `workspace_root` truly has no `.git` directory).
   - Disk inspection checks Git ancestry above the workspace for local-only projects and sources. An uncovered source with a higher rank under a local-only fallback requires a containing project. The supported local Git layouts and the handling of unknown metadata appear in [the inspection profile](docs/DISK.md#filesystem-and-git).
   - **Zone Local Root (`zone.local_root`):** Evaluate bidirectional overlap against **both** all declared projects $P_{\text{zone}}$ **and** all declared skill sources $S_{\text{zone}}$ (checking each source's `path` and `path/<skill>`):
     - `zone.local_root` `MUST NOT` overlap any `public` or `commercial` project.
     - Whenever `zone.storage_adapter != "none"`, the Zone needs a fully containing project or a non-Git root default. The following conditions apply.
       - `zone.local_root` `MUST NOT` overlap any `local-only` project OR any skill source with $\text{rank}(\text{eff\_source}) = 0$ (`local-only`).
       - For every $p \in P_{\text{zone}}$, $\text{rank}(p.\text{visibility}) \ge \text{rank}(\text{zone.cloud\_audience})$ `MUST` hold.
       - For every $s \in S_{\text{zone}}$, $\text{rank}(\text{eff\_source}(s)) \ge \text{rank}(\text{zone.cloud\_audience})$ `MUST` hold.
       - Unless a declared project **fully contains** `zone.local_root` ($\exists p \in P_{\text{zone}}$ such that $\text{contains}(p.\text{path}, \text{zone.local\_root})$), whenever `workspace_root` is declared with `git_repo == false`, `workspace_root.default_visibility` `MUST NOT` be `local-only` and `MUST` satisfy $\text{rank}(\text{default\_visibility}) \ge \text{rank}(\text{zone.cloud\_audience})$. (A project or skill source merely nested *inside* `zone.local_root` does not disable the workspace root's protection over the Zone's remaining files.)
   - **Zone Onboarding Pack (`zone.onboarding_pack_path`):** `zone.onboarding_include_sources` `MUST` be an explicit **allow-list**. Whenever `zone.storage_adapter != "none"`, every included source `MUST` satisfy $\text{rank}(\text{eff\_source}) \ge \text{rank}(\text{zone.cloud\_audience})$. Whenever `zone.onboarding_pack_path` is non-null, it `MUST` pass all writable target-path safety rules (§3.1) AND its path-derived effective audience across overlapping projects (falling back to non-Git `workspace_root.default_visibility` when no project overlaps) `MUST` satisfy $\text{rank}(\text{eff\_source}) \ge \text{rank}(\text{eff\_pack\_audience})$ for every source in `onboarding_include_sources`.
   - A non-null onboarding path needs a known audience. During inspection its containing-project requirement follows the target rule above. A target overlapping the Zone inherits the applicable mirror and redistribution restrictions.
   - No implicit "Sanitization Transform" bypass exists in `v0.1`. Any sanitization step produces a separate, newly validated source artifact with its own explicit manifest entry.

---

## 3. Declarative Workspace Manifest & Rectifier (Layer 4)

Schema: [`schemas/workspace-manifest.v1.schema.json`](schemas/workspace-manifest.v1.schema.json) (`schema_version: "harmonizer.workspace.v1"`).

### 3.1 Path Canonicalization, Symlink Safety & Execution Boundaries
Every path in a manifest `MUST` be validated **both** structurally and via **canonicalize-then-contain at time of use** under a stable filesystem. The M1 checker rejects link components and reparse points in inspected paths. It does not certify every platform alias or race. Future writers must revalidate at time of use.
- Reject any ASCII control character (`0x00`–`0x1F`, `0x7F`), newline (`\r`, `\n`), colon (`:`), backslash (`\`), `..` segment, trailing dots or spaces on any path segment, or Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, with or without extensions).
- **Writable Target-Path Rules:** Apply to **every** path that a tool writes (`agent_targets[].path`, `zone.local_root`, and `zone.onboarding_pack_path`): reject `.git` or `.ssh` anywhere in the path, and reject writing directly to the workspace root (`.`). (`projects[].path` `MAY` be `"."` when the workspace root itself is a single Git repository.)
- `${HOME}/...` target paths `MUST` be confined strictly to recognized agent skill directories: `${HOME}/.claude/skills`, `${HOME}/.agents/skills`, `${HOME}/.codex/skills`, `${HOME}/.cursor/skills`, or `${HOME}/.gemini/skills` (and subdirectories beneath them).
- **Symlink Escape Rejection & Post-Sync Parity (`hzm rectify`):** During synchronization (whether `mirror_copy` or `symlink`), the Rectifier `MUST` reject any symlink inside a source or target whose resolved canonical path escapes its authorized source or target root, and `MUST` verify SHA-256 parity across every synced file immediately after writing.
- `agent_targets[].include_sources` is **REQUIRED** (an explicit allow-list; omitting it is invalid).
- **Out-of-Band Command Approval Rule (`hzm check` NEVER Executes Commands):**
  - **`hzm check` is strictly read-only and `MUST NEVER` execute any `projects[].verify_cmd` or `mcp_servers[].command`.**
  - A manifest `MUST NOT` contain self-approving command hashes. When a future execution command (`hzm verify` or MCP launcher) runs a manifest command, human approvals `MUST` be stored in a **local, uncommitted user-state file outside the synced workspace** (e.g., OS local user app-data / `${XDG_STATE_HOME}/harmonizer/approvals.json`), keyed by canonical manifest path, entry ID, and command SHA-256, and re-prompted on any change.
- **No Unmanaged Overwrite:** The Rectifier `MUST NOT` overwrite any existing skill directory in a target that is not recorded in that target's bridge manifest.

---

## 4. Provenance, Licensing & Offline Entitlements (Layer 3)

### 4.1 Signed Skill Package Manifest (`harmonizer-package.json`)
Schema: [`schemas/skill-package.v1.schema.json`](schemas/skill-package.v1.schema.json) (`schema_version: "harmonizer.skill_package.v1"`).

- Wraps one or more `agentskills.io` skill directories (any relative root path; skill `name` `MUST` match its parent directory basename and follow `^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,63}$`; nested files under `scripts/` are permitted).
- `file_sha256` `MUST` list every file inside the package directory **except** `harmonizer-package.json` itself, with no case-colliding relative paths (e.g., `LICENSE` and `license`). A runtime verifying a package on disk `MUST` fail if any extra unlisted file exists inside the package directory or if any listed file's SHA-256 mismatches.
- `license.spdx_id` accepts standard SPDX license identifiers or expressions (e.g., `Apache-2.0`, `MIT OR Apache-2.0`, `LicenseRef-Proprietary`). Commercial packages (`license_tier: "commercial"`) `MUST` declare `visibility` in `["commercial", "private"]`, `redistribution` in `["none", "internal_team"]` (never `"allowed"`), and a non-null `entitlement_receipt_path` when referenced as a `signed_package` source in a workspace manifest. Open/free `signed_package` sources `MAY` omit `entitlement_receipt_path` (`null`).
- **Local Trusted-Publisher Pinning (Fail-Closed `UNTRUSTED`):** A workspace manifest's `trusted_publishers` list maps each authorized `publisher_did` (`did:key:z6Mk...`) to the exact `allowed_packages` it may sign. Package verification `MUST` fail closed with **`UNTRUSTED`** whenever no `trusted_publishers` list is provided or `provenance.publisher_did` is not authorized for `package_id` (preventing attacker key-swap re-signing).
- **Exact Signed Bytes (Domain-Separated RFC 8785 JCS):**
  1. Parse JSON with **strict duplicate-key rejection** and **strict rejection of `NaN` / `Infinity` / `-Infinity`**. Signed payloads `MUST NOT` contain floating-point numbers (all numeric fields in `v0.1` signed payloads are integers, avoiding IEEE-754 serialization ambiguity).
  2. Deep-copy the manifest and remove `provenance.signature`.
  3. Serialize the copy with RFC 8785 JCS (`UTF-8`, no insignificant whitespace, object keys sorted by **UTF-16 code unit order** per RFC 8785 §3.2.3).
  4. Prefix the UTF-8 domain label `b"harmonizer-protocol:skill-package:v1\n"` to the JCS bytes.
  5. Sign/verify those exact bytes using Ed25519 with the 32-byte public key decoded from `provenance.publisher_did` (`did:key:z6Mk...`, multicodec prefix `0xed01` + base58btc).
- **Rollback Protection:** Implementations tracking installed versions `SHOULD` reject downgrading to a lower SemVer `version` or an earlier `signed_utc` from the same `publisher_did` unless explicitly forced by the human.

A signed source needs an independently provisioned detached policy for a full workspace PASS. Without the detached policy the trust stage is UNKNOWN, even if the declared signer lists authorize valid signatures. A mismatched policy or failed signature is an error. Each package pin binds the source ID to its package ID, version, publisher and SHA-256 of the complete raw signed manifest. Validate the requested skill names against the signed inventory and reject broader source labels, missing mandatory files, unlisted files and normalized collisions. The signed license controls whether a commercial receipt is required. A declared receipt on an unsigned source fails. See [owner policy](docs/DISK.md#independent-policy-for-signed-sources).

### 4.2 Portable Offline Entitlement Receipt
Schema: [`schemas/entitlement-receipt.v1.schema.json`](schemas/entitlement-receipt.v1.schema.json) (`schema_version: "harmonizer.entitlement.v1"`).

- **Local Trusted-Issuer Pinning (Fail-Closed `UNTRUSTED`, Zero Network Calls):** Verification is 100% offline. Both `issuer.did` and `holder_did` `MUST` be Ed25519 `did:key` (`z6Mk...`) identifiers in `v0.1` (`did:web` is excluded from `v0.1` to preserve offline determinism). A workspace manifest's `trusted_issuers` list maps each authorized `issuer_did` to the exact `allowed_packages` it is permitted to license. Verification `MUST` fail closed with **`UNTRUSTED`** whenever no `trusted_issuers` list is provided or `issuer.did` is not authorized for `grant.package_id`.
- **Authorization and time**. Bind the receipt holder to the workspace owner, the grant to the signed package ID, and the installed version to the granted range. Require `issued_utc <= now_utc` and either no expiry or `now_utc < expires_utc`. The stricter package and receipt redistribution limit applies. A personal commercial grant forbids redistribution through shared or Git-backed routes. A verified document alone cannot establish current possession or authority to publish.
- **Versions**. Package versions follow SemVer 2.0. Ranges use a restricted npm comparator set, evaluated by python-semanticversion. Accept a lone `*` or up to eight full versions separated by one ASCII space with optional `^`, `~`, `>`, `>=`, `<` or `<=` prefixes. For example, `>=1.0.0 <2.0.0`. Limit the range to 64 characters and exclude commas, OR, abbreviated versions and comparator build metadata. Semantic validation supplements the schema length checks for both ranges and SPDX expressions.
- **Exact Signed Bytes (Domain-Separated RFC 8785 JCS):**
  1. Parse JSON with **strict duplicate-key rejection** and **strict rejection of `NaN` / `Infinity` / `-Infinity` / floats**.
  2. Deep-copy the receipt and remove `proof.signature`.
  3. Serialize with RFC 8785 JCS (`UTF-8`, UTF-16 code-unit key sort).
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

- Declares non-secret metadata: `human_did` (`did:key:z6Mk...`), `auth_methods` (`os_keyring`, `oidc_provider`, or `hardware_token_ref` metadata), `seats` (declaring each seat's `hosting`: `"local"` or `"hosted"`), `provider_bindings` (`llm_api`, `mcp_oauth21`, `git`, `cloud_storage`, `storefront`), and `profile_boundaries`.
- Strictly `visibility: "local-only"`. `MUST NEVER` contain raw secrets, private keys, URL credentials (`user:pass@`), or consumer web-session cookies.
- **Explicit Cloud-Model Exposure Consent & Strictest-Wins Precedence:** Reading a `local-only` profile with a hosted cloud LLM transmits its contents to that provider. Every `profile_boundaries` entry and every profile file `MUST` declare `model_exposure`:
  - `"local_model_only"` — only seats declared with `hosting: "local"` in `seats` may be listed in `authorized_seats` or read the profile. Listing any `"hosted"` (or unregistered) seat under `"local_model_only"` `MUST` fail validation.
  - `"hosted_model_allowed"` — the human explicitly consented for the listed `authorized_seats` to ingest the profile into their hosted model contexts.
  - **Strictest-Wins Precedence:** When both `human-identity-boundary.v1` and a profile file (`knowledge-graph.v2` or `cognition-profile.v1`) declare `model_exposure`, the stricter setting (`"local_model_only"`) `ALWAYS` wins.

The reference CLI accepts repeated `--seat ID` options. It checks exact ID membership against the validated identity document supplied as the primary input or through `--identity`. Missing identity evidence yields UNKNOWN and an undeclared ID yields FAIL. This optional lookup checks registration only. It leaves the seven existing schemas unchanged.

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

M1 checks supplied lock documents. It detects duplicate mission IDs and colliding normalized claims among locks supplied together, without acquiring or verifying live locks. Use full 40- or 64-character lowercase hexadecimal Git object IDs for non-null `base_commit` and `result_commit`. Resolve prior abbreviated IDs from the original repository. The examples use synthetic IDs. A failed criterion requires REJECTED and M1 accepts only cooperative clearance records.

### 6.1 Operating Modes & Single-Coordinator Locking
- **Three Modes:** `fast_solo` (zero Zone ceremony; report `"tested"`), `audit_prep` (bounded Zone packet + required independent review), and `campaign_multi_agent` (multi-seat Builder / Auditor / Third-Man coordination).
- **Single Local Lock Coordinator:** Atomic locks exist **strictly on one local coordinator host** (using an atomic OS lock on the local Zone registry). Cloud mirrors of The Zone (Google Drive, Dropbox, OneDrive via `rclone` or native CLI) are **read-only snapshots** for remote/web seats and `MUST NOT` be treated as distributed lock servers.
- **Canonical `owned_files`:** Every path in `owned_files` `MUST` be formatted as `<repo_id>/<relative_path>` (matching the mission's `repo_id`), with no duplicate paths after path normalization and case-folding (e.g., `A.md`, `a.md`, and `./a.md` collide and `MUST` be rejected).
- **Worktree Isolation:** In `campaign_multi_agent` mode, **any** seat claiming non-empty `owned_files` (regardless of `owner_role`) `MUST` declare a non-null `git_worktree`.

### 6.2 Cooperative Review & Human Final Clearance Integrity
- `owner_seat` `MUST` appear in `review_contract.contributors` whenever `review_contract` is present.
- `status: "ready_for_human"` `MUST` have a non-null `result_commit` AND a non-null `review_contract.record` with `disposition: "READY_FOR_HUMAN"`.
- `status: "closed"` in `audit_prep` or `campaign_multi_agent` mode `MUST` have a non-null `review_contract.record` with `disposition: "READY_FOR_HUMAN"` (never `null`, `PENDING`, or `REJECTED`).
- `human_final_clearance.approved_by_human: true` `MUST` have a non-null `cleared_utc` AND a non-null `review_contract.record` with `disposition: "READY_FOR_HUMAN"` (never `REJECTED` or `PENDING`).
- If `result_commit` and `review_contract.target_revision` are both present, they `MUST` match.
- For every criterion defining numeric `min` and/or `max` bounds: `min`, `max`, and `observed` `MUST` be finite JSON numbers (no `NaN` or `Infinity`), `min <= max` `MUST` hold; `outcome: "met"` requires a finite numeric `observed` satisfying `min <= observed <= max`; an out-of-range `observed` `MUST` be `outcome: "not_met"`.
- `human_final_clearance.required` is pinned to `true` for all Zone review contracts. As documented in [`SECURITY.md`](SECURITY.md), in `v0.1` this JSON field is a **cooperative audit record** (not cryptographic protection against a local agent sharing the same OS user account) unless signed with a hardware-present human key (`v0.2+`).

---

## 7. Mandatory Conformance & Companion Semantic Checks

Conformant Harmonizer validators `MUST` execute all applicable checks for the supplied document types and scope in addition to Draft 2020-12 JSON Schema validation **with format assertion enabled** (never annotation-only), **strict duplicate-key rejection**, and **strict rejection of non-finite JSON numbers (`NaN`, `Infinity`, `-Infinity`)** at parse time:

The bundled JSON reader bounds files at 4 MiB, depth at 48, collection size at 4,096, strings at 131,072 characters, and each workspace project, target, skill-source and MCP server list at 256 entries. Reject isolated surrogates and integers outside ±(2^53−1). Signed records forbid floats and use RFC 8785 via rfc8785, with canonical padded or unpadded base64url signatures. Companion relationships can only be checked for the files actually supplied.

1. **Defense-in-Depth Secret & Machine-Path Checks (Zero-Echo Errors & No Crash Leaks):** Heuristically scan strings and object keys (including URLs for `user:pass@` userinfo and MCP `command` arrays) for common secret prefixes (`sk-`, `sk-ant-`, `sk-proj-`, `ghp_`, `gho_`, `github_pat_`, `glpat-`, `xoxb-`, `AKIA`, `AIza`, PEM private-key blocks, Bearer tokens) and hardcoded personal machine paths (case-insensitive `c:\users\`, `/Users/`, `/home/`). **Zero-Echo Invariant:** ALL parse, JSON Schema, secret, and semantic error messages `MUST` report schema-declared field paths and rule names only — masking any non-schema key (such as map keys in `file_sha256`, unknown keys, or duplicate keys) and `MUST NEVER` echo raw user-supplied values. Validators `MUST` stop before running semantic checks whenever JSON Schema validation fails (after still completing the zero-echo secret/path scan) and `MUST NEVER` surface raw exception tracebacks or `KeyError` values containing user input.
2. **Strict Path Safety:** Enforce §3.1 segment rules across all path fields, apply writable target-path rules (no `.git`, `.ssh`, or `.`) to `agent_targets[].path`, `zone.local_root`, and `zone.onboarding_pack_path`, and confine `${HOME}` targets to allowlisted agent skill directories. Reject duplicate IDs within each of `projects`, `skill_sources`, `agent_targets`, `mcp_servers`, `trusted_publishers`, and `trusted_issuers`.
3. **Bidirectional Path-Derived Visibility Firewall:** Enforce §2.1 across projects, skill sources (including `source.path/<skill>`), targets (including `target.path/<skill>`), `zone.local_root`, and `zone.onboarding_pack_path`. Reject workspace targets with undeclared audiences, upward source relabeling, stricter-inside-looser project nesting, any Git/`local-only` overlap in either direction, any `local-only` overlap with a cloud-synced Zone, and any `rank(eff_source) < rank(eff_audience)`.
4. **Package & Receipt Cryptography (§4):** Fail closed with **`UNTRUSTED`** whenever `trusted_publishers` (for `skill-package.v1`) or `trusted_issuers` (for `entitlement-receipt.v1`) is omitted or does not authorize the signer for `package_id`. Reject case-colliding `file_sha256` keys and `harmonizer-package.json` self-hashing; verify every `skills[].skill_md_path` and `bundled_scripts[]` entry appears in `file_sha256`; verify skill names match their directory basename; enforce receipt `expires_utc` and SemVer `version_range`; verify Ed25519 signatures over exact domain-separated RFC 8785 JCS bytes (UTF-16 key sort, no floats).
5. **Identity & Model Exposure (§5.1):** Reject duplicate `seats[].id`, unknown seats in `profile_boundaries.*.authorized_seats`, and any `hosting: "hosted"` seat listed under `model_exposure: "local_model_only"`. Apply strictest-wins precedence across identity boundary and profile files.
6. **Zone Lock & Review Integrity (§6):** Enforce `<repo_id>/` prefix and case-folded uniqueness on `owned_files`, `git_worktree` presence for any seat with non-empty `owned_files` in `campaign_multi_agent`, `owner_seat in contributors`, `result_commit == target_revision`, non-null `result_commit` for `ready_for_human`, finite numeric `min`/`max` bounds, non-self-clearance, and strict status/clearance/disposition consistency.
7. **Profile Integrity (§5.2):** Enforce unique IDs, no node/trust ID overlap, resolvable edges and `domain_id` in `knowledge-graph.v2`; enforce unique IDs, resolvable `evidence[].source_id`, and zero holdout contamination (`sources[].project_family` disjoint from `holdout_families`) in `cognition-profile.v1`; enforce that `profile_status: "confirmed"` requires at least one confirmed entry AND **zero** `pending` or `rejected` entries across all nodes, `taken_on_trust`, or patterns.

## Public cockpit exports and project guides

A public cockpit implementation distributes reusable behavior and synthetic examples. A deployment's populated profiles, message history, project corpus and guide bindings belong to the operator. A public source export SHOULD start from an explicit file inventory in a separate history. Before release, check the complete history of the intended branches and tags as well as package contents.

The optional [project guide format](docs/PROJECT_CALLS.md#portable-guide-verification) lets a reader verify an operator-selected project description and usage guide at one pinned revision. An interoperable receiver can verify these byte digests without enrolling the project, contacting a model or executing instructions in the documents.
