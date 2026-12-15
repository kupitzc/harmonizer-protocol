# Contributing Cloud or GPU Compute to Human AI Cockpit

You can contribute spare GPU hardware, cloud inference endpoints, or budget-capped API credits directly into a Human AI Cockpit (`hzm-cockpit`) workspace with **zero vendor lock-in, full donor revocability, and strict public-only privacy isolation**.

---

## Option 1 — Share a Spare GPU / Cloud Server (OpenAI-Compatible HTTPS Node)

Any OpenAI-compatible inference server (`vLLM`, `Ollama`, `llama.cpp`, `SGLang`, or `LiteLLM`) behind an HTTPS reverse proxy with a bearer token plugs straight into `free_swarm.py` (`hzm-swarm`) and appears automatically in the live RGB HUD (`cockpit_hud.py`).

### Quick donor server checklist (2 minutes)
1. **Run your inference server locally on the GPU box** (bound to `127.0.0.1` so it is never exposed unauthenticated):
   - **vLLM example:**
     ```sh
     vllm serve Qwen/Qwen2.5-Coder-32B-Instruct \
       --host 127.0.0.1 --port 8000 \
       --api-key "donor_$(openssl rand -hex 24)"
     ```
   - **Ollama + Caddy/Cloudflare Tunnel example:** run Ollama on `127.0.0.1:11434` (which already exposes `/v1/chat/completions` and `/v1/models`) behind Caddy, Nginx, Tailscale Funnel, or a Cloudflare Tunnel that enforces HTTPS TLS + a `Bearer` token header check.
2. **Verify your endpoint returns models over HTTPS:**
   ```sh
   curl -H "Authorization: Bearer YOUR_DONOR_TOKEN" https://your-node.example.org/v1/models
   ```
3. **Send the connection handoff privately** to the cockpit operator (for Colin Kupitz's open-science workspace: **kupitzc@gmail.com**, subject `Compute Node Contribution for hzm-cockpit`):
   - HTTPS base URL (`https://your-node.example.org/v1`)
   - Default model ID (e.g., `Qwen/Qwen2.5-Coder-32B-Instruct`)
   - Scoped bearer token (you can rotate, rate-limit, or revoke it anytime)
   - Optional label & preferred usage hours / rate cap

### How the cockpit operator links your node (1 command)
```sh
python -B tools/free_swarm.py add-node \
  --id donor-gpu \
  --url https://your-node.example.org/v1 \
  --model Qwen/Qwen2.5-Coder-32B-Instruct \
  --label "Donor GPU"

# Verify live connectivity and model list
python -B tools/free_swarm.py probe --live
```

Once linked, your node automatically participates in `free_swarm.py run` and `fanout`, respects HTTP `429` / `Retry-After` / `x-ratelimit-*` backoff headers, and appears live inside the **Beast Mode** drawer of `cockpit_hud.py` (remove anytime via `free_swarm.py remove-node --id donor-gpu`).

---

## Option 2 — Sponsor a Budget-Capped API Key

If you prefer not to host hardware, you can create a **hard-capped, revocable API key** on any OpenAI-compatible provider (OpenRouter, Groq, Cerebras, Fireworks, Together, NVIDIA NIM, Anthropic, or OpenAI), set your exact spend cap (e.g. $20-$500), and share it privately with **kupitzc@gmail.com**. The operator stores it exclusively inside the locked out-of-repo vault (`~/.config/hzm-auth/free_compute.json`, outside every Git repository).

---

## Option 3 — Voluntary Financial Support (Ko-fi)

Direct monetary support with zero paywalls, subscriptions, or strings attached:
- **Ko-fi:** https://ko-fi.com/kupitzc

---

## Security & Privacy Guarantees for Donors and Operators

- **TLS enforced by default:** `add-node` rejects unencrypted `http://` URLs on non-LAN hosts, refuses embedded credentials in URLs, and blocks HTTP `3xx` redirects so bearer tokens can never be forwarded to a third party.
- **Public-only data boundary:** Every contributed node is strictly classified `local_only_safe=False` (`community_public_only`). Under `--privacy local_only`, prompts never leave local loopback hardware; under `--privacy public_safe`, `free_swarm.py` scans prompts fail-closed for secret tokens, private keys, and local-private paths before dispatch.
- **Zero lock-in:** Donors keep 100% control over rate limits, spending caps, uptime windows, and instant token revocation.
