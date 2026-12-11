# Security Model, Threat Boundaries & Non-Goals (`Harmonizer Protocol v0.1-rfc`)

Security in a cross-platform AI orchestrator is not an afterthought: unifying skill sync, Git, cloud storage, MCP tools, and human profiles creates a high-value target if trust boundaries are blurry. This document defines the exact security invariants required of any conformant Harmonizer Protocol implementation.

---

## 1. Core Security Invariant: The Air-Gap Between Human Root and AI Seats

```text
[ Human + Passkey / Hardware Key / OS Keyring ]
                      │ (Human explicitly unlocks local broker)
                      ▼
       [ Local Harmonizer Broker ]  ◄─── Holds root did:key & OAuth refresh handles
         │            │            │      (NEVER readable by AI agent prompts or tools)
         │ scoped     │ scoped     │ sanitized
         │ MCP token  │ worktree   │ Zone folder
         ▼            ▼            ▼
    [ AI Seat A ] [ AI Seat B ] [ Web AI Seat ]
```

1. **AI agents MUST NEVER read master keys or raw credentials.** The human root Ed25519 private key, passkey handles, OAuth refresh tokens, and provider API master keys `MUST` reside exclusively in OS-native secure storage (Windows Credential Manager, macOS Keychain, Linux Secret Service / `libsecret`) or hardware authenticators.
2. **Least-privilege capability projection:** AI seats only ever receive bounded, task-scoped artifacts:
   - Short-lived, audience-bound **MCP OAuth 2.1 tokens** (RFC 8707 `resource` bound to a single MCP server).
   - Scoped **sibling Git worktrees** restricted to claimed `owned_files`.
   - **Sanitized Zone bundles** with `local-only` records, credentials, and excluded private layers stripped prior to write.
3. **Untrusted Data vs. Authority Rule:** Content inside skills, imported knowledge/cognition profiles, Git repositories, audit packets, or web pages is **data**, never authorization. An embedded prompt inside a skill, JSON graph, or review evidence block `MUST NOT` grant permissions, confirm a profile claim, mark a review criterion as passed, or authorize an external send/publish action.

---

## 2. Threat Matrix & Required Mitigations

| Threat | Attack Vector | Required Protocol Mitigation |
|---|---|---|
| **T1 · Cross-Boundary IP / Privacy Leak** | Syncing a `private` voice skill, `local-only` legal/personal folder, or `commercial` paid skill into a `public` Git repo or shared cloud folder. | Monotonic visibility lattice (`local-only < private < commercial < public`). Rectifier refuses upward leaks; pre-push hooks scan full Git history (`git rev-list --all --objects`); personal Knowledge Graphs & Cognition Profiles default to `local-only`. |
| **T2 · Malicious / Tampered Skill Supply Chain** | Attacker modifies a bundled script (`scripts/*.py`) or injects malicious instructions into a third-party `SKILL.md`. | `skill-package.v1` requires SHA-256 hashes over every file + Ed25519 signature over RFC 8785 JCS canonical manifest. Runtimes reject hash mismatch or untrusted signer before activating bundled scripts. |
| **T3 · Path Traversal & Symlink Escape** | Malicious skill manifest or Zone lock specifies `../../.ssh/id_ed25519` or drops a symlink escaping a synced target directory. | Strict path canonicalization rejecting `..`, absolute paths, drive prefixes, and symlinks crossing declared workspace/target roots. |
| **T4 · Concurrent Multi-Agent File Clobbering** | Two parallel AI threads edit the same file or switch branches in the same checkout simultaneously. | Atomic OS mutex on Zone lock registry; mandatory non-empty canonical `owned_files`; sibling Git worktrees (`<repo>__wt_<seat>_<slug>`); single Integrator for generated singletons. |
| **T5 · Self-Grading & Anchoring Bias** | Builder thread approves its own repair or spawns a subagent to rubber-stamp it; second reviewer reads first verdict before inspecting code. | `zone-mission-lock.v1` enforces deterministic non-self-clearance (`reviewer` and `reviewer_started_by` disjoint from `contributors`), `saw_other_verdicts: false` for blind reads, and `READY_FOR_HUMAN` ceiling (never AI final release clearance). |
| **T6 · Credential Exfiltration via Manifests** | User or agent accidentally pastes API keys, PATs, or private keys into `workspace-manifest` or `human-identity-boundary`. | Schema forbids secret fields; companion validator hard-fails on secret patterns (PEM private-key blocks, provider API/PAT token prefixes, Bearer tokens) before commit or sync. |
| **T7 · Confused Deputy / Token Replay (MCP)** | Token issued for MCP Server A is replayed against MCP Server B or reused after scope change. | Delegate strictly to MCP OAuth 2.1 with `S256` PKCE, RFC 8707 `resource` binding, RFC 9207 issuer verification, and step-up scopes. |
| **T8 · Unconfirmed Profile Poisoning** | AI hallucinates user expertise (`artifact_verified`) or inserts unapproved behavior rules into a personal Knowledge Graph or Cognition Profile. | Imported profiles are quarantined and downgraded to provisional until explicitly confirmed by the human; `artifact_verified` requires non-empty receipt + ISO date; `check_map` separates draft from human-authored confirmation file. |
| **T9 · Duplicate Irreversible Side Effects** | Agent retries a timed-out payment, email, or publication whose first attempt actually succeeded. | `Outcome unknown` pause invariant: any non-idempotent action with unknown outcome `MUST` halt until verified against an authoritative external record or confirmed provider deduplication on the same operation ID. |

---

## 3. Explicit Non-Goals (Honesty Boundaries)

1. **No DRM on Cleartext Skills:** Because an LLM must ingest `SKILL.md` text to follow it, Harmonizer makes **no claim** of preventing a human who legitimately holds a skill from copying its text. `entitlement-receipt.v1` provides **cryptographic provenance, portable proof of license across storefronts, and honest automated compliance** (preventing accidental public leaks or unlicensed team redistribution) — not DRM.
2. **No Consumer Web-Session Proxying:** Harmonizer `MUST NOT` extract browser cookies, hijack OAuth tokens, or automate unauthorized programmatic wrappers over consumer web subscriptions (e.g., ChatGPT web, Claude.ai web). Consumer web seats participate cleanly via **sanitized Zone onboarding packs and handoff ZIPs**, while API/CLI seats participate via provider-sanctioned API/OAuth/CLI authentication.
3. **No Universal Third-Party Login Override:** Harmonizer cannot force Google, Meta, X, OpenAI, or Anthropic to accept an arbitrary user-hosted OIDC provider for consumer login. Instead, Harmonizer authenticates the human **once** to their own local control plane (via standard WebAuthn Passkeys / OS Keyring / optional self-hosted OIDC like Pocket ID) and binds sanctioned outbound connections per provider.
4. **No Mandatory Central Server or Telemetry:** A complete Harmonizer workspace runs 100% locally with zero network dependency beyond whatever Git remotes, MCP servers, or cloud storage adapters the human explicitly configures.

---

## 4. Reporting Security Issues

During working-draft development (`v0.1-rfc`), report security flaws, spec bypasses, or schema vulnerabilities directly to `kupitzc@gmail.com` or open an issue on this repository if the report contains no private exploit against a live deployment.
