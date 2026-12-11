# Contributing to Harmonizer Protocol

Harmonizer Protocol is an open, vendor-neutral specification licensed under **Apache-2.0**. Contributions, adversarial audits, schema edge cases, and interoperability adapters are welcome.

## Guiding Rules
1. **Wrap, don't fork:** Before proposing a new format, verify whether `agentskills.io` `SKILL.md`, MCP / OAuth 2.1, Git, OIDC, Ed25519 / `did:key`, or `rclone` already covers the primitive.
2. **Spec before code:** Normative changes begin as a minimal edit to `SPEC.md`, `SECURITY.md`, and the corresponding `schemas/*.schema.json` file, paired with at least one valid example and one adversarial invalid test fixture.
3. **Zero personal or proprietary leakage:** Keep all examples, fixtures, and tests strictly generic and clean-room. Never include real credentials, personal local paths, or proprietary third-party skill bodies.
4. **Run the verification suite before opening a PR:**
   ```bash
   uv run --locked pytest -v
   uv run --locked ruff check src tests
   ```

## Governance (Working Draft `v0.1-rfc`)
Milestone 1 provides the read-only checker. Colin N. Kupitz maintains this project draft. A proposed change should identify the automatic decision it affects and include an executable example. Explain any compatibility change for existing manifests. Adapters, signing and writes require separate design and review.

For a public report, include the version, platform, smallest synthetic case, command, expected result and observed result. Leave out real workspace files, private paths, tokens and keys. See [SECURITY.md](SECURITY.md) for private reporting.
