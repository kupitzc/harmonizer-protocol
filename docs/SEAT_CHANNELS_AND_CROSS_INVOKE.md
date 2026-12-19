# Seat Channels, Cross-Seat Invocation, Hierarchical Swarms & Allocation Monitoring

**Status:** Open-source Cockpit reference runtime (`cockpit/tools/`, Apache-2.0).

## 1. Public source and private operating data

The protocol, cross-seat dispatch engine, allocation monitor and swarm controller are approved for public source distribution. The public package uses synthetic examples. Account balances, local adapter settings, credentials, prompts, messages, logs, run receipts and worker patches belong in the operator's private runtime storage.

## 2. Clean Pathing Channels (`tools/hzm_paths.py`)

One resolver governs every project and global channel so paths never drift or leak into public checkouts:

```text
<HZM_ROOT>/
├── projects.json                        # Registered projects + visibility
├── .hzm/                                # Machine-local runtime ONLY (gitignored, never pushed)
│   ├── adapters.json                    # Local CLI/interface bindings per seat
│   ├── alloc_state.json                 # Per-platform Pro allocation & burn-rate state
│   └── runs/<run_id>/
│       ├── request.json / receipt.json  # Normalized invocation envelope & receipt
│       ├── stdout.log / stderr.log      # Captured adapter streams
│       └── artifacts/                   # Durable changes.patch + manifest.json (SHA-256 verified)
├── audit_lane/
│   ├── global_channels/<channel>/       # Workspace-wide cross-repo channels (_global)
│   ├── global_swarms/<swarm_id>.json    # Workspace-wide swarm ledgers
│   └── seat_flags/<repo_id>/            # Public, local_only, and unregistered projects (NEVER in-repo)
│       ├── seats/<seat>.json
│       ├── campaign/<id>.json
│       ├── channels/<channel>/
│       └── swarm/<swarm_id>.json
└── <private_or_commercial_repo>/
    └── .hzm/                            # Git-syncable in-repo state
        ├── PROJECT_DELTA.md
        ├── CAMPAIGN.md
        ├── seats/<seat>.json
        ├── campaign/<id>.json
        ├── channels/
        │   ├── INDEX.md                 # Deterministic derived index (no clock)
        │   └── <channel>/
        │       ├── msg_<utc_us>_<from>_<id8>.json   # Immutable write-once (O_CREAT|O_EXCL)
        │       └── _acks/<seat>.json                # Disjoint per-seat read cursor
        └── swarm/<swarm_id>.json        # Atomic-locked hierarchical call ledger
```

**Canonical channel names:**
- `dm--<seatA>--<seatB>` (alphabetically sorted so `dm--mira--neon` is unique)
- `inbox--<seat>`
- `room--<topic>` (default multi-recipient room: `room--general`)
- `swarm--<swarm_id>` (isolated chatter for one hierarchical swarm)

---

## 3. Direct Seat-to-Seat Bus (`tools/seat_bus.py`)

```powershell
# Direct message (auto-routes to dm--mira--neon)
python -B tools/seat_bus.py send --from neon --to mira --repo demo-project `
  --kind handoff --subject "Pre-seed v1.1 sealed" --body "Ready for review."

# Check unread inbox (also surfaced automatically in `seat_flag.py pickup`)
python -B tools/seat_bus.py inbox --seat mira --repo demo-project --unread --brief

# Read full causal thread and advance disjoint cursor
python -B tools/seat_bus.py read --id <msg_id> --repo demo-project --thread
python -B tools/seat_bus.py ack --seat mira --channel dm--mira--neon --repo demo-project

