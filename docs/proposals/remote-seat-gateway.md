# HZM remote seat gateway — permanent bridge proposal

Status: design, not deployed. Companion to hierarchical-project-knowledge-boot.md and ../SEAT_CHANNELS_AND_CROSS_INVOKE.md.

## Layer contracts
0. Authority: authenticated principal, server-side scoped grants, expiration, revocation, explicit project/seat/operation/budget binding. A caller-supplied authorized-by string is not authentication. No implicit spending, publication, shell, credential or filesystem access.
1. Knowledge: compile task-specific KNOW/DO/WHY projections at L0–L4; pinned revisions, dependency invalidation, inbound/outbound flags. Private human Knowledge Mapper selections remain owner-controlled, scoped to recipient/model/purpose/run. Never put profiles in gateway logs or shared indices.
2. Coordination: reuse seat_flag, seat_bus, cross_invoke, swarm_ctl, alloc_watch and hzm_paths. One registry of seat IDs, provider/model family, supported operations, actual isolation, hosting, availability and quota evidence. Unknown is not available. Distinguish seat identity from provider account and human identity.
3. Transport: authenticated remote MCP or equivalent typed HTTPS interface for hosted clients; local stdio MCP for desktop clients that support it; manual packet fallback. Local daemon uses outbound authenticated polling or an owner-configured secure relay; no unauthenticated inbound port, no public filesystem, no automatic tunnel creation. Relay sees only authorized payloads; local-only data never leaves local boundary, including prompts and derived metadata.
4. Execution: existing local adapters behind server-side allowlists. No arbitrary command templates, flags, paths or environment variables from remote clients. Enforce OS-level isolation for untrusted workers; plan mode alone is not a security sandbox. Independent review requires noncontributor provenance and pinned inputs, not merely different model families.
5. Feedback: immutable request/receipt IDs, idempotency keys, durable async jobs, status/cancel/reconcile, bounded results and artifact manifests. Never retry an unknown launch until reconciled. Cancellation distinguishes requested from confirmed. Return compact summaries and scoped artifact references, not raw logs by default.

## Typed operations
- discover(project_id): authorized capabilities and compact seat registry.
- pickup(project_id, seat_id, revision, task): minimal boot view and relevant deltas.
- expand(project_id, cell_ids, level, revision): authorized bounded evidence.
- dispatch(project_id, target_seat, role, revision, task, scope_ids, grant_id, idempotency_key): validate before queueing; return job ID.
- status(job_id), result(job_id, cursor), cancel(job_id): ownership checks on every request.
- checkpoint(project_id, run_id, base_revision, typed_delta): validate placement and matching run; stage canonical changes for integrator.
- message(project_id, recipient, bounded_payload): reuse immutable bus.
No generic shell, unrestricted file reads, grant minting by model, arbitrary URL fetching or credential access.

## Provider matrix
| Seat/client | Preferred ingress | Execution/egress | Considerations |
|---|---|---|---|
| ChatGPT/Mira | supported custom remote MCP connector | gateway -> local adapters | verify account/workspace support, OAuth and write-tool availability; chat subscription is not API credit |
| Claude Code | local stdio MCP or supported remote MCP | existing claude_cli | pin CLI version, noninteractive auth, isolate tools, capture actual model and receipts |
| Claude Desktop/Web | supported MCP connector where enabled | gateway or mailbox | GUI session is not headless CLI; no UI scraping or session-cookie reuse |
| Dust | supported custom tool/MCP integration if enabled | gateway | verify workspace permissions, service identity, retention and billing; otherwise manual packet |
| Gemini CLI | local MCP or supported remote transport | existing gemini_cli | isolate auditor snapshot, verify auth and quota, no assumed read-only enforcement |
| Gemini Web | supported connector if available | mailbox fallback | do not assume CLI access or subscription portability |
| Antigravity | supported local integration | agy_cli / agy_service | version-probe service, reconcile async runs, snapshot auditor inputs |
| Codex native/WSL | local MCP or supported remote transport | codex_cli / wsl_codex_cli | path translation, distinct auth stores, sandbox and worktree ownership |
| Ollama/local workers | local stdio or direct adapter | ollama_cli | local-only payloads stay local; no cloud fallback |
| Background agents | supported scheduled integration | scoped polling/status | no assumed always-on access, explicit cadence and revocation |
| Future seats | capability negotiation | allowlisted adapter | deny unknown capabilities; manual fallback |

Provider capabilities are candidates to verify on actual installed versions and account entitlements, not claims of tested compatibility. Never route a private payload to a provider solely because a connector exists.

## Build sequence
A. Inspect current branch and active claims; implement local typed gateway over existing functions, synthetic registry and fake workers. No network exposure.
B. Add authentication/authorization middleware, bounded schemas, persistent queue, idempotency and audit receipts. Test denied paths, stale grants, path traversal, cross-project reads, injection, replay, duplicate dispatch, cancellation races, quota exhaustion, revoked profile, divergent revisions and independent-audit provenance.
C. Add local MCP transport; verify with installed clients using synthetic data. Add remote transport and owner-controlled relay only after threat review and explicit deployment approval. Use standard OAuth-compatible authentication supported by target hosts; no tokens in prompts or repositories.
D. Register actual providers one at a time; probe without inference first, then owner-authorized bounded synthetic invocation. Measure token overhead, end-to-end latency, retrieval volume and task fidelity. No paid API or new subscription without separate approval.
E. First real use: dispatch independent read-only review of hierarchical boot to Claude against pinned revision; retrieve receipt and findings. No self-clearance. Then compare hierarchical and existing boot with held-out fixtures.
F. Publish only public-safe protocol/code and synthetic fixtures; keep relay config, credentials, logs, private maps and actual grants local. Separate implementation, tests, independent review and release.

Acceptance: authenticated hosted seat can discover a permitted local worker, dispatch a bounded job, recover verified results after interruption and checkpoint knowledge without manual copy/paste; unauthorized operations fail closed. Local-only project never crosses hosted transport. Manual fallback remains available. No claim of permanent fix until real end-to-end deployment is verified.
