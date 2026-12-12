---
name: hzm-check
description: Check a proposed AI workspace layout before anything is copied. Use when an agent or person is about to route skill sources, project files or private material into destination folders, and you want a read-only check that a private source will not land inside a public project. Runs the Harmonizer Protocol's hzm check CLI on a JSON manifest and reports PASS, FAIL or UNKNOWN.
license: Apache-2.0
---

# hzm check

`hzm check` reads a workspace manifest (JSON) and reports whether any declared route would send a source into a more exposed destination, for example a `private` source into a folder that sits inside a public project. When labels disagree, it uses the more exposed one.

It is read-only. It does not copy files, run commands, call models or contact any server. It cannot sandbox an agent, restrict another process, prove that two models rely on independent sources, or authorize a release. See `SECURITY.md` for the threat model.

## When to use it

- Before an agent copies skills, prompts or project files into a new layout.
- When a destination is labeled `private` but lives under a public repository or folder.
- As a gate in a script: treat exit 1 and exit 3 as stop.

## How to run it

From a trusted checkout of https://github.com/kupitzc/harmonizer-protocol with `uv` installed:

```sh
uv sync --locked
uv run --locked hzm check path/to/workspace-manifest.json --skip-disk --json
```

`--skip-disk` checks the declarations only. Leave it off to also inspect the local workspace the manifest describes (see `docs/DISK.md`).

To see one pass and one fail:

```sh
uv run --locked hzm check examples/valid/workspace-manifest.json --skip-disk --json
uv run --locked hzm check examples/invalid/workspace-target-relabel-bypass.json --skip-disk --json
```

## Reading the result

| Exit | Meaning | What to do |
|---|---|---|
| 0 · PASS | The requested checks found no violation. | Still read the warnings, `scope` and coverage. |
| 1 · FAIL | Invalid input or a violated rule. | Stop. Report the rule and the route it names. |
| 2 | Command-line usage error. | Fix the command. |
| 3 · UNKNOWN | Required evidence is incomplete. | Never treat this as success. Report what is missing. |

In the JSON, check `scope` (for example `static`), `HZM.DISK` (for example `NOT_CHECKED`) and `release_authorized` (always `false`: this tool never authorizes a release).

## Reporting back

Say which manifest you checked, the exit code, every violated rule with its source and target, and any warnings. Do not describe a PASS as proof that the workspace is safe; it means only that the requested checks found nothing.
