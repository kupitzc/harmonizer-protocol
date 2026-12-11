# Harmonizer Protocol

> **Status:** Working Draft `v0.1-rfc` (Milestone 0 — R02 Gate 0 Repair, pending Claude delta recheck before Milestone 1 `hzm` CLI implementation).  
> **License:** [Apache-2.0](LICENSE) · **Author:** Colin N. Kupitz (`kupitzc@gmail.com`)

**Harmonizer Protocol** is an open, vendor-neutral specification for **human-owned, cross-platform AI agent workspace rectification, privacy/IP boundary enforcement, signed skill provenance & offline entitlement receipts, cooperative multi-seat coordination ("The Zone"), and portable human profile schemas.**

Harmonizer Protocol wraps existing open standards (`agentskills.io` `SKILL.md`, MCP + OAuth 2.1, Git, Ed25519 / RFC 8785 JCS, OIDC, `rclone`) rather than forking them.

---

## Architecture (5 Layers)

```text
Layer 5 · THE ZONE (Multi-Seat Coordination & Handoff)
          Single local lock coordinator · Sibling git worktrees · Blind review contracts
          Allow-listed onboarding packs · Read-only cloud mirrors (rclone / native CLI)

Layer 4 · RECTIFIER & PRIVACY FIREWALL
          One declarative workspace manifest -> deterministic sync to agent targets & MCP configs
          Path-derived visibility lattice: local-only < private < commercial < public (labels tighten only)

Layer 3 · PROVENANCE, LICENSING & OFFLINE ENTITLEMENT RECEIPTS
          Ed25519-signed skill manifests (domain-separated RFC 8785 JCS + SHA-256 over all package files)
          Portable offline Entitlement Receipts verified against local trusted-issuer mappings (no DRM)

Layer 2 · HUMAN IDENTITY & PORTABLE PROFILE BOUNDARIES
          Human Ed25519 root did:key + OS-keyring/OIDC broker metadata (honest OS trust boundary)
          Open schemas for Knowledge Graphs (v2) & Cognition Profiles (v1) with explicit confirmation
          & local_model_only vs. hosted_model_allowed consent

Layer 1 · EXISTING OPEN FOUNDATIONS (Wrapped, Never Forked)
          Agent Skills (agentskills.io) · MCP + OAuth 2.1 · Git · Ed25519 / RFC 8785 JCS · OIDC · rclone
```

---

## What Is In Milestone 0 & Milestone 1 (`v0.1-rfc` + Read-Only `hzm check`)

- [`SPEC.md`](SPEC.md) — Normative RFC specification (`v0.1-rfc`, RFC 2119 / RFC 8174).
- [`SECURITY.md`](SECURITY.md) — Explicit threat model, honest OS-process trust boundary, and hard non-goals.
- [`schemas/`](schemas/) — Seven Draft 2020-12 JSON Schemas (loaded locally — zero network fetches at runtime):
  1. `workspace-manifest.v1.schema.json`
  2. `skill-package.v1.schema.json`
  3. `entitlement-receipt.v1.schema.json`
  4. `zone-mission-lock.v1.schema.json`
  5. `human-identity-boundary.v1.schema.json`
  6. `knowledge-graph.v2.schema.json`
  7. `cognition-profile.v1.schema.json`
- [`src/harmonizer_protocol/`](src/harmonizer_protocol/) — Reference Python 3.11+ validator, read-only filesystem inspector, and **`hzm check`** CLI (never writes files, never executes manifest commands, never spawns subprocesses).
- [`examples/`](examples/) — Clean-room valid examples, real Ed25519 signed test vectors, and targeted adversarial invalid fixtures for **every** schema.
- [`tests/`](tests/) — Draft 2020-12 metaschema, format-asserting validation, duplicate-key & non-finite number rejection, real Ed25519 verification, `SPEC.md §7` semantic invariants, and end-to-end `hzm check` CLI disk tests.

---

## Verify Locally

```bash
uv sync
uv run hzm check examples/valid/workspace-manifest.json --skip-disk
uv run pytest -v
uv run ruff check src tests
```

> **`hzm check` is strictly read-only:** it never modifies files, never executes `projects[].verify_cmd` or `mcp_servers[].command`, and never spawns external subprocesses.

---

## Roadmap

- **Milestone 0 (Cleared for `hzm check`):** Open RFC specification, honest threat model, 7 Draft 2020-12 JSON Schemas, real Ed25519 signed vectors, and independent Gate 0 audit (R01–R04).
- **Milestone 1 (In Progress — Read-Only `hzm check`):** Reference Python 3.11+ read-only `hzm check` CLI (schema, bidirectional firewall, real `.git` quarantine, symlink escape, signed package SHA-256 parity, offline receipts, and strictest-wins `model_exposure`). `hzm rectify`, signing, and cloud sync remain unshipped until separately audited and approved.
- **Milestone 2 (`v0.2+`):** `hzm rectify` with out-of-band command approval store, hardware-present signing (WebAuthn/FIDO2 passkey tap or YubiKey) for cryptographic human clearance, and companion **Harmonizer Cockpit** distribution.
