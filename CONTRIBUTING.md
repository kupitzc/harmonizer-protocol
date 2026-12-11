# Contributing to Harmonizer Protocol

Harmonizer Protocol is an open, vendor-neutral specification licensed under **Apache-2.0**. Contributions, adversarial audits, schema edge cases, and interoperability adapters are welcome.

## Guiding Rules
1. **Wrap, don't fork:** Before proposing a new format, verify whether `agentskills.io` `SKILL.md`, MCP / OAuth 2.1, Git, OIDC, Ed25519 / `did:key`, or `rclone` already covers the primitive.
2. **Spec before code:** Normative changes begin as a minimal edit to `SPEC.md`, `SECURITY.md`, and the corresponding `schemas/*.schema.json` file, paired with at least one valid example and one adversarial invalid test fixture.
3. **Zero personal or proprietary leakage:** Keep all examples, fixtures, and tests strictly generic and clean-room. Never include real credentials, personal local paths, or proprietary third-party skill bodies.
4. **Run the verification suite before opening a PR:**
   ```bash
   uv run pytest -v
   uv run ruff check tests
   ```

## Governance (Working Draft `v0.1-rfc`)
The protocol is currently in Milestone 0 (`v0.1-rfc`, authored by Colin N. Kupitz) and undergoing structured multi-model and community review ahead of the Milestone 1 reference CLI (`hzm`). Open an issue or PR with a concrete failure mode or test case to propose changes.
