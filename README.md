# Harmonizer Protocol

> **Status:** Working Draft `v0.1-rfc` (Milestone 0 — Specification, Threat Model & JSON Schemas). Pending independent Gate 0 audit before reference CLI implementation (Milestone 1).  
> **License:** [Apache-2.0](LICENSE) · **Author:** Colin N. Kupitz (`kupitzc@gmail.com`)

**Harmonizer Protocol** is an open, vendor-neutral specification for **human-owned, cross-platform AI agent orchestration, workspace rectification, privacy/IP boundary enforcement, portable skill provenance & licensing, and multi-seat coordination ("The Zone").**

Modern AI tooling has already standardized two important pieces:
- **Agent Skills (`SKILL.md` / AAIF)** standardizes how procedural instructions are packaged.
- **Model Context Protocol (MCP + OAuth 2.1 / AAIF)** standardizes how agents call tools.

Yet everything *between* providers, storefronts, Git repositories, cloud folders, human profiles, and multiple concurrent AI models remains fragmented and rent-seeking. People end up duplicating skills across Claude Code, Codex, Gemini, Cursor, and web chats; accidentally leaking private notes or paid skills into public repositories; losing license portability across storefronts; and colliding when two agents edit the same project.

**Harmonizer Protocol wraps existing open standards (`SKILL.md`, MCP + OAuth 2.1, Git, WebAuthn/Passkeys, OIDC, OpenID4VP, Ed25519, `rclone`) into one coherent, local-first, zero-lock-in control plane.**

---

## Architecture (5 Layers)

```text
Layer 5 · THE ZONE (Multi-Seat Coordination & Handoff)
          Atomic file/singleton locks · Sibling git worktrees · Blind review contracts
          Sanitized onboarding packs · Pluggable storage (local, Google Drive, Dropbox, OneDrive via rclone/CLI)

Layer 4 · RECTIFIER & PRIVACY FIREWALL
          One declarative workspace manifest -> deterministic sync to every agent target & MCP config
          Strict visibility lattice: public | commercial | private | local-only (refuses cross-boundary leaks)

Layer 3 · PROVENANCE, LICENSING & ENTITLEMENT PROTOCOL
          Ed25519-signed skill package manifests (SHA-256 content hashes + SPDX / commercial terms)
          Portable offline-verifiable Entitlement Receipts (storefront-agnostic, zero phone-home DRM)

Layer 2 · HUMAN IDENTITY & COGNITIVE PROFILE BOUNDARIES
          Passkey (WebAuthn) / OS-Keyring human root + optional OIDC (Pocket ID / Authentik) + OpenID4VP hook
          Open portable schemas for personal Knowledge Graphs & Cognition Profiles (local-only/private by default)
          Hard capability isolation: AI seats NEVER read master keys or raw provider credentials

Layer 1 · EXISTING OPEN FOUNDATIONS (Wrapped, Never Forked)
          Agent Skills (SKILL.md) · MCP + OAuth 2.1 · Git · WebAuthn / OIDC / OpenID4VP · Ed25519 · rclone
```

---

## What Is In Milestone 0

- [`SPEC.md`](SPEC.md) — Normative RFC specification (`v0.1-rfc`) covering all five layers, canonical path rules, visibility firewall lattice, cryptographic signing/receipt verification, Zone locking/worktree isolation, and identity/profile boundaries.
- [`SECURITY.md`](SECURITY.md) — Explicit threat model, trust boundaries, credential isolation invariants, and hard non-goals (including why Markdown cannot be DRM'd and why consumer web subscriptions are never proxied).
- [`schemas/`](schemas/) — Seven Draft 2020-12 JSON Schemas:
  1. `workspace-manifest.v1.schema.json`
  2. `skill-package.v1.schema.json`
  3. `entitlement-receipt.v1.schema.json`
  4. `zone-mission-lock.v1.schema.json`
  5. `human-identity-boundary.v1.schema.json`
  6. `knowledge-graph.v1.schema.json`
  7. `cognition-profile.v1.schema.json`
- [`examples/`](examples/) — Valid reference fixtures and adversarial invalid fixtures for every schema.
- [`tests/test_schemas.py`](tests/test_schemas.py) — Automated Draft 2020-12 metaschema, format, and companion semantic-invariant verification suite.

---

## Verify Locally

```bash
uv run pytest -v
uv run ruff check tests
```

---

## Roadmap

- **Milestone 0 (Current):** Open RFC specification, threat model, 7 Draft 2020-12 JSON Schemas, valid & adversarial fixtures, and independent Gate 0 audit.
- **Milestone 1:** Reference Python 3.11+ CLI (`hzm`: `init`, `rectify`, `check`, `sign`, `verify`, `receipt`, `zone`, `identity`) with concurrency race tests, path-traversal tests, and real multi-repo dogfooding.
- **Milestone 2:** Local loopback WebAuthn/Passkey unlock helper, MCP OAuth 2.1 metadata discovery validator (RFC 9728 / RFC 8707), and community adapter plugins.

See [`CONTRIBUTING.md`](CONTRIBUTING.md) to propose amendments or open an RFC issue.
