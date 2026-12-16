# Getting Started — Plug In & Activate Your Cockpit (5 Minutes)

Zero external Python dependencies (Python 3.11+ stdlib only). Follow these five steps in order to stand up a boundary-safe multi-AI workspace, plug in your models and repos, and start running reproducible work.

| Need | Jump to |
|---|---|
| 60-second synthetic demo first | [FIRST_RUN.md](FIRST_RUN.md) (`python -B tools/demo.py`) |
| Daily CLI reference (`hzm boot`, flags, freezes, commits, bundles) | [WORKSPACE.md](WORKSPACE.md) |
| Private cognition profile / Knowledge Mapper boundaries | [ONBOARDING.md](ONBOARDING.md) |

---

## Step 1 — Run the 60-Second Workspace Bootstrapper (Choose Your Automation Level)

Clone `harmonizer-cockpit` (or `harmonizer-protocol`) and run the guided setup script — it asks whether you want **Option 1: Manual copy-paste** (zero edits to your shell profile, PATH, or Windows Registry) or **Option 2: Open the floodgates** (installs global `hzm-hud`, `hzm-flag`, `hzm-swarm`, `hzm-publish`, `hzm-inbox` commands into `~/.local/bin`, persists `HZM_ROOT` / `HZM_AUTH_DIR`, and launches the silent RGB HUD automatically):

```sh
# Guided interactive setup (prompts for boundaries + Manual vs Floodgates mode)
python -B tools/cockpit_init.py
```

*(Non-interactive examples:)*

```sh
# Path A — Manual / zero-surprise (touches ONLY --root and --vault; prints copy-paste env lines)
python -B tools/cockpit_init.py \
  --root ~/my-cockpit \
  --private-repo lab=~/code/my-private-lab \
  --public-repo site=~/code/my-public-site \
  --local-only vault=~/my-cockpit/local_private \
  --non-interactive

# Path B — Open the floodgates (also installs global hzm-* commands, persists env/PATH, launches HUD)
python -B tools/cockpit_init.py \
  --root ~/my-cockpit \
  --private-repo lab=~/code/my-private-lab \
  --public-repo site=~/code/my-public-site \
  --local-only vault=~/my-cockpit/local_private \
  --floodgates --non-interactive
```

What this sets up and verifies automatically:
- **`HZM_ROOT` outside Git:** refuses to initialize inside any existing `.git` repository so workspace state never leaks into a public push.
- **Explicit visibility boundaries (`projects.json`):** separates `private` (working repos), `public` (published sites/packages), and `local-only` (sensitive personal/client/legal folders — refuses Git). Also blocks any `private` or `local-only` path nested inside a `public` directory.
- **Out-of-repo Auth Vault (`HZM_AUTH_DIR`, default `~/.config/hzm-auth`):** owner-locked credentials directory strictly outside `HZM_ROOT` and Git.
- **Human Campaign Drop-Box (`active-campaign-plans.txt` + `human-project-management/`):** one scratchpad file where you can dump rough notes or direct seat tasks (`For Claude: ...`, `@codex ...`).
- **Environment probe:** detects locally installed AI CLIs (`claude`, `codex`, `gemini`, `agy`, `opencode`, `ollama`, `gh`, `git`) and NVIDIA GPU with zero tokens spent.

Persist the two printed environment variables (`HZM_ROOT` and `HZM_AUTH_DIR`) in your shell profile (or User env vars on Windows).

---

## Step 2 — Plug In Your AI Seats, Free Swarmers & Publish Vault

Check which AI CLIs and free-tier worker models are armed right now:

```sh
# 1. Verify installed frontier & local CLIs (zero tokens)
python -B tools/cross_invoke.py probe --versions

# 2. (Optional) Arm free-tier OpenAI-compatible worker models for parallel sub-tasks
python -B tools/free_swarm.py catalog
python -B tools/free_swarm.py add-key --vendor groq
python -B tools/free_swarm.py probe --live

# 3. (Optional) Check shared upload/publish channels (GitHub, Zenodo, YouTube, X/FB free intents, etc.)
python -B tools/publish_gate.py probe
```

