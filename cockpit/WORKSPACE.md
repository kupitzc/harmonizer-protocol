# Use Human AI Cockpit locally

Run commands from the distribution folder with Python 3.11 or newer, or via the unified `hzm <verb>` CLI (`hzm boot`, `hzm flag`, `hzm bus`, `hzm commit`, `hzm bundle`, `hzm sync`, `hzm hud`, `hzm swarm`). The local tools use only the standard library. Git enables local history checks. Without a usable checkout or checkpoint, inspect changes directly before trusting a handoff. The commands below use a POSIX shell.

## Cold-boot reading router (open one doc for your task)

| If you are... | Read first | First command |
|---|---|---|
| Trying a 60-second synthetic handoff | [FIRST_RUN.md](FIRST_RUN.md) | `python -B tools/demo.py` |
| Standing up a new local cockpit workspace | [GETTING_STARTED.md](GETTING_STARTED.md) | `python -B tools/cockpit_init.py` |
| Starting a fresh AI seat turn on an existing repo | Workspace `START_HERE.md` | `hzm boot --repo <id> --seat <seat>` |
| Calibrating personal cognition / knowledge map (private only) | [ONBOARDING.md](ONBOARDING.md) | Private session only (never in a public repo) |
| Auditing static & disk boundaries (read-only) | [SPEC.md](../SPEC.md) | `hzm check harmonizer.workspace.json --json` |

## Test a handoff first

```sh
python -B tools/demo.py
```

This makes a temporary project and discards it on exit. A writer and reviewer encounter two references to the same source. The writer leaves an unresolved question for the owner. The reviewer completes a separate check without clearing that question. The demo also checks private flag placement, a stale session and a failing command. No accounts or network are needed.

## What should survive the handoff?

Three charts agree. Could a single broken gauge fool all three?

If every chart uses that gauge, a fourth chart built from the same readings adds no independent check. Now the gauge fails. What should the next reader recheck? Leave a sentence they can use even if something changes.

> The original gauge fed charts 1, 2 and 3. Cross off any chart that switches sources. Recalculate the rest.

Put that line in `--next` when you stop. Put the source path or coordinate in `--next-breadth` and any longer procedure in `--next-depth`. A later `hzm boot --repo manual --seat reader --task "Calibrate gauge"` can recover the writer's own line, even after the writer stops. A matching `--coord` works too. Boot shows who left it and what matched. Use full pickup for the supporting detail.

Try changing one fact. Chart 3 has been rebuilt entirely from an independent, accurate instrument. Which charts need correcting now? Just 1 and 2. If all three switch, the answer becomes zero. The useful part of the handoff is the rule that still gives the right answer when the old number is wrong.

## Start a session