# Copy-paste bridge for CLI-less web/desktop seats (ChatGPT Web, Claude Web, Gemini Web)
python -B tools/seat_bus.py export-packet --id <msg_id> --repo demo-project
python -B tools/seat_bus.py import-packet --repo demo-project --file reply.txt
```

---

## 4. Platform-Agnostic Cross-Seat Invocation (`tools/cross_invoke.py`)

The installed `hzm call` command selects a registered project from any prompt directory and returns a peer's answer. [Project calls and private guides](PROJECT_CALLS.md)

Every CLI, service, local model, custom command, or web dropbox normalizes through one envelope and receipt (`harmonizer.invoke_receipt.v1`). Prompts travel over `stdin` (never `shell=True`, immune to Windows argv length/quoting bugs).

| Driver | Interface | Launch Read-Only Enforced? | Hosting |
|---|---|---|---|
| `claude_cli` | Claude Code (`claude -p --output-format json`) | Yes (`--permission-mode plan`) | `cloud` |
| `codex_cli` | Native OpenAI Codex (`codex exec -s read-only\|workspace-write`) | Yes (`-s read-only`) | `cloud` |
| `wsl_codex_cli` | Codex inside WSL (auto `C:\` ↔ `/mnt/c/` translation) | Yes (`-s read-only`) | `cloud` |
| `agy_cli` | Antigravity CLI (`agy -p --mode plan --sandbox`) | Yes (`--mode plan --sandbox`) | `cloud` |
| `agy_service` | Antigravity local `ConversationService` HTTP+JSON (async) | Snapshot required for auditor | `cloud` |
| `gemini_cli` | Google Gemini CLI (`gemini -p "" --output-format json`) | Snapshot required for auditor | `cloud` |
| `ollama_cli` | Local Ollama (`ollama run <model>`) | Yes (no fs tools) | `local` |
| `command` | Any future CLI/API wrapper (`cmd_template` argv list) | Explicit `--enforceable-read-only` or snapshot | configurable |
| `mailbox_bridge` | CLI-less web/desktop seats (posts packet to `seat_bus`) | Yes (human mediated) | `manual` |

```powershell
# Probe installed local CLIs (zero tokens)
python -B tools/cross_invoke.py --root <HZM_ROOT> probe --versions

# Dry-run before live invocation
python -B tools/cross_invoke.py --root <HZM_ROOT> invoke --from neon --to claude `
  --repo demo-project --role auditor --mode read-only `
  --authorized-by colin --prompt "Audit tools/seat_bus.py" --dry-run --json
