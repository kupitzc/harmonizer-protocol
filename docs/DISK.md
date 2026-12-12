# Local evidence and the meaning of a check

The M1 patch changes the meaning of a successful workspace check. It retains the seven existing draft document identifiers and adds a stricter inspection profile. Existing installations may require adjustments. The raw workspace document alone cannot authorize a publisher, operator, destination, or public release.

## Reading the result

| Invocation or field | Meaning |
| --- | --- |
| `hzm check examples/valid/workspace-manifest.json --skip-disk --json` | Static declaration validation. A success here leaves disk evidence unchecked. Suitable for drafting. |
| `hzm check harmonizer.workspace.json --trust ../owner/policy.json --json` | Workspace inspection relative to the manifest directory. Use `--workspace-root` to set a different local root. |
| `--home-root /absolute/owner/home` | Explicitly supplies the root for allow-listed HOME targets. The tool never infers a home directory or expands arbitrary variables. Omission with HOME targets yields UNKNOWN. |
| `--identity`, repeatable `--profile` and `--zone-lock` | Check the named files and applicable joins. No automatic traversal of identity pointers. Unrequested companion checks remain NOT_CHECKED. |
| Repeatable `--seat ID` | Request `HZM.SEATS` coverage for registration in the supplied identity. Every requested ID must be present. Missing identity evidence gives UNKNOWN. No automatic access to profile files. |
| `status` | PASS exits 0. A conformance error returns FAIL and exits 1. A command-line usage error exits 2. Missing coverage without a known failure returns UNKNOWN and exits 3. In Python, only PASS sets `result.ok`. |
| `scope` | `static` for the explicit declaration-only mode, `workspace` for local workspace inspection, `document` for other primary documents. |
| `coverage` | Stable HZM keys for the primary document, trust, projects, sources, targets, Zone and supplied companions. An absent index or NOT_CHECKED carries no affirmative evidence. On an unsafe path the affected traversal can terminate early. |
| `release_authorized` | Always false. Remote state, human authorization, actual installed target parity, active lock ownership and running code are beyond this check. |

An unattended consumer requiring disk evidence should require all of `scope == "workspace"`, `status == "PASS"`, `coverage["HZM.DISK"] == "PASS"` and the specific companion coverage it needs. Inspect the exit code even when consuming a formatted report. A successful single-document check has no workspace coverage.

The original workspace example is a declaration fixture. It does not carry a materialized skill tree, external HOME directory or local owner policy. In particular, the signed personal commercial example grants no redistribution. Do not enroll it in the Zone.

## Try a real Git parent

Run this POSIX shell example from a trusted checkout after `uv sync --locked`. Use a temporary directory on a local filesystem outside any repository and without symlink ancestors. The setup creates empty directories and a disposable Git repository. The checker reads the same manifest each time. A single invocation takes no corrective action.

```sh
(
  demo=$(mktemp -d) || exit 1
  mkdir -p "$demo/ws/vault" || exit 1
  check_demo() {
    uv run --locked hzm check examples/disk-demo.json --workspace-root "$demo/ws" --json
  }
  check_demo || test "$?" -eq 3 || exit 1
  mkdir "$demo/ws/review" || exit 1
  check_demo || exit 1
  git init -q "$demo" || exit 1
  check_demo || test "$?" -eq 1 || exit 1
)
```

The first result is UNKNOWN (3) because the review directory is missing. The second result is PASS (0). The third is FAIL (1) because the local-only vault sits under a Git repository above the declared root. The setup creates no commit or remote. No push, staging or sample secret is needed. For a portable synthetic test with automatic temporary-directory handling, run `uv run --locked pytest -q tests/test_hzm_check_cli.py::test_disk_demo_shows_three_distinct_outcomes`.

## Migrating a draft workspace

The previous example is still useful with `--skip-disk`. Inside a clone, a real disk check may reject its local-only declaration immediately because of Git ancestry. Move real private files outside repository trees. Resolve short lock commit IDs against the original object database and update matching revision fields together. Do not zero-pad a real ID. Pin the earlier verifier for historical comparisons.

Read the [draft](../SPEC.md) alongside these changes. Non-null base and result commit IDs are full-length. Semantic checks now validate SPDX expressions with `packaging.licenses`, ranges with the documented restricted npm grammar and grants against the installed version. A grant cannot be used before issue or at its exact expiry. HTTP MCP metadata uses the local HTTPS-only profile. The supported SKILL.md subset requires matching lowercase ASCII names and nonempty descriptions. Quoted string fields, simple metadata mappings and no YAML anchors, aliases, explicit tags or sequences are the portable choices. This is a local validation profile with no general interoperability certification.

## Independent policy for signed sources

Keep the policy outside the workspace. Provision it from owner-approved values. A command that automatically trusts whatever arrives in the workspace would defeat this control. The CLI checks the policy location and compares its contents. The Python inspection API accepts a previously authenticated dictionary. Both rely on the caller to secure the policy against replacement by another process running as the same OS account.

The JSON shape below uses placeholders, including a placeholder digest. Copies of the signer arrays must match the reviewed workspace arrays exactly, including order. For an absent workspace signer array provide an empty list. Packages are keyed by the exact signed skill source ID. All and only signed sources require pins.