Every fresh thread or model seat starts cold. Align once on the operational vocabulary in [Harmonizer Lexicon](https://github.com/kupitzc/harmonizer-lexicon) (`python -B tools/lexicon.py brief --terse`) so `seat`, `delta`, `kappa`, `flag`, `freeze`, `audit`, `receipt`, `claim_closure`, and `forward_node` carry identical meaning across every model family.

Start every turn with **one** read-only call (`hzm boot`, alias for `seat_flag.py pickup --packet`):

```sh
hzm boot --repo manual --seat writer
# Equivalent direct tool invocation:
python -B tools/seat_flag.py pickup --repo manual --seat writer --packet
```

One packet returns repo `HEAD`/branch, commits since your last flag, `PROJECT_DELTA` state/digest, your saved next step and open run, active/blocked peers (with declared incursion depth `D0`–`D4`), overlapping freezes, unread repo + global bus headers, your campaign items, eligible cross-family reviews, read-only alloc summary, and a deterministic `packet_sha256`.

Boot keeps the latest ten project headers (five with `--brief`) and five global headers. For older unread messages it reports a digest, counts and the latest ID for each of human clearance, urgent, high and escalation. Tags can overlap. Read the full queue with `hzm bus inbox --seat writer --repo manual --unread --limit 0` and repeat with `--repo _global` for global messages. A saved step is a handoff, never approval. Use `ack --all` only when you have handled the entire relevant queue.

On a repeat in the same context, pass `--if-changed SHA256` to `hzm boot` with the digest of the full packet you still have. Boot rereads state, including expiring freezes. An identical packet can return `packet_unchanged` without repeating the contents. Errors and truncated campaign lists force full output. This checks the packet only. It never acknowledges mail or certifies that every file is unchanged. Omit the option on a cold start.

## Select the workspace

Set HZM_ROOT or pass --root explicitly before the subcommand. Choose an owner controlled directory outside public repositories and cloud sync. Keep every notebook outside this workspace. Keep only projects the collaborating seats may see in its trusted `projects.json`. Each path points to an existing directory relative to this root or an absolute path. Here is a sample with a private manual and its public site.

```json
{
  "projects": [
    {"id": "manual", "path": "manual", "visibility": "private"},
    {"id": "web", "path": "web", "visibility": "public"},
    {"id": "vault", "path": "manual/vault", "visibility": "local-only"}
  ]
}
```

```sh
export HZM_ROOT="/path/to/private-workspace"
python -B tools/where.py projects
python -B tools/where.py find brief --project manual --limit 5
python -B tools/seat_flag.py pickup --repo manual --seat writer --brief
python -B tools/seat_flag.py pickup --repo manual --seat writer
```

The first command after setup lists projects without a scan. Lookup caches file names across all registered private, commercial and public projects in `.cache/dir_index.json`, even when filtering results to one project. Add `--refresh` to rebuild. Local only and unclassified directories are excluded from discovery. Keep the registry, cache, private flags, recipes and command output private. The visibility label controls storage and discovery. Use operating system permissions to separate people who should have different access.

## Own a piece of work (calibrated incursion depth `D0`–`D4`)

Match checkpoint ceremony to the actual incursion depth so routine turns stay wave-light while shared writes, audits, and multi-seat campaigns plant explicit particles:

- **`D0`–`D1` (read-only lookup or routine solo `gsd` edit on uncontested files):** run `hzm boot --repo manual --seat writer`, inspect real files, make and test the edit, and commit via `hzm commit`. Skip `start`/`freeze`/`stop` ceremony unless another seat is active on the same repo or you are handing off mid-task.
- **`D2`–`D4` (multi-file build, shared files, `do-it-right` audit, `beast` campaign, or release prep):** declare your run and depth (`--depth 0..4` or `D0..D4`, also honored via `HZM_DEPTH`), freeze shared files/coordinates, save the returned `flag.run_id`, and close the run on exit. Stop on any error; a reservation conflict returns exit code 4 (leave the file alone).

```sh
python -B tools/seat_flag.py start --repo manual --seat writer --task "Verify the date in the brief" --mode gsd --role builder --depth D2 --json
python -B tools/matrix_freeze.py freeze --seat writer --scope FILE:manual/brief.md --ttl 60
python -B tools/matrix_freeze.py status
```

`--mode` (`gsd`, `do-it-right` or `beast`), `--role` (such as `builder`, `auditor` or `orchestrator`), and `--depth` (`0..4` / `D0..D4`) tell peers and the live HUD what kind of run and measurement depth are active. A seat called through `hzm call` inherits its role and parent run, so pickup lists it under the run that started it. Pickup marks an auditor checking work by its own seat or model family.

Perform the authorized work, release only your complete reservation, then replace RUN_ID with the saved value before your final reply (omitting `--depth` on `stop` preserves the run's declared depth). Record what you observed. Choose one ending (or use `seat_flag.py plant` after a read-only catchup prompt with no active run).

```sh
python -B tools/matrix_freeze.py thaw --seat writer --scope FILE:manual/brief.md
python -B tools/seat_flag.py stop --repo manual --seat writer --run-id RUN_ID --knows "Date checked" --checks "Compared the brief with the approved calendar"
```

If blocked, release any reservation you acquired and use this ending instead.

```sh
python -B tools/seat_flag.py stop --repo manual --seat writer --run-id RUN_ID --knows "Date unresolved" --blocked --open "Owner to confirm the release date" --next "Both pages copy the same brief. Check the release date against the owner's calendar." --next-breadth manual/brief.md
```

Brief pickup shows active and blocked peers. Full pickup includes completed flags and the project delta. In private or commercial repositories, flags live under `.hzm/seats/`. Public and unclassified targets use `audit_lane/seat_flags/` in the private workspace. Never put secrets or sensitive personal data in these records. Keep unrelated private projects outside the workspace. Nothing here grants publication authority or performs a push.

## Commits: who did what

Any seat may commit for any other. The record names each part plainly:

```text
python -B tools/seat_commit.py commit --repo manual --by claude --built neon --files manual/brief.md -m "Correct the date"
python -B tools/seat_commit.py log --repo manual --unaudited
```

Each commit gets `Built-by`, `Committed-by` and `Audited-by` trailers. `Audited-by: none` means nobody has reviewed it. Repeat `--built` or `--audited` for several seats. Only the named files are committed, and nothing is pushed. `log --unaudited` lists commits that no seat besides the builder has reviewed. These are statements by the seats, not proof of identity or release approval.

## Optional coordinates and command checks

For repeated references to one source, add `"matrix_coords": "index.md"` to the manual entry. Use a seven column Markdown table in `manual/index.md` as in the demo.

| Coordinate | Topic | Status | Humans | Models | Page | Source |
|---|---|---|---|---|---|---|
| R1·T1 | Launch | Draft | 0 | 0 | day.html | manual/brief.md |
| R2·T1 | Recap | Draft | 0 | 0 | recap.html | manual/brief.md |

Use `--scope R1.T1` in place of the file scope for both freeze and thaw. During that lease a second seat checking `R2.T1` gets a conflict. Use the same map, path conventions, workspace and local lease directory for all seats. A shared register can also be selected with `HZM_MATRIX_COORDS`. Reservations coordinate cooperative local writers only. GitHub snapshots cannot show a live lock.

Read each command, directory and success or failure branch of any recipe before authorizing it. The runner executes commands with your local privileges. A valid recipe can still access data or the network. Its output can include process arguments and error text. Keep receipts private and treat any turn estimate as a heuristic.

```sh
python -B tools/guarded_run.py validate trusted.json
python -B tools/guarded_run.py run trusted.json --json
```

Substitute a trusted recipe file. The demo contains a working example. A successful receipt covers only its listed checks. The owner decides what to release.


## Unified auth vault and human-approved publishing (`publish_gate.py`)

Keep all upload credentials in one locked directory outside every git repository and outside `HZM_ROOT` (default `~/.config/hzm-auth/`, overridable via `HZM_AUTH_DIR`). Every local seat reads the same vault through `publish_gate.py` so no seat duplicates keys into repos or depends on a single host plugin:

```sh
python -B tools/publish_gate.py init-vault
python -B tools/publish_gate.py probe
python -B tools/publish_gate.py x-auth
python -B tools/publish_gate.py google-auth --client-secret-file path/to/client_secret.json
```

Any seat may stage an immutable upload packet (checked against leak rules and bound by a SHA-256 `approval_hash`); `publish` fails closed without explicit `--authorized-by <HumanName>` (AI seat names are rejected) and `--confirm-hash`:

```sh
python -B tools/publish_gate.py stage --domain x --seat writer --text "Release summary + DOI"
python -B tools/publish_gate.py publish --id PACKET_ID --authorized-by Owner --confirm-hash HASH_PREFIX
```

## Free-compute execution swarmer (`free_swarm.py`)

Offload clearly specified, self-contained coding, test-generation, or formatting subtasks across all armed free-tier OpenAI-compatible vendors (local Ollama GPU plus Groq, Cerebras, Google AI Studio Gemini, OpenRouter `:free`, NVIDIA NIM, Cloudflare Workers AI, Hugging Face Inference Router, Mistral Experiment, Cohere Trial, SambaNova) with automatic HTTP 429 failover, per-vendor cooldown rotation, optional `verify_cmd` retry loops, and a fail-closed cloud privacy filter (`--privacy local_only` routes strictly to local loopback Ollama):

```sh
python -B tools/free_swarm.py catalog
python -B tools/free_swarm.py add-key --vendor groq
python -B tools/free_swarm.py probe --live
python -B tools/free_swarm.py fanout --spec tasks.json --out-dir out/ --workers 4
```

Keys saved via `free_swarm.py add-key` live in `~/.config/hzm-auth/free_compute.json` (outside git and `HZM_ROOT`) and are automatically picked up by both `free_swarm.py` and `cross_invoke.py`.

For Lean 4 proof generation, pair `free_swarm.py fanout` with the fail-closed kernel verifier `lean_verify.py` (`verify_cmd`: `["{python}", "-B", "{lean_verify}", "check", "{output_file}", "--spec", "Spec.lean"]`). It enforces lexer-aware source hygiene (rejecting `sorry`, `admit`, custom `axiom`, `native_decide`, `unsafe`, `implemented_by`, `debug.skipKernelTC`), locks exact spec theorem statements and helper definitions against tampering, compiles with `-DwarningAsError=true`, and audits `#print axioms` so only standard Lean axioms (`propext`, `Classical.choice`, `Quot.sound`) pass.

## Human campaign drop-box & project hub (`campaign_inbox.py`)

Keep one canonical human scratchpad file at the workspace root and route free-form notes, verbatim legacy drafts, and seat-directed requests (`Pip, do X!`, `For Mira: ...`, `@claude ...`) into `human-project-management/` and `seat_bus.py` without moving or losing the drop-box file:

```sh
python -B tools/campaign_inbox.py init-hub --inbox active-campaign-plans.txt
python -B tools/campaign_inbox.py status
python -B tools/campaign_inbox.py dispatch         # unattended/safe non-destructive dispatch
python -B tools/campaign_inbox.py dispatch --purge # deliberate interactive clear (preserves newer concurrent edits)
```

Every dispatch runs end-to-end under `.inbox.lock`, archives exact raw bytes under `human-project-management/archive/`, appends project blocks to `projects/<slug>/HUMAN_NOTES.md`, delivers each seat directive at most once to `seat_bus.py` (`_global` `inbox--<seat>`) via durable delivery IDs, refreshes `human-project-management/INDEX.md`, and on `--purge` clears the buffer in place only when the file bytes still match the archived snapshot.

## Live RGB allocation & 3-lane orchestration HUD (`cockpit_hud.py`)

Monitor frontier vendor pools (`google` / Antigravity, `gemini_app`, `openai`, `anthropic`, and local GPU / Ollama), the dynamically collapsible **3-Lane Orchestration Triad**, publish channel readiness, and the expandable 11-vendor free-compute swarmer drawer from a zero-dependency loopback dashboard (`http://127.0.0.1:8787/`):

```sh
python -B tools/cockpit_hud.py
python -B tools/cockpit_hud.py --once
python -B tools/cockpit_hud.py --triad        # ultra-dense H1/H2/A3 campaign orchestration brief
python -B tools/cockpit_hud.py --triad --json
```

**3-Lane Orchestration Triad (`harmonizer.orchestration_triad.v1`, also served at `GET /api/triad` and `?format=text`):**
- **`H1` (`human_action`) — Active Human Intervention Required:** Human sign-offs, blocked decisions, pending drop-box notes, blocked seats, and manual desk checklists (`human-project-management/AT_HOME_PLANS.md`). Dynamically auto-collapses when empty.
- **`H2` (`human_directed_ai`) — AI Executable with Human Direction & Approval:** Queued AI-executable campaign work and registered hub projects awaiting owner direction or go-ahead.
- **`A3` (`ai_only`) — AI-to-AI Only Plans & Communications:** Starts **densely collapsed** by default so the operator sees a clean single bar unless inspecting internals. Expands to AI-targeted plans, active `matrix_freezes` leases, live seat radar, safe `seat_bus` envelope headers (never exposing message bodies), and the **Vendor Wake & Server Recovery Matrix** (1-click CSRF-guarded `POST /api/recover` for allowlisted local restarts: `reprobe`, `ollama`, `goldwave`; offline cloud vendors automatically lift a recovery hint into `H1`).

Campaign items may declare their lane explicitly via `campaign.py add/note --lane human_action|human_directed_ai|ai_only` (and filter via `campaign.py list --lane ...`); omitted lanes classify deterministically from `for_seat`, `status`, and clearance cues. Seats probe peer health and wake downed peers via `python -B tools/cross_invoke.py health [--recover-local]` and `cross_invoke.py wake` (see [docs/SEAT_CHANNELS_AND_CROSS_INVOKE.md](../docs/SEAT_CHANNELS_AND_CROSS_INVOKE.md#8-peer-wake-up--vendor-remote-server-recovery-health--wake--post-apirecover)).

Loopback-only by default, CSRF-protected for inline `alloc_watch.py` anchor + burn-budget calibration, zero external CDN calls, and auto-paused whenever the browser tab is hidden. Every HUD calibration click and every big-task `seat_flag.py start`/`stop` (`--mode beast`, `--mode do-it-right`, or explicit `--alloc-track`/`--alloc-pct` — silent by default on routine `gsd` turns to avoid token churn) updates both `alloc_state.json` and `audit_lane/LIVE_ALLOC.md` (also served at `/api/alloc.md`).

## Cloud audit bundles and tool sync (`handoff_bundle.py`, `sync_tools.py`)

When an independent auditor runs in a cloud/non-filesystem session and needs to inspect unpushed local commits without manual patch assembly, pack a deterministic, SHA-256-verified ZIP (`MANIFEST.json`, `PATCH.mbox`, `DIFFSTAT.txt`, changed `files/...`, `SHA256SUMS`). `pack` refuses `local-only` / `unclassified` projects, symlinks, and forbidden secret/runtime paths:

```sh
hzm bundle pack --repo manual --since origin/main --out audit-bundle.zip --note "R01 review"
hzm bundle verify audit-bundle.zip --json
```

To keep a local workspace `tools/` mirror aligned with `cockpit/tools/` in `harmonizer-protocol`:

```sh
hzm sync check --source /path/to/harmonizer-protocol/cockpit/tools --target /path/to/workspace/tools
hzm sync apply --source /path/to/harmonizer-protocol/cockpit/tools --target /path/to/workspace/tools
```

## Optional open checks

The free Harmonizer Protocol distribution supplies the separate `hzm` command. From a trusted installation, a human can run `hzm check identity.json --seat writer --seat reviewer --skip-disk --json` on a local HZM identity declaration. Zero means the requested static checks passed. A failed or incomplete check calls for inspecting the stated gap. Follow the upstream instructions for disk checks. A registered seat has no automatic access to a person's records.

The simple project list, personal notebook, mission contract and Knowledge Mapper draft have their own formats. Do not relabel them as HZM documents. Use the upstream schemas for identity and profile validation. The flag and coordinate adapters implement local coordination conventions. They are separate from open checker results.

## Publishing a reusable workspace

Publish the tools, contracts and synthetic examples from a clean export. Give each adopter an empty personal workspace. Keep each operator's voice samples, inferred preferences, private source corpus, current project guides, messages and run history in the access domain chosen by that operator. A published paper can be cited through its public edition.

Review every branch and tag in the repository selected for release, including deleted files in its history. The source checkout includes `tools/check_public_history.py`; run it against a complete mirror of the proposed public repository. It checks known runtime directory names. Review ordinary files, commit messages, archives and release assets separately for copied material. A successful package build checks the package inventory only.