```

**Built-in hard guards (exit `4` on refusal):**
1. Live non-mailbox calls require explicit human direction (`--authorized-by` / `HZM_AUTHORIZED_BY`).
2. `local_only` repos hard-block `hosting=cloud` drivers (must use `hosting=local` such as `ollama_cli`).
3. `role=auditor` enforces `mode=read-only`, `max_nested=0`, cross-model family disjointness (`caller.model_family != auditor.model_family`), and an enforceable read-only adapter or isolated read-only snapshot.
4. `HZM_CALL_DEPTH` / `max_depth` and `HZM_ALLOWED_NESTED` propagate through child environments to stop runaway recursion.

**Live call status.** A live call is visible while it runs, not only when the receipt lands:

- `runs/<run_id>/status.json` in the workspace runtime folder (`harmonizer.run_status.v1`) moves `queued -> started -> working -> done | timeout | failed` with timestamps. While the driver runs, a heartbeat rewrites it every `HZM_CALL_HEARTBEAT_SEC` seconds (default 30) with elapsed seconds and output counters: bytes, lines and the time of the last write. It holds no driver output and no free-text errors; a failure carries an `error_kind` (`timeout`, `interrupted`, `driver_exit`, `driver_error`, `no_reply`, `policy_refusal`). `stdout.log` and `stderr.log` fill as the driver writes; read them directly if you need the content.
- When the driver starts, a short `system` note ("Received and started", run id, target, driver, timeout) is threaded onto the bus request. The existing reply or escalation remains the end message.
- `hzm runs` lists recent calls with state, elapsed time, timeout and output counters (`--active`, `--limit N`, `--json`); `hzm runs <run_id>` shows one call's state history. A call with no heartbeat for three intervals and past its timeout shows as `stale`.
- The cockpit HUD lists active and recently finished calls in the seat radar, with the same counters.

**What the code guarantees.**

- *Status documents.* Every key of `status.json` is on an allowlist and checked for type or allowed values (IDs against a pattern and the forbidden-content check, enums, bounded non-negative numbers, ISO timestamps), on write and on read. A value that fails drops that key only. Run directory names that are not well-formed run IDs are shown as `<withheld:hash>`.
- *Terminal states.* Writes to `status.json` go through one function that reads, checks and replaces the file under a lock file. Once the file holds `done`, `timeout`, `failed`, `queued_manual` or `dispatched_async`, its state never changes again; later writes that keep the same state may add fields (for example the reply message ID). Only a missing file counts as new: if the file exists but cannot be read or parsed, the write is refused. This holds for writers that use the lock; a process that edits the file directly is not prevented.
- *Settlement.* A driver process is owned from the line after it starts: if anything in setup or the wait raises, Ctrl-C included (the started status, the Started note, starting the heartbeat or stdin-writer thread), the original exception is kept, the whole contained tree is killed and checked, and then each cleanup step runs on its own whatever the others did (stop the heartbeat, close the job, close stdin if the writer never took it, join only a thread that actually started); a step that fails is recorded by type in `cleanup_errors`, never raised. The run ends with `failed` and a receipt that keeps the kill evidence (`cleanup`), and only then is the original exception raised again. Everything from launch to the written receipt runs under one guard: if any step raises (including parsing, allocation settlement, and building or writing the receipt), the call still ends with `failed` (`error_kind=driver_error`; `interrupted` for Ctrl-C; `policy_refusal` for a policy refusal) and a minimal receipt; a policy refusal or Ctrl-C is then raised to the caller. Driver output is parsed with bounded numbers (an integer over 18 digits, a non-finite float or NaN parses as null), and Antigravity responses are type-checked at every level. A run becomes `DISPATCHED_ASYNC` only through one gate, for every adapter (the Antigravity service and any CLI or command reporting `"async": true`): it needs a valid handle (a conversation or session id of letters, digits and `._:-`); otherwise the run is `failed` with `error_kind=driver_error`. A test checks that the status is produced nowhere else. JSON records are written with unencodable characters (such as a lone surrogate) escaped instead of raising. A driver-reported cost goes through the same bounded-number check as status fields.
- *Identifiers.* Seat, channel, project, swarm and parent-run IDs, `authorized_by`, session, driver and model values are checked in their original form, before they are lowercased, truncated or composed into anything. A value with forbidden content is refused, and the refusal names the field, never the value. `owned_files` entries are stripped and normalized, and the refused forms (absolute, drive, UNC, `~` and any `..` segment) are checked on the raw entry and again on the normalized result; each must resolve inside the repository, and a scope that is given but names no file is refused, an explicit empty list included (omitted means `None`). Adapter values are checked by one function both when an adapter is registered (the registration is refused and nothing is written) and when the registry loads (bad entries are skipped and counted, never named).
- *CLI output.* Both CLIs (`hzm call`/`hzm runs` and `hzm-flag`) redact JSON output as an object, string leaf by string leaf (keys included), before serializing it, and redact every other stdout and stderr write for the whole run; a write that turns out to be serialized JSON is parsed, redacted leaf by leaf and serialized again, so output is always valid JSON. Text is redacted before it is shortened: every slice in the tool modules is either `redact_clip` or on a reviewed allowlist (a test fails on a new one); no allowlisted slice cuts raw text before redaction. A project's `AGENTS.md` brief reads whole lines within the first 8 KiB only: a line the budget would cut is dropped, never half-read. Error text never comes from exception text, including driver-launch, boot-context, HTTP and bus errors (an HTTP error keeps only its integer status code): an error the code raises with a fixed message (`InputRefusedError`, `OperationRefusedError`, the module's own policy refusals; a test checks that every raise site passes a literal or a literal with only code-supplied field names) shows that message, and any other exception shows only a fixed template for its type. The argument parser names the argument but never prints its value.
- *Final outbound gate.* The assembled prompt envelope, every bus record and every seat-flag file are serialized whole and checked once more before they are written; one that fails is refused. Every HTTP request any adapter sends goes through one helper that checks the whole body first; a test checks that no other code opens an HTTP connection.
- *HUD.* Every HUD response goes through one writer. JSON responses (and `--json` output) pass through one sanitizer: every string, keys included, is redacted and then clipped, and a row that still fails the final check is dropped. Text and Markdown responses are redacted. An unreadable or malformed registry shows nothing project-scoped. Seat flags and bus channels are read only for registered projects whose effective visibility is not local-only; no directory is discovered by name. One telemetry collection reads `projects.json` at most once, shared by every scan (cached scans read nothing).
- *Matching.* Home paths (`<drive>:\Users\<name>`, `/home/<name>`, `/Users/<name>`) are matched on the original text, and the user name runs to the next separator in any encoding, a quote, backtick, angle bracket, line break or the end, so names with spaces or percent codes are masked whole. The separator accepts every encoding and is possessive, and a separator run may only start where no separator precedes it, so a run of 10,000 backslashes is scanned once (a test bounds it at 50 ms): backslash runs (raw or JSON-escaped any number of times), slash runs, `\u005c`, `\x5c`, `%5C` and the forward-slash forms `\u002f`, `\x2f`, `%2F`; the drive colon may be `%3A` or `\u003a`. At run time the check also matches this machine's own home directory and user name, spaces included (read from the home directory, `USERPROFILE`, `HOME`, `USERNAME` and `USER`, never written into source), with any character percent-encoded (as Latin-1 or as its UTF-8 bytes, `%C3%AB`), `\x`/`\u` escaped (an escape's backslash may belong to the separator before it), a space as `+`, or a non-ASCII character mis-decoded (replacement characters, or UTF-8 read as Latin-1 or cp1252). Every pattern, home paths included, is also matched on each stage of undoing escapes, where each stage does one kind of transformation (collapse backslash runs, or decode `\uXXXX`, or a run of `\xXX`, or a run of `%XX`, each run as UTF-8 bytes with invalid bytes read as Latin-1, or the JSON `\/` and `\"`). Each decoded character maps back to exactly the codes that formed it, so an encoded separator next to a masked name stays in place, at most eight rounds. Redaction masks original characters only: a match found at any decoding stage is mapped back to the original characters it came from, and only those are replaced, so decoded text is never substituted and the surrounding text (JSON escaping included) is untouched. If the masked text would still fail the check, the whole value is replaced. Token prefixes match in any case and with no word boundary.
- *Registry.* `projects.json` is read once per call, boot, pickup, bound-guide call, manual mailbox export and HUD telemetry collection. Every row with a usable path contributes its visibility to a path table, whatever its ID; the most restrictive visibility at a path or any parent path is the effective one, and every resolver uses it. A row with no `visibility` key is `zone_only`; an explicit `null`, empty or unknown value is `local_only`. A row with a malformed ID is dropped and counted (never named), an ID used by several rows cannot be resolved, and an ID that matches a forbidden pattern resolves only for an effectively local-only project; such an ID is written outbound only as `<withheld:hash>`.
- *Public checkouts.* If any row, whatever its ID, registers a path or a parent as `public`, that checkout is public for disclosure and its runtime records are stored outside it. Storage: a private or commercial claim on the same path is treated as `zone_only`, so bus messages and seat flags go outside the repository (run status always lives in the workspace runtime folder). A private-voice reference in the prompt is refused, and runtime references (`prompt_ref`, receipt paths) are left out of bus messages.
- *Boot and envelope disclosure.* One filter runs over the finished boot packet before anything renders it (JSON, text, Markdown, call envelope) and keeps a path or name in any path-bearing field (core directories, the `AGENTS.md` hierarchy, active projects, the delta document, file freezes, the project path) only if the index allows it for the packet's audience, read by path, never by a successful ID lookup. A *public* audience (a target inside a public checkout, a target with no project record, a call envelope without a project, or an unreadable registry) sees a path only if a row at or above it is public and every row on the chain from the workspace root to it is public: the most restrictive row on the chain decides, so a public registration below a restricted one never reopens it, and a restricted alias at a public path withholds it too. An unregistered folder inside a public checkout inherits public; everything else, unregistered workspace folders included, is withheld. If the target project itself is withheld, the packet names no project: its ID, name, headings, commands (`<ID>`), seat notes, git state and delta document are left out. A *team* audience (a registered non-public project, or the workspace map) sees everything except local-only paths (a local-only target still sees its own tree). The workspace map is given only to the local operator who asks for it (no `--repo` from the workspace root, or `--repo _global`), never in a call envelope; a failed project inference gets the public view. The hierarchy checks every directory from the workspace root down, with or without an `AGENTS.md`, and stops above the first one the audience may not see. Flags such as `has_project_agents_md` are computed from the filtered result.
- *Bus placement.* A call passes its one validated resolution (project ID, path, visibility) to the bus; the bus does not resolve again, and the local-path permission applies only when that resolution is local-only.

