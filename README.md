# Harmonizer Protocol

**Check a proposed AI workspace layout before anything is copied.** If a destination says `private` but lives inside a public project, which should win?

`hzm check` uses the more exposed destination. In the example below it rejects a route from a private skill source to that path. You can reproduce the decision locally without an account, model, token or inference server.

**Milestone 1 · Python 3.11+ · [Apache-2.0](LICENSE)**
The command checks declarations and, when requested, local evidence. It cannot restrict another process's access, mediate provider traffic, demonstrate that two models rely on independent sources, or authorize a release. See the [threat model](SECURITY.md).

## What it's for

People and AI agents working on one body of knowledge need a shared map of it. Harmonizer's working model is **one informational matrix**:

- each **row** is a topic;
- each **tier** (column) is a resolution, from a quick take to a long read, a working paper, and a bridge to outside references;
- each **cell** has a coordinate within an edition (row · tier), a review status (approved by its human owner, model-drafted only, or published pending sign-off), and approval counts from humans and models, kept per version.

Agents improve the matrix one cell at a time. They correct a cell, link it to its neighbours, raise its review status, or fill a missing cell. Everything else in the protocol exists so many agents can do that across competing providers without private material reaching public cells. `hzm check` is the first piece: it checks where skills and files are about to be routed.

## Try it

With Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) available, run these from a trusted checkout. Setup downloads dependencies and writes the Python environment.

```sh
git clone https://github.com/kupitzc/harmonizer-protocol.git
cd harmonizer-protocol
uv sync --locked
uv run --locked hzm check examples/valid/workspace-manifest.json --skip-disk --json
uv run --locked hzm check examples/invalid/workspace-target-relabel-bypass.json --skip-disk --json
```

**The second check should fail.** Both commands read the named file. `--skip-disk` skips inspection of the workspace it describes.

| Fixture | Result | Why |
|---|---|---|
| [Base plan](examples/valid/workspace-manifest.json) | PASS · exit 0, one warning | Review the public source in an otherwise private root. |
| [One added destination](examples/invalid/workspace-target-relabel-bypass.json) | FAIL · exit 1, same warning | The new target at `projects/open-core/docs/leak` would send the private `team-shared` source into a public project. |

Look for `scope: static`, `HZM.DISK: NOT_CHECKED` and `release_authorized: false`. The fixtures describe a hypothetical installation. Running the full disk check against this checkout is expected to reject it.

**Try a real filesystem boundary.** [The three-step disk example](docs/DISK.md#try-a-real-git-parent) uses a temporary workspace. Watch the result change from UNKNOWN to PASS to FAIL as you create one directory and then initialize a parent Git repository. The manifest stays the same.

## Bring in a new seat

A seat is a named worker. Give each concurrent worker its own ID in the owner's local identity declaration. Record whether its model runs locally or receives prompts through a hosted service. Roles can change from one task to the next. The checker reads the declared IDs directly.

Try a registration check with the synthetic identity. Repeat `--seat` to check multiple workers at once.

```sh
uv run --locked hzm check examples/valid/human-identity-boundary.json --seat builder-a --seat auditor-b --skip-disk --json
```

Expect `HZM.SEATS` to report PASS. Try an undeclared ID to get FAIL. A workspace check can use `--identity <path>` to check the owner's identity and seat list together. Keep real identity files local. Registration alone grants no profile access, file ownership or release authority.

For a first task, confirm the current revision and assigned files. Record the work when starting and the checks and remaining work when stopping. [Seat handoffs](docs/proposals/HZP-0004-seat-knowledge-flags-and-project-delta.md) and [Matrix reservations](docs/proposals/HZP-0003-matrix-cell-freeze-and-dropin-rows.md) describe proposed adapters. The checker performs neither operation.

## What a result means

| Exit | Meaning |
|---|---|
| 0 · PASS | The requested checks found no violation. Inspect warnings, scope and coverage. |
| 1 · FAIL | Invalid input or a violated rule. |
| 2 | Command-line usage error. |
| 3 · UNKNOWN | Required evidence is incomplete. Never treat this as success. |

**Compatibility change from 0.1.0a5.** Disk inspection now checks Git ancestors beyond the declared workspace, refuses unsafe aliases, checks signed-package rights and distinguishes missing evidence from success. Signed sources require independently supplied owner policy for a full disk pass. See [the disk and trust guide](docs/DISK.md) before upgrading automation. `local-only` describes storage. Model exposure is a separate choice. An identity check requires the corresponding inputs.

## What ships

- [Seven JSON Schemas](schemas/) and [valid and adversarial fixtures](examples/) covering workspaces, packages, grants, locks, identity and two profile types.
- A [read-only checker](src/harmonizer_protocol/) for structure, cross-field policy, supplied signatures and bounded local inspection. It performs no sync, command execution or cloud calls. Python and installation tools may write caches.
- A [project draft](SPEC.md) using the label `v0.1-rfc`. The draft also describes possible future tools. No provider adapters, login broker, signing service, remote lock manager, automatic rectification or write command ships here. This is an early implementation without standards-body endorsement.

## Relationship to existing standards

| Interface | Reuse and boundary |
|---|---|
| [JSON Schema 2020-12](https://json-schema.org/draft/2020-12), [JCS](https://www.rfc-editor.org/rfc/rfc8785), [Ed25519](https://www.rfc-editor.org/rfc/rfc8032) | Local schemas and signature verification. The domain-separated payloads are project-specific. |
| [Agent Skills](https://agentskills.io/specification), [AGENTS.md](https://agents.md/) | Inspect a bounded subset of declared skill files. Existing project instructions stay in place. |
| [MCP](https://modelcontextprotocol.io/), [A2A](https://a2a-protocol.org/), [ACP](https://agentclientprotocol.com/) | MCP metadata can be declared. Filesystem roots have related scope. The checker neither runs servers nor transfers tasks or editor sessions. |
| [Git](https://git-scm.com/docs/git-config), [Open Policy Agent](https://www.openpolicyagent.org/docs), [Conftest](https://www.conftest.dev/) | Inspect local repository evidence. Rego can express similar rules. The question is whether shared fixtures and an evidence format save work. |
| [SPDX](https://spdx.dev/), [in-toto](https://in-toto.io/), [SLSA](https://slsa.dev/) | License expressions and local package evidence do not establish build provenance. No SBOM or supply-chain certification. |
| [OIDC](https://openid.net/connect/), [SPIFFE](https://spiffe.io/), [VC](https://www.w3.org/TR/vc-data-model-2.0/) | User login, workload identity and portable credentials are separate problems. Local keys and signed receipts have narrower scope. |

## Contribute

A useful issue includes a minimal **synthetic** workspace, revision, operating system, exact command, expected result and observed output. Keep actual files, personal paths and credentials private. [Report security issues privately](SECURITY.md#4-reporting-security-issues).

```sh
uv run --locked pytest -q
uv run --locked ruff check src tests
```

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Specification](SPEC.md)

Maintained by Colin N. Kupitz. AI tools contributed substantially to drafting, implementation and internal review. The tests and their limits are open to inspection. The author has a commercial interest in related tools. This repository can be used on its own.
