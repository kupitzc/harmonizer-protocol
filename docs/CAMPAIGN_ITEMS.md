# Campaign item format and commands

## What it adds

A per-project list of planned work items, keyed by Matrix coordinate, that any seat can read at pickup and claim before starting.

| Layer | Answers | Lifetime | Tool |
|---|---|---|---|
| Seat flag | What does this seat know, and what is it doing right now? | One per seat | `seat_flag.py` |
| `PROJECT_DELTA.md` | What changed, in prose? | Shared, edited by hand | — |
| **Campaign item** | **What work is planned at which depth, and who holds it?** | **One per work item, until done or dropped** | **`campaign.py`** |
| Matrix freeze | Who is editing these cells or files in the next hour? | Minutes to a day | `matrix_freeze.py` |

A claim is a planning record. It reserves no files (freeze for that), grants no release or approval authority, and is local until committed and pushed.

## Storage

Placement follows the seat flags: inside the repository for private and commercial projects, in the private Zone (`audit_lane/seat_flags/<project>/`) for public, local-only and unregistered ones.

```text
.hzm/
  PROJECT_DELTA.md
  CAMPAIGN.md            generated board: grid, open items, closed items, commands
  campaign/<id>.json     one record per work item (the source of truth)
  seats/<seat>.json
```

One file per item means two seats claiming different items in different clones merge cleanly in Git. `CAMPAIGN.md` is derived: on a merge conflict keep either side and run `campaign.py render`. Rendering reads no clock, so an unchanged plan renders byte-identically.

Item record (`harmonizer.campaign_item.v1`):

| Field | Meaning |
|---|---|
| `id` | Short slug, default from the first coordinate (`r34-t3`, `r34-t3-2`, …) |
| `scopes` | One or more coordinates in the freeze language: `R#·T#`, `R#` (whole row), `T#`, `NEW:<slug>`, `SINGLETON:<name>`, `FILE:<path>` |
| `title`, `next_step` | What the work is, and the next concrete action |
| `status` | `planned` → `claimed` → `in-progress` → `review-needed` → `done`; also `blocked` and `dropped` |
| `owner`, `reviewer` | The holding seat; the seat giving the independent read |
| `for_seat` | Only this seat may take it (the project lead's sign-offs) |
| `not_seats` | Seats that may not take it: globs (`mira*`) or a model family (`family:openai` keeps every seat of the drafter's family off its review) |
| `needs_review` | Cannot close until a seat other than the owner reads it |
| `blocked_on`, `depends_on` | What it waits for; items that must be done first |
| `links`, `commits` | Repo-relative paths or URLs; commit IDs |
| `reviewed_commits` | Commits the reader vouched for, fixed when they close the review |
| `history` | Last 40 transitions: time, acting seat, action, status, note |

Text passes the same guard as seat flags: no personal user paths, `local_private` references or secrets. Links must be repo-relative or URLs.

## Rules

- **Claim before you start.** `claim` refuses an item another seat holds (exit 4). `--force --reason` takes over a stale claim and records why. A claim untouched for 24 hours shows as stale (`~`).
- **Never collide with a freeze.** `claim` and `start` check active matrix freezes held by other seats against the item's scopes and their resolved source files (exit 4). `start --freeze 60` takes the freeze in the same step.
- **Independent reviews belong to a different seat and model family.** For a `--review` item the owner hands it over with `review`; another seat claims the review and closes it. The owner's seat never reads it, including parallel threads such as `claude-2`. A seat of the owner's model family (from the workspace adapter registry, else the seat name) needs `--force --reason`, recorded in the history, for when no other family is available. `not_seats` / `for_seat` apply to readers too.
- **Owner-gated changes.** Only the owner (or anyone on an unowned item) blocks, releases, drops or closes. Anyone may add a next step, link or commit with `note`; the history records who.
- **Recording observed work is allowed.** `add --status in-progress --owner <seat>` records work a seat is already doing (seen in its flag or freeze); the history says who recorded it.

## Commands

```text
campaign.py --repo <id> view [--all] [--seat me]       grid + open items, live freezes, stale claims
campaign.py --repo <id> view --depth D0 --seat me       counts, your items, reviews you may take
campaign.py --repo <id> list [--status ...] [--closed]  one line per item
campaign.py --repo <id> show <item>                      record and history
campaign.py --repo <id> add --coord R34.T3 --title "..." [--next ...] [--review] [--for lead]
                         [--not "mira*"] [--depends <item>] [--status blocked --why "..."]
campaign.py --repo <id> claim|start|review|block|done|drop|release|note <item> --seat <seat> ...
campaign.py --repo <id> render                           rewrite CAMPAIGN.md
```

With `--json`, `view` and `list` give open items without their history. `left_out` says what's missing and how to get it: `--closed`, `--include-history`, or `view --depth D2` for everything. An item's `waiting_on`, `stale` and `freeze` appear only when they apply.

`--seat` defaults to `HZM_SEAT`. Exit codes match `matrix_freeze.py`: 0 pass, 1 fail, 2 usage, 4 conflict.

The grid shows rows with open work (or every register row with `--all`). The `Row` column holds whole-row items such as sign-offs; `T1 Quick`, `T2 Long`, `T3 Paper` and `T4 Trail` hold cells. When the project has a coordinate register, `.` marks a published cell with nothing open and a blank marks a cell that does not exist.

```text
     Topic                         Row          T1 Quick  T2 Long  T3 Paper  T4 Trail
R34  Synthetic survey review       o for lead  .         .        > claude  !
```

Glyphs: `o` planned, `c` claimed, `>` in progress, `R` review needed (`R ?` until a reader claims it), `!` blocked, `+N` more items in the cell, `~` stale claim.

## Pickup

`seat_flag.py pickup` prints a campaign block after the freezes: the headline counts, your items, reviews you may take, up to five planned items you may claim whose dependencies are done, blocked items and stale claims. `--brief` keeps only the counts, your items and reviews wanted. An unreadable item never breaks a pickup; it shows as an error line.

## Workflow for a seat

1. `seat_flag.py pickup --seat me --repo <id>`: read the campaign block.
2. `campaign.py --repo <id> claim <item> --seat me` (or `start <item> --freeze 60` when editing now).
3. Work. `note <item> --next "..."` when the next step changes; `block <item> --why "..."` when stuck.
4. `review <item>` for work that needs a reader, otherwise `done <item> --commit <sha>`. List the commits first with `note <item> --commit <sha>`, using at least seven characters of each ID.
5. Share these records only through the project's authorized private coordination storage.

## Reviews and the commit log

A commit can't be edited after someone reviews it, so its `Audited-by: none` line stays. `seat_commit.py log` fills the gap from this board. When a reader closes a review, the commits they name with `done --commit` count as audited. If they name none, the commits listed at that moment count. A commit linked afterwards doesn't. The reader must also be a different seat and model family from the commit's `Built-by`.

Before a push, this exits 1 if any commit going out has no independent audit:

```text
seat_commit.py log --repo <id> --range origin/main..HEAD --unaudited --check
```

## Not in scope

- No automatic sync between clones beyond Git. Pull before claiming when another machine is active.
- No approval credit. Closing a review item records the read; approvals stay in the project's own register.
- No public protocol text yet. The record above can serve as a starting point for a standards proposal.