**Known limits.** These are not caught:

- A token split by whitespace or a line break, a token in base64, HTML entities or lookalike Unicode letters, a home path whose `Users`/`home` word itself is escaped, and escapes nested deeper than eight rounds.
- A user name on its own (for example `~name`) that is not part of a home path, except this machine's own user name (three characters or more) after a separator.
- A non-ASCII name written as a JSON surrogate pair or in an encoding other than UTF-8, Latin-1 or cp1252.
- Raw driver output in local run files (`stdout.log`, `stderr.log`, the receipt's `reply_text`). These stay on the local machine and are not redacted.
- A bus message for a project with a withheld ID stores `<withheld:hash>` as its project; pass `--repo` explicitly when exporting such a message.

Costs of these guarantees:

- The patterns can match harmless text, such as a URL with a `/home/` or `/Users/` segment, a word ending in `sk-` followed by 20 or more letters and digits, or a path segment equal to this machine's user name.
- CLI output masks any path under a home directory, including the operator's own workspace or temporary files there.
- CLI errors are less specific than before: an unexpected exception shows only its type and a fixed template.
- A boot of a public project, or one from a folder that is not a registered project, no longer shows the workspace folders.

`receipt.json` keeps its `harmonizer.invoke_receipt.v1` format.

---

A disposable Git worktree isolates tracked edits for a cooperative worker. A custom command still runs with its host process permissions. For an untrusted adapter, enforce filesystem access in the execution environment before granting it an auditor seat.

## 5. Hierarchical Swarm Scaling (`tools/swarm_ctl.py`)

```powershell
python -B tools/swarm_ctl.py init --swarm hzm-r1 --repo demo-project `
  --lead neon --authorized-by colin --max-depth 2 --max-children 4 --max-total-runs 12 `
  --max-concurrency 3 --singletons README.md --objective "Parallel audit & verify"

python -B tools/swarm_ctl.py spawn --swarm hzm-r1 --repo demo-project `
  --from neon --to claude --role auditor --mode read-only --prompt "Inspect tools/seat_bus.py" --dry-run

python -B tools/swarm_ctl.py tree --swarm hzm-r1 --repo demo-project
python -B tools/swarm_ctl.py complete --swarm hzm-r1 --repo demo-project --node <node_id> --status completed
python -B tools/swarm_ctl.py apply --repo demo-project --artifact <artifact_dir>
python -B tools/swarm_ctl.py halt --swarm hzm-r1 --repo demo-project --by colin --reason "Stop wave"
```

- **Async job lifetime:** `DISPATCHED_ASYNC` jobs remain counted against `max_concurrency`, hold their worktree, and keep the wave `PENDING` until idempotent `complete` or `reconcile`.
- **Durable write artifacts:** Before recycling any write worktree, `swarm_ctl` captures both modified tracked files and new untracked files into a SHA-256-verified `changes.patch` + `manifest.json` and checks every touched file against `owned_files` (retaining the worktree dirty if collection fails or a scope violation occurs).
- **Identical dispatch rules:** Direct `spawn` and `fanout` call the exact same write-scope validator and propagate `owned_files` into the worker envelope.

---

## 6. Per-Platform Pro Allocation Monitor (`tools/alloc_watch.py`)

```powershell
# Quick status (TTL-cached receipt scan, zero API tokens)
python -B tools/alloc_watch.py --root <HZM_ROOT> status

# Anchor from a 2-second UI glance (auto-resets to 100% once reset time passes)
python -B tools/alloc_watch.py --root <HZM_ROOT> set --platform google --remaining-pct 15 --reset-in-hours 3

# Pre-flight check before launching a wave (exit 4 if EXHAUSTED or <= floor)
python -B tools/alloc_watch.py --root <HZM_ROOT> check --platform google
```

- Live metered launches reserve their estimated usage under a shared platform lock. The protected floor includes outstanding reservations. A rate-limit response blocks subsequent launches on that platform.
- `status --refresh --json` counts all readable receipts in the rolling window. The cost field sums reported prices. `cost_missing_runs_24h` counts receipts without a price. Subscription percentages are estimates from the latest anchor and run count.
- After an interrupted launch, inspect its local request and provider status. Use `record-run --platform <platform> --run-id <run>` for a confirmed launch or `release --platform <platform> --run-id <run>` for a confirmed unused reservation. A repeated settlement has no effect.
- `seat_flag.py pickup --brief` prints **zero lines** when platforms are healthy and a single `Alloc [ALERT]: ...` line whenever any platform enters `WARN (<=20%)`, `CRITICAL (<=8%)`, or `EXHAUSTED`.

---

## 7. Known Real-World Platform Walls & How They Are Handled

1. **Web/Desktop-only GUIs (ChatGPT Web, Claude Desktop GUI, Gemini Web) lack local headless ingress:** Handled cleanly via `mailbox_bridge` + `seat_bus.py export-packet / import-packet` rather than fragile GUI scraping.
2. **Windows vs. WSL Codex auth & filesystem performance:** Native Windows `codex.exe` avoids `/mnt/c` I/O overhead; `mira-wsl` (`wsl_codex_cli`) stays available automatically if native sandbox auth differs from WSL `~/.codex`.
3. **Headless permission-prompt hangs:** Drivers pass explicit non-interactive flags (`claude -p --permission-mode plan|acceptEdits`, `codex exec -s read-only|workspace-write`, `agy -p --mode plan|accept-edits`) with closed stdin EOF and explicit timeouts.
4. **No mid-turn injection into a live streaming chat:** Solved by two complementary modes — async `seat_bus` (read at turn boundaries via `seat_flag pickup`) and headless fresh/resumed turns via `cross_invoke`.
5. **Closed subscription quota meters:** Neither Claude Pro, ChatGPT Pro, nor Google Pro exposes an official local unauthenticated remaining-% endpoint; `alloc_watch` stays honest (`UNKNOWN` until anchored) and combines fast manual UI anchors + auto-reset timers + passive receipt burn counting + automatic `429`/limit-hit tripping.
6. **Coordination across machines.** Messages are published as complete records. Acknowledgements advance monotonically on each host. Allocation and swarm locks coordinate processes sharing a local filesystem. A cloud mirror can deliver records to another host after a delay.

---

## 8. Peer Wake-Up & Vendor Remote-Server Recovery (`health` / `wake` / `POST /api/recover`)

When a peer seat or local/remote vendor integration shuts down, stalls, or shifts binary paths after an app update, seats recover through one ordered, zero-bypass protocol:

```powershell
# Zero-token health check across all major vendor seats & local loopback servers
python -B tools/cross_invoke.py --root <HZM_ROOT> health

# Auto-recover allowlisted local loopback services (reprobe, ollama, goldwave, hud)
python -B tools/cross_invoke.py --root <HZM_ROOT> health --recover-local

# Wake a peer via its ordered fallback chain (preserves --authorized-by, depth & alloc guards)
python -B tools/cross_invoke.py --root <HZM_ROOT> wake --from neon --to mira `
  --repo demo-project --authorized-by owner --recover --prompt "Check R02 delta" --json
```

| Seat / Vendor | Ordered Wake & Failover Chain | Auto-Recoverable by AI? | Escalate to `H1` (`human_action`) When |
|---|---|---|---|
| **Google / Antigravity (`neon`)** | `agy_service` (local ConversationService) → `agy_cli` (`agy -p`) → `gemini_cli` → `mailbox_bridge` | CLI failover + adapter re-probe | `agy_service` host app closed AND CLI unauthenticated (`agy login` / reopen host app) |
| **OpenAI / Codex (`mira`)** | `codex_cli` (re-probed after version-hash updates) → `wsl_codex_cli` → `mailbox_bridge` | Re-probe hashed `codex.exe` path + WSL failover | Both Windows & WSL Codex auth expired (`codex login` / reopen Codex Desktop) |
| **Anthropic / Claude (`claude`)** | `claude_cli` (`claude -p`) → `mailbox_bridge` | CLI probe + bus handoff | OAuth expired or Remote Control session disconnected (`claude auth login` / `claude remote-control`) |
| **Local OSS (`local` / `pip`)** | `ollama :11434` (`openai_compat_api`) → `ollama_cli` → `mailbox_bridge` | Yes: detached `ollama serve` + `:11434/api/tags` verify | `ollama` binary absent or GPU/driver fault |
| **Cockpit Local Stack** | `HUD :8787`, `Goldwave :8788`, `Ollama :11434` | Yes: allowlisted `reprobe` / `ollama` / `goldwave` / `hud` via CLI or CSRF-guarded `POST /api/recover` | Port conflict with non-HZM process |

**Hard recovery invariants:**
1. **No auth/credential bypass:** Recovery only runs documented vendor CLIs or loopback daemon starts; expired OAuth, remote-control re-attach, or closed GUI hosts always surface as an `H1` human recovery card in `hzm-hud` and fall back cleanly to `mailbox_bridge`.
2. **No wake ping-pong loops:** `wake` routes strictly through `invoke_seat`, inheriting `--authorized-by`, `HZM_CALL_DEPTH` / `max_depth`, `local_only` cloud-blocking, cross-family auditor rules, and `alloc_watch` quota floors.