All API keys and OAuth tokens stay strictly inside your locked `HZM_AUTH_DIR` outside every repo, so every AI seat shares them safely without duplicating secrets.

---

## Step 3 — Launch the Live RGB Alloc, CPU/GPU & Campaign HUD

```sh
python -B tools/cockpit_hud.py --detach
```

Opens **http://127.0.0.1:8787/** silently in the background (stop anytime with `--stop`, or print raw JSON with `--once`):
- Tracks **Antigravity (`google`)**, **Gemini App/Live (`gemini_app`)**, **ChatGPT/Codex (`openai`)**, **Claude (`anthropic`)**, and **Local GPU/Ollama (`local_oss`)** with 1-tap `5H TAP` presets and an inline `CALIBRATE %` modal backed by `alloc_watch.py`.
- Shows live **CPU / RAM / GPU / VRAM sparklines**, active seat flags, matrix freezes, campaign hub items, publish channel LEDs, and an expandable **Beast Mode** drawer showing live HTTP rate-limit headers (`LIVE HDR`) for all 11 free-compute swarmer vendors.

---

## Step 4 — (Optional, Private Session Only) Run Knowledge Mapper & Codify Your Cognition

Once your workspace boundaries are live, calibrate your personal AI interactions so assistants stop over-explaining what you mastered and proactively flag assumptions in areas you half-remember or took on trust.

**Keep your personal map and cognition profile strictly in your private OS account / private space — never inside a public repo or shared teammate default.**

Open a **private** AI chat that can read `skills/knowledge-mapper/SKILL.md` and `skills/codify-your-cognition/SKILL.md`, and paste:

> Read `skills/knowledge-mapper/SKILL.md` and `skills/codify-your-cognition/SKILL.md`. Interview me in Build Mode to build my personal knowledge map (what I know well, what is rusty, and what I take on trust) and start a small evidence-backed cognition profile from 1–2 examples of my own pre-AI work. Confirm every claim with me explicitly, run `skills/knowledge-mapper/scripts/check_map.py` privately, and save the accepted files ONLY in my private personal space — never in a shared or public repo.

See [ONBOARDING.md](ONBOARDING.md) for full personal-space and multi-person isolation rules.

---

## Step 5 — Activate the Science & Engineering Loop

1. **Align fresh AI threads in 30 seconds:** point every new seat to your `START_HERE.md` and the [Harmonizer Lexicon](https://github.com/kupitzc/harmonizer-lexicon) so `seat`, `delta`, `kappa`, `flag`, `freeze`, `audit`, and `receipt` mean the exact same thing across Claude, Codex, Gemini, and local Ollama.
2. **Capture ideas & route work from one file:** jot plans or directives into `active-campaign-plans.txt` and run:
   ```sh
   python -B tools/campaign_inbox.py dispatch --purge
   ```
3. **Calibrate checkpoints to incursion depth (`D0`–`D4`):**
   ```sh
   # Single-call coarsest-exact boot packet (replaces separate flag/bus/freeze/alloc calls)
   hzm boot --repo <project-id> --seat <seat>
   # Equivalent direct call: python -B tools/seat_flag.py pickup --repo <project-id> --seat <seat> --packet

   # For multi-file builds, shared files, audits, or multi-seat work (D2-D4):
   hzm flag start --repo <project-id> --seat <seat> --task "<task>" --mode gsd --role builder --depth D2 --json
   # ... build, test, or pack a SHA-256 audit ZIP for a cloud auditor (`hzm bundle pack ...`) ...
   hzm flag stop --repo <project-id> --seat <seat> --run-id <RUN_ID> --knows "<verified>"
   ```
4. **Verify zero private leaks before ANY public push:**
   ```sh
   python -B tools/check_public_history.py /path/to/your-public-repo
   ```
   *(And if you installed the `harmonizer-protocol` CLI, run `hzm check` against your workspace manifest to verify routing boundaries statically and on disk.)*