```json
{
  "owner_did": "<owner Ed25519 did:key>",
  "trusted_publishers": [{
    "publisher_did": "<publisher Ed25519 did:key>",
    "publisher_name": "Documented publisher",
    "allowed_packages": ["audit-pack"]
  }],
  "trusted_issuers": [{
    "issuer_did": "<issuer Ed25519 did:key>",
    "issuer_name": "Documented issuer",
    "allowed_packages": ["audit-pack"]
  }],
  "packages": {
    "audit-pack-src": {
      "publisher_did": "<publisher Ed25519 did:key>",
      "package_id": "audit-pack",
      "version": "1.0.0",
      "manifest_sha256": "<64 lowercase hex characters>"
    }
  }
}
```

The digest covers the **raw signed** harmonizer-package.json bytes including whitespace, signature and any final newline. The manifest itself signs the file digests. Ed25519 checks still use the v1 domain and canonical payload. Offline trust pins identify the exact reviewed artifact independently of signer authorization. The receipt joins the workspace owner to the package ID and a range containing the installed version. M1 receipts bind package IDs through a local signer allow-list. They lack a cryptographic publisher field. The external package pin disambiguates the selected publisher locally. Neither a holder string nor offline seat metadata proves current possession, current revocation state or number of installations.

Omitting detached trust for signed sources leaves the trust stage UNKNOWN even if both signatures are valid. Missing required signed manifests, missing declared receipts, invalid or mismatched content, a missing requested skill, and relabeling beyond the verified license are failures. The package license and the receipt jointly restrict routes. The stricter redistribution setting wins.

| Effective redistribution | Allowed by this inspection profile, subject to the visibility firewall |
| --- | --- |
| none or a personal commercial receipt | A local owner installation outside Git and shared Zone routes |
| internal_team | A private installation or a private team route. The operator must establish actual membership and remote permissions separately. |
| allowed | Any destination permitted by the visibility lattice |

A commercial signed package always needs a valid receipt, including when labeled private. A receipt on an unsigned source is invalid. The checker refuses a visible signed manifest under an unsigned source, ambiguous overlapping skill sources, or overlapping target directories. It cannot reconstruct deleted provenance or determine the licensing history of unsigned text.

## Filesystem and Git

Inspection rejects symlink and reparse components, including existing ancestors of proposed future paths, and refuses links, special files, case or normalized name collisions, and unexpected Git trees in scanned content. It checks the signed file inventory with exact spelling and verifies the declared SKILL.md files through a bounded [Agent Skills](https://agentskills.io/specification) parser. Per-file limits are 4 MiB for JSON, 2 MiB for skill text, 64 MiB for hashed files, 512 KiB for a Git config and 8 KiB for a Git pointer. Scanned trees share 100,000 entry/read charges and 512 MiB of charged package and skill reads with a 64-level directory-depth limit.

A signed manifest can locate skill directories under arbitrary relative roots. For unsigned sources the declared skill names select direct child directories. The checker rejects missing required sources. Prospective missing projects, targets, Zone directories and referenced onboarding packs yield UNKNOWN. It checks route safety and file type for the pack. It does not classify the truth, sensitivity or membership of arbitrary pack contents. Approve explicit output files separately before any mirroring.

The local checker uses [Dulwich](https://www.dulwich.io/) to parse local [Git config](https://git-scm.com/docs/git-config) without expanding includes. It resolves regular gitfiles, [commondir and config.worktree](https://git-scm.com/docs/gitrepository-layout) within the workspace. The profile checks every remote URL and push URL, including quoted and repeated values. A declared project URL requires an identical origin fetch URL. Every local remote destination on a declared project must match that declaration. Distinct aliases, unrelated upstreams and unreviewed alternate push URLs require reconciliation. Rewrite sections, legacy remotes and conditional or unconditional includes leave coverage UNKNOWN. The checker does not read system, user or external included config, execute Git, use credential helpers, establish remote ACLs, or prove repository object integrity.

Local-only projects and sources reject Git ancestry, including outside the workspace. An explicitly supplied local-only identity or profile in a workspace must be outside Git, skill and Zone trees. Supplied profiles must bind to the identity's declared paths relative to the workspace root and satisfy its seat and model restrictions. For document-only validation, where no identity or workspace is supplied, the result says nothing about ownership. Each set of simultaneously supplied mission locks must have distinct mission IDs and disjoint normalized ownership claims.

The filesystem must be stable during inspection. The reader uses pre-open type checks, nonblocking and no-follow flags where available, and post-open identity checks. It cannot make a later write safe against concurrent mutation or OS-level aliasing. Writers must revalidate when acting. Linux fixture checks do not certify Windows junctions, short-name behavior, network filesystems or macOS normalization. Python may create import caches unless launched with bytecode disabled. The application performs no writes, command execution, network requests or synchronization on the check path.

## Regression checks

From the project root in the test environment run `PYTHONPATH=src python -B -m pytest -q -p no:cacheprovider tests/test_hzm_check_cli.py`. The synthetic fixture generates fresh Ed25519 keys, signs a matching package and grant and constructs a separate policy. It explicitly removes a no-redistribution package from the shared onboarding list and creates all requested skill directories. The adverse cases change one binding or disk condition at a time. The linked worktree unit fixture constructs the metadata layout directly.
