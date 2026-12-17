#!/usr/bin/env python3
"""Campaign plan: planned Matrix work by coordinate, depth and working status.

Each work item is one JSON record in the project's Harmonizer state directory
(`.hzm/campaign/<id>.json` for a private project, the private Zone otherwise).
Every change regenerates the board at `.hzm/CAMPAIGN.md`. Seats add, claim,
start, hand for review, block, finish or drop items, and `view` prints the
Matrix grid (rows x tiers) with a status glyph and the holding seat per cell.

A claim or start never overlaps an active matrix freeze held by another seat.
A claim is a planning record: it reserves no files (freeze for that), grants no
release authority and is local until committed and pushed.

Exit codes: 0 PASS, 1 FAIL, 2 usage, 4 CONFLICT (held by another seat or frozen).
"""

from __future__ import annotations

import argparse
import fnmatch
import io
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import matrix_freeze as mf
import seat_flag as sf

ITEM_SCHEMA = "harmonizer.campaign_item.v1"
STATUSES = ("planned", "claimed", "in-progress", "review-needed", "blocked", "done", "dropped")
LANES = ("human_action", "human_directed_ai", "ai_only")
OPEN = ("planned", "claimed", "in-progress", "review-needed", "blocked")
CLOSED = ("done", "dropped")
GLYPH = {
    "planned": "o",
    "claimed": "c",
    "in-progress": ">",
    "review-needed": "R",
    "blocked": "!",
    "done": "x",
    "dropped": "-",
}
# A cell holding several items shows the most urgent one first.
URGENCY = ("blocked", "review-needed", "in-progress", "claimed", "planned", "done", "dropped")
TIER_LABELS = {1: "T1 Quick", 2: "T2 Long", 3: "T3 Paper", 4: "T4 Trail"}
LEGEND = (
    "o planned · c claimed · > in progress · R review needed (? = no reader yet) · ! blocked"
    " · . published, nothing open · blank: no cell · +N more items · ~ stale claim"
)
ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RESERVED_RE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?")
REGISTER_ROW_RE = re.compile(r"^\|\s*R(\d+)\s*[·.]\s*T(\d+)\s*\|\s*([^|]*?)\s*\|")
STALE_HOURS = 24
HISTORY_KEEP = 40
LOCK_STALE_SECONDS = 30.0
LOCK_TIMEOUT_SECONDS = 5.0
EXIT_PASS, EXIT_FAIL, EXIT_CONFLICT = 0, 1, 4

TEXT_FIELDS = (
    "title", "lane", "next_step", "blocked_on", "owner", "reviewer", "for_seat",
    "created_utc", "created_by", "updated_utc", "updated_by",
)
LIST_FIELDS = ("scopes", "not_seats", "depends_on", "links", "commits", "reviewed_commits")


class Conflict(Exception):
    """Another seat holds the item, or an active freeze overlaps its scopes."""

    def __init__(self, message: str, details: list | None = None):
        super().__init__(message)
        self.details = details or []


@dataclass(frozen=True)
class Ctx:
    root: Path
    repo_id: str
    repo_path: Path
    visibility: str
    placement: str
    state: Path
    items: Path
    board: Path


# --------------------------------------------------------------------------- paths


def context_for(
    root: Path, repo_id: str, repo_path: Path, visibility: str, state: Path, placement: str
) -> Ctx:
    items, board = state / "campaign", state / "CAMPAIGN.md"
    for path in (state, items, board):
        if path.is_symlink():
            raise ValueError("Refusing a redirected campaign path")
    return Ctx(root, repo_id, repo_path, visibility, placement, state, items, board)


def open_campaign(root: Path, repo_arg: str) -> Ctx:
    repo_id, repo_path, vis = sf.resolve_repo(root, repo_arg)
    if not repo_path.is_dir():
        raise ValueError(f"{repo_id} is missing. Check the workspace mapping.")
    state, placement = sf.hzm_state_dir(root, repo_id, repo_path, vis)
    return context_for(root, repo_id, repo_path, vis, state, placement)


def _item_id(value: str) -> str:
    name = value.strip().lower()
    if not ITEM_ID_RE.fullmatch(name) or RESERVED_RE.fullmatch(name):
        raise ValueError(f"Invalid item ID: {value!r}. Use lowercase letters, digits, '.', '_' or '-'.")
    return name


def _item_path(ctx: Ctx, item_id: str) -> Path:
    return ctx.items / f"{_item_id(item_id)}.json"


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


# --------------------------------------------------------------------------- records


def _read_item(path: Path, repo_id: str) -> dict:
    if path.is_symlink():
        raise ValueError(f"Redirected campaign item {path.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Unreadable campaign item {path.name}: {exc}") from None
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != ITEM_SCHEMA
        or data.get("id") != path.stem
        or data.get("repo_id") != repo_id
    ):
        raise ValueError(f"Wrong schema or identity in campaign item {path.name}")
    if data.get("status") not in STATUSES:
        raise ValueError(f"Unknown status in campaign item {path.name}")
    if data.get("lane") is not None and data.get("lane") not in LANES:
        raise ValueError(f"Unknown lane in campaign item {path.name}")
    if any(data.get(k) is not None and not isinstance(data[k], str) for k in TEXT_FIELDS):
        raise ValueError(f"Invalid text field in campaign item {path.name}")
    for key in LIST_FIELDS:
        values = data.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
            raise ValueError(f"Invalid {key} in campaign item {path.name}")
    if not data.get("scopes") or not (data.get("title") or "").strip():
        raise ValueError(f"Campaign item {path.name} needs a title and at least one coordinate")
    for scope in data["scopes"]:
        mf.parse_scope(scope)
    if not isinstance(data.get("needs_review", False), bool):
        raise ValueError(f"Invalid needs_review in campaign item {path.name}")
    history = data.get("history", [])
    if not isinstance(history, list) or any(not isinstance(h, dict) for h in history):
        raise ValueError(f"Invalid history in campaign item {path.name}")
    return data


def load_items(ctx: Ctx) -> dict[str, dict]:
    if not ctx.items.is_dir():
        return {}
    return {p.stem: _read_item(p, ctx.repo_id) for p in sorted(ctx.items.glob("*.json"))}


def _write_text_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, prefix=".campaign-", delete=False
    ) as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        except (OSError, UnicodeError, ValueError):
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _write_item(path: Path, item: dict) -> None:
    _write_text_atomic(path, json.dumps(item, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def campaign_lock(items_dir: Path) -> Iterator[None]:
    """Serialize read-modify-write on one machine. Git merges cover remote seats."""
    items_dir.mkdir(parents=True, exist_ok=True)
    lock = items_dir / ".lock"
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
                    lock.rmdir()
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise ValueError(
                    "Campaign update in progress. If a worker was interrupted, remove the empty "
                    "campaign/.lock folder."
                ) from None
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            lock.rmdir()
        except FileNotFoundError:
            pass


def _check_item_text(item: dict) -> None:
    fields = [str(item.get(k) or "") for k in TEXT_FIELDS]
    fields += [v for k in LIST_FIELDS for v in item.get(k, [])]
    try:
        sf._check_safe_text(fields)
    except ValueError as exc:
        raise ValueError(str(exc).replace("seat flag", "campaign item")) from None
    for link in item.get("links", []):
        if re.match(r"^[A-Za-z]:[\\/]", link) or link.startswith(("/", "\\")):
            raise ValueError(f"Links must be repo-relative paths or URLs, got {link!r}")
    for commit in item.get("commits", []):
        if not sf.COMMIT_RE.fullmatch(commit):
            raise ValueError(f"Expected a hexadecimal Git commit ID, got {commit!r}")


def _scopes(raw: list[str]) -> list[str]:
    out: list[str] = []
    for value in raw:
        for part in value.replace(",", " ").split():
            canon = mf.parse_scope(part).canonical
            if canon not in out:
                out.append(canon)
    if not out:
        raise ValueError("Give at least one coordinate: R#·T#, R#, T#, NEW:<slug> or SINGLETON:<name>")
    return out


def _log(item: dict, stamp: str, seat: str, action: str, note: str) -> None:
    entry = {"utc": stamp, "seat": seat, "action": action, "status": item["status"]}
    if note:
        entry["note"] = note
    item["history"] = (item.get("history", []) + [entry])[-HISTORY_KEEP:]


# --------------------------------------------------------------------------- rules


def _excluded(item: dict, seat: str, root: Path | None = None) -> str | None:
    holder = item.get("for_seat")
    if holder and seat != holder:
        # The hold covers doing the work. Once the holder asks for a review, someone else has to
        # read it. A hold for Colin, or for a chosen reader, never opens.
        wants_reader = item.get("status") == "review-needed" and holder == item.get("owner")
        if not wants_reader or sf.seat_family(root, holder) == "human":
            return f"{item['id']} is for {holder}"
    for pattern in item.get("not_seats", []):
        # "family:openai" excludes every seat of that model family (e.g. the drafter's).
        if pattern.startswith("family:"):
            hit = sf.seat_family(root, seat) == pattern.split(":", 1)[1]
        else:
            hit = fnmatch.fnmatchcase(seat, pattern)
        if hit:
            return (
                f"{seat} may not take {item['id']} (excluded: {pattern}). "
                "Independent reviews belong to a different seat."
            )
    return None


def held_for(item: dict, seat: str) -> bool:
    """Work reserved for this seat that nobody has claimed yet."""
    return item.get("for_seat") == seat and not item.get("owner") and item["status"] != "review-needed"


def _require_allowed(item: dict, seat: str, root: Path | None = None) -> None:
    reason = _excluded(item, seat, root)
    if reason:
        raise Conflict(reason)


def _require_reader(root: Path, item: dict, seat: str, args: argparse.Namespace) -> str:
    """The independent read: never the owner's seat, and another model family when one is
    available (SWARM_PROTOCOL cross-model rule). Returns a history note for an accepted
    same-family read, which needs --force --reason."""
    owner = item.get("owner")
    issue = sf.independence_issue(root, owner, seat) if owner else None
    if not issue:
        return ""
    if sf.base_seat(owner) == sf.base_seat(seat):
        raise Conflict(f"{issue}. Independent reviews belong to a different seat.")
    if getattr(args, "force", False):
        if not (getattr(args, "reason", "") or "").strip():
            raise ValueError("--force needs a --reason, recorded in the item's history")
        return f"same-family read accepted ({issue}): {args.reason.strip()}"
    raise Conflict(
        f"{issue}. Ask a seat from another model family, or use --force --reason when none is available."
    )


def _require_owner(item: dict, seat: str, args: argparse.Namespace, verb: str) -> str:
    """Owner-gated changes. Unowned items are open to any seat. Returns a history note."""
    owner = item.get("owner")
    if not owner or owner == seat:
        return ""
    if getattr(args, "force", False):
        if not (getattr(args, "reason", "") or "").strip():
            raise ValueError("--force needs a --reason, recorded in the item's history")
        return f"overrode {owner}: {args.reason.strip()}"
    raise Conflict(
        f"{item['id']} is held by {owner} ({item['status']}, last update {item.get('updated_utc')}). "
        f"Ask {owner} to {verb} it, or use --force --reason if the claim is stale."
    )


FreezeView = tuple[list[tuple[Path, dict]], dict[str, str]]


def freeze_view(root: Path, as_of: datetime | None = None) -> FreezeView:
    """Active freezes and the coordinate map, read once. Pass it to freeze_conflicts to check many items."""
    try:
        coords_map = mf.load_coords_map(mf.discover_coords_path(root, None))
    except (OSError, ValueError, KeyError, TypeError):
        coords_map = {}
    active, _ = mf.load_leases(mf.default_freeze_dir(root, None), as_of or datetime.now(UTC))
    return active, coords_map


def freeze_conflicts(root: Path, seat: str, scopes: list[str], as_of: datetime | None = None,
                     view: FreezeView | None = None) -> list[dict]:
    """Active freezes held by other seats that overlap these scopes or their source files.

    Without a view it reads the disk now. Claims and starts must do that, never reuse an earlier read.
    """
    active, coords_map = view if view is not None else freeze_view(root, as_of)
    parsed = [mf.parse_scope(s) for s in scopes]
    files = mf.resolve_scope_files(parsed, coords_map)
    return mf.find_conflicts(seat, parsed, files, active, coords_map)


def _require_no_freeze(ctx: Ctx, seat: str, item: dict, as_of: datetime) -> None:
    hits = freeze_conflicts(ctx.root, seat, item["scopes"], as_of)
    if hits:
        held = "; ".join(
            f"{h.get('owner_seat')} holds {', '.join(h.get('owner_scopes', []))} until {h.get('expires_utc')}"
            for h in hits
        )
        raise Conflict(f"Active matrix freeze overlaps {item['id']}: {held}", hits)


def acquire_freeze(root: Path, seat: str, scopes: list[str], ttl: int, note: str) -> dict:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = mf.main(
            ["--root", str(root), "--json", "freeze", "--seat", seat, "--scope", *scopes,
             "--ttl", str(ttl), "--note", note]
        )
    out = buf.getvalue().strip()
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        payload = {"error": out}
    if code == mf.EXIT_CONFLICT:
        raise Conflict("Freeze refused: another seat holds an overlapping scope", payload.get("conflicts", []))
    if code != 0:
        raise ValueError(f"Freeze failed: {payload.get('error') or out}")
    return payload["lease"]


# --------------------------------------------------------------------------- display


def _parse_safe(scope: str):
    try:
        return mf.parse_scope(scope)
    except ValueError:
        return None


def _sort_key(item: dict) -> tuple:
    first = _parse_safe(item["scopes"][0])
    row = first.row if first and first.row else 10**6
    tier = first.tier if first and first.tier else 0
    return (URGENCY.index(item["status"]), row, tier, item["id"])


def _coords_short(scopes: list[str], keep: int = 2) -> str:
    if len(scopes) <= keep + 1:
        return " ".join(scopes)
    return " ".join(scopes[:keep]) + f" +{len(scopes) - keep}"


def _who(item: dict) -> str:
    if item.get("owner"):
        return item["owner"]
    if item.get("for_seat"):
        return f"for {item['for_seat']}"
    return "-"


def _stale(item: dict, now: datetime | None, hours: float) -> bool:
    if now is None or item["status"] not in ("claimed", "in-progress"):
        return False
    try:
        return now - sf._utc(item["updated_utc"]) > timedelta(hours=hours)
    except (TypeError, ValueError):
        return False


def _waiting_on(item: dict, items: dict[str, dict]) -> list[str]:
    return [d for d in item.get("depends_on", []) if items.get(d, {}).get("status") != "done"]


def _review_text(item: dict) -> str:
    if item["status"] != "review-needed":
        return ""
    if item.get("reviewer"):
        return f"review: {item['reviewer']} is reading"
    owner = item.get("owner") or ""
    family = sf.seat_family(None, owner) if owner else "unknown"
    who = f"a seat outside {owner}'s model family ({family})" if family != "unknown" else (
        f"any seat except {owner}" if owner else "any seat"
    )
    extra = item.get("not_seats", [])
    return f"review: open to {who}" + (f", not {', '.join(extra)}" if extra else "")


def summary_line(item: dict, items: dict[str, dict] | None = None) -> str:
    tail = item.get("blocked_on") if item["status"] == "blocked" else item.get("next_step")
    tail = tail or item["title"]
    extra = []
    if item["status"] == "review-needed":
        extra.append(_review_text(item))
    if items is not None and _waiting_on(item, items):
        extra.append("after " + ", ".join(_waiting_on(item, items)))
    who = _who(item)
    return (
        f"{GLYPH[item['status']]} {item['id']} [{_coords_short(item['scopes'])}]"
        + (f" {who}" if who != "-" else "")
        + f" — {tail}"
        + (f" ({'; '.join(extra)})" if extra else "")
    )


def _counts(items: dict[str, dict]) -> dict[str, int]:
    counts = {s: 0 for s in STATUSES}
    for item in items.values():
        counts[item["status"]] += 1
    return counts


def headline(items: dict[str, dict]) -> str:
    c = _counts(items)
    n_open = sum(c[s] for s in OPEN)
    parts = [f"{c[s]} {s.replace('-', ' ')}" for s in OPEN if c[s]]
    return (
        f"{len(items)} items · {n_open} open"
        + (f" ({', '.join(parts)})" if parts else "")
        + f" · {c['done']} done"
        + (f" · {c['dropped']} dropped" if c["dropped"] else "")
    )


def read_register(ctx: Ctx) -> tuple[set[tuple[int, int]], dict[int, str]] | None:
    """Existing cells and row topics from the project's coordinate register, if it has one."""
    try:
        path = mf.discover_coords_path(ctx.root, None)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not path or not Path(path).is_file() or Path(path).is_symlink():
        return None
    if not Path(path).resolve().is_relative_to(ctx.repo_path.resolve()):
        return None
    cells: set[tuple[int, int]] = set()
    topics: dict[int, str] = {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        m = REGISTER_ROW_RE.match(line.strip())
        if m:
            row, tier = int(m.group(1)), int(m.group(2))
            cells.add((row, tier))
            topics.setdefault(row, m.group(3).strip())
    return (cells, topics) if cells else None


def _active_leases(root: Path, now: datetime) -> list[dict]:
    try:
        active, _ = mf.load_leases(mf.default_freeze_dir(root, None), now)
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [lease for _, lease in active]


def _freeze_note(item: dict, leases: list[dict]) -> str:
    mine = [p for p in (_parse_safe(s) for s in item["scopes"]) if p]
    notes = []
    for lease in leases:
        theirs = [p for p in (_parse_safe(s) for s in lease.get("scopes", [])) if p]
        if any(mf.scopes_overlap(a, b) for a in mine for b in theirs):
            notes.append(
                f"{lease.get('seat')} froze {', '.join(lease.get('scopes', []))} until {lease.get('expires_utc')}"
            )
    return "; ".join(notes)


def grid(
    items: dict[str, dict],
    register: tuple[set[tuple[int, int]], dict[int, str]] | None,
    *,
    now: datetime | None = None,
    stale_hours: float = STALE_HOURS,
    all_rows: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (grid lines, outside-the-grid entries) for open items."""
    cells: dict[tuple[int, int], list[dict]] = {}
    rows: dict[int, list[dict]] = {}
    outside: list[str] = []
    for item in sorted(items.values(), key=_sort_key):
        if item["status"] not in OPEN:
            continue
        for scope in item["scopes"]:
            p = _parse_safe(scope)
            if p and p.kind == "cell":
                cells.setdefault((p.row, p.tier), []).append(item)
            elif p and p.kind == "row":
                rows.setdefault(p.row, []).append(item)
            else:
                label = scope if not p or p.kind != "tier" else f"all rows · {scope}"
                who = _who(item)
                outside.append(
                    f"{GLYPH[item['status']]} {label}" + (f" {who}" if who != "-" else "") + f" ({item['id']})"
                )
    present, topics = register or (set(), {})
    shown = {r for r, _ in cells} | set(rows)
    if all_rows:
        shown |= {r for r, _ in present}
    if not shown:
        return [], outside
    max_tier = max([4] + [t for _, t in cells] + ([t for _, t in present] if all_rows else []))
    tiers = list(range(1, max_tier + 1))

    def text(entries: list[dict], exists: bool) -> str:
        if not entries:
            return "." if exists else ""
        top = entries[0]
        if top["status"] == "review-needed":
            body = "R " + (top.get("reviewer") or "?")
        else:
            who = top.get("owner") or (f"for {top['for_seat']}" if top.get("for_seat") else "")
            body = GLYPH[top["status"]] + (f" {who}" if who else "")
        if _stale(top, now, stale_hours):
            body += "~"
        return body + (f" +{len(entries) - 1}" if len(entries) > 1 else "")

    header = ["", "Topic", "Row"] + [TIER_LABELS.get(t, f"T{t}") for t in tiers]
    table = []
    for r in sorted(shown):
        topic = topics.get(r, "")
        topic = topic if len(topic) <= 28 else topic[:27] + "…"
        line = [f"R{r}", topic, text(rows.get(r, []), False)]
        line += [text(cells.get((r, t), []), (r, t) in present) for t in tiers]
        table.append(line)
    if not topics:
        header.pop(1)
        table = [line[:1] + line[2:] for line in table]
    widths = [max(len(row[i]) for row in [header, *table]) for i in range(len(header))]
    def fmt(row: list[str]) -> str:
        return "  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip()

    return [fmt(header)] + [fmt(row) for row in table], outside


def compact(item: dict, items: dict[str, dict], now: datetime, leases: list[dict],
            stale_hours: float = STALE_HOURS) -> dict:
    """The item without its history, plus what a reader couldn't work out from this reply alone:
    unfinished dependencies (which may be closed items), a stale claim and any freeze on it."""
    out = {k: v for k, v in item.items() if k != "history"}
    extra = {
        "waiting_on": _waiting_on(item, items) if item["status"] in OPEN else [],
        "stale": _stale(item, now, stale_hours),
        "freeze": _freeze_note(item, leases),
    }
    return {**out, **{k: v for k, v in extra.items() if v}}


def _shown(root: Path, items: dict[str, dict], picked: list[dict], now: datetime, *, history: bool,
           stale_hours: float = STALE_HOURS) -> dict:
    """The items part of a JSON reply, with a note of anything left out and how to get it."""
    leases = _active_leases(root, now)
    short = [compact(i, items, now, leases, stale_hours) for i in picked]
    if history:
        short = [{**s, "history": i.get("history", [])} for s, i in zip(short, picked)]
    out: dict = {"items": short}
    left_out = {}
    if not history and picked:
        left_out["history"] = "--include-history, or show <id>"
    ids = {i["id"] for i in picked}
    closed = sum(1 for i in items.values() if i["status"] in CLOSED and i["id"] not in ids)
    if closed:
        left_out["closed"] = f"{closed} done or dropped: --closed"
    if left_out:
        out["left_out"] = left_out
    return out


def view_lines(ctx: Ctx, items: dict[str, dict], *, now: datetime | None, stale_hours: float = STALE_HOURS,
               all_rows: bool = False, seat: str | None = None) -> list[str]:
    register = read_register(ctx)
    lines = [f"Campaign · {ctx.repo_id} · {headline(items)}"]
    if not items:
        return lines + ["(no items yet: add one with campaign.py add --repo ... --coord R#·T# --title ...)"]
    grid_rows, outside = grid(items, register, now=now, stale_hours=stale_hours, all_rows=all_rows)
    if grid_rows:
        lines += [""] + grid_rows
    if outside:
        lines += ["Outside the grid: " + " · ".join(outside)]
    lines += ["Legend: " + LEGEND, ""]
    leases = _active_leases(ctx.root, now) if now is not None else []
    open_items = sorted((i for i in items.values() if i["status"] in OPEN), key=_sort_key)
    lines.append(f"Open items ({len(open_items)}), most urgent first:")
    for item in open_items:
        stale = _stale(item, now, stale_hours)
        mark = GLYPH[item["status"]] + ("~" if stale else " ")
        you = " (you)" if seat and seat in (item.get("owner"), item.get("reviewer")) else ""
        lines.append(f"  {mark} {item['id']:<24} {_coords_short(item['scopes']):<22} {_who(item)}{you}")
        lines.append(f"       {item['title']}")
        detail = []
        if item["status"] == "blocked" and item.get("blocked_on"):
            detail.append(f"blocked: {item['blocked_on']}")
        if item.get("next_step"):
            detail.append(f"next: {item['next_step']}")
        if _review_text(item):
            detail.append(_review_text(item))
        elif item.get("needs_review"):
            detail.append("needs an independent read before done")
        if _waiting_on(item, items):
            detail.append("after " + ", ".join(_waiting_on(item, items)))
        if item.get("not_seats") and item["status"] != "review-needed":
            detail.append("not for " + ", ".join(item["not_seats"]))
        frozen = _freeze_note(item, leases)
        if frozen:
            detail.append(f"freeze: {frozen}")
        if stale:
            detail.append(f"stale since {item['updated_utc']}: another seat may take it with --force --reason")
        lines += [f"       {d}" for d in detail]
    done = sorted((i for i in items.values() if i["status"] == "done"), key=lambda i: i["updated_utc"] or "")
    if done:
        lines += ["", f"Done ({len(done)}), latest: " + ", ".join(i["id"] for i in done[-5:])]
    return lines


def _md(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ")


def render_board(ctx: Ctx, items: dict[str, dict] | None = None) -> Path:
    """Write CAMPAIGN.md from the item records. Deterministic: no clock reads."""
    items = load_items(ctx) if items is None else items
    stamp = max((i.get("updated_utc") or "" for i in items.values()), default="")
    tool = "tools/campaign.py"
    out = [
        f"# Campaign · {ctx.repo_id}",
        "",
        (
            "Generated from the item records in [campaign/](campaign/) after every change. Do not edit by hand. "
            f"On a merge conflict keep either side, then run `python -B {tool} --repo {ctx.repo_id} render`."
        ),
        "",
        f"As of {stamp or '-'} · {headline(items)}",
        "",
    ]
    grid_rows, outside = grid(items, read_register(ctx))
    if grid_rows:
        out += ["## Matrix", "", "```text", *grid_rows, "```", ""]
    if outside:
        out += ["Outside the grid: " + " · ".join(outside), ""]
    out += [f"Legend: {LEGEND}", ""]
    open_items = sorted((i for i in items.values() if i["status"] in OPEN), key=_sort_key)
    out += ["## Open items", ""]
    if open_items:
        out += ["| | Item | Coordinates | Status | Seat | Next step |", "|---|---|---|---|---|---|"]
        for item in open_items:
            nxt = item.get("blocked_on") if item["status"] == "blocked" else item.get("next_step")
            notes = [n for n in (_review_text(item),) if n]
            if item.get("needs_review") and item["status"] != "review-needed":
                notes.append("needs an independent read")
            if _waiting_on(item, items):
                notes.append("after " + ", ".join(_waiting_on(item, items)))
            if item.get("not_seats"):
                notes.append("not for " + ", ".join(item["not_seats"]))
            cell = _md(nxt or "") + (f" ({_md('; '.join(notes))})" if notes else "")
            out.append(
                f"| `{GLYPH[item['status']]}` | **{item['id']}**: {_md(item['title'])} "
                f"| {' '.join(item['scopes'])} | {item['status']} | {_md(_who(item))} | {cell} |"
            )
    else:
        out.append("(none)")
    done = sorted((i for i in items.values() if i["status"] in CLOSED), key=lambda i: i["updated_utc"] or "")
    if done:
        out += ["", "## Closed", "", "| Item | Coordinates | Status | By | When | Commits |", "|---|---|---|---|---|---|"]
        for item in reversed(done):
            out.append(
                f"| **{item['id']}**: {_md(item['title'])} | {' '.join(item['scopes'])} | {item['status']} "
                f"| {_md(item.get('updated_by') or '')} | {item.get('updated_utc') or ''} "
                f"| {' '.join(item.get('commits', []))} |"
            )
    out += [
        "",
        "## Use",
        "",
        "```text",
        f"python -B {tool} --repo {ctx.repo_id} view                        # grid + open items, live freezes",
        f"python -B {tool} --repo {ctx.repo_id} claim <id> --seat <seat>    # refuses a held item or a frozen scope",
        f"python -B {tool} --repo {ctx.repo_id} start <id> --seat <seat> --freeze 60",
        f"python -B {tool} --repo {ctx.repo_id} review <id> --seat <seat> --next \"What the reader checks\"",
        f"python -B {tool} --repo {ctx.repo_id} done <id> --seat <seat> --commit <sha>",
        "```",
        "",
    ]
    _write_text_atomic(ctx.board, "\n".join(out))
    return ctx.board


def pickup_summary(root: Path, ctx: Ctx, seat: str, *, brief: bool = False, now: datetime | None = None,
                   limit: int = 5) -> dict:
    """What seat_flag pickup shows: counts, your items, reviews you may take, work up for grabs."""
    items = load_items(ctx)
    now = now or datetime.now(UTC)
    open_items = sorted((i for i in items.values() if i["status"] in OPEN), key=_sort_key)

    def rows(selected: list[dict]) -> list[dict]:
        return [{"id": i["id"], "status": i["status"], "line": summary_line(i, items)} for i in selected]

    yours = [i for i in open_items if seat in (i.get("owner"), i.get("reviewer")) or held_for(i, seat)]
    review = [
        i for i in open_items
        if i["status"] == "review-needed" and not i.get("reviewer")
        and not (i.get("owner") and sf.independence_issue(root, i["owner"], seat))
        and not _excluded(i, seat, root)
    ]
    grabs = [
        i for i in open_items
        if i["status"] == "planned" and not i.get("owner") and not _excluded(i, seat, root)
        and not _waiting_on(i, items)
    ]
    try:
        tool = Path(__file__).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        tool = "campaign.py"
    payload = {
        "headline": headline(items),
        "counts": _counts(items),
        "board": _rel(ctx.board, root) if ctx.board.is_file() else None,
        "command": f"python -B {tool} --repo {ctx.repo_id} view",
        "yours": rows(yours),
        "review_wanted": rows(review),
    }
    if not brief:
        payload.update(
            up_for_grabs=rows(grabs[:limit]),
            up_for_grabs_more=max(0, len(grabs) - limit),
            blocked=rows([i for i in open_items if i["status"] == "blocked"]),
            stale=rows([i for i in open_items if _stale(i, now, STALE_HOURS)]),
        )
    return payload


# --------------------------------------------------------------------------- commands


def _now(args: argparse.Namespace) -> tuple[str, datetime]:
    stamp = getattr(args, "as_of", None) or sf.utc_now_str()
    return stamp, sf._utc(stamp)


def _seat_arg(args: argparse.Namespace) -> str:
    if not getattr(args, "seat", None):
        raise ValueError("Give --seat or set HZM_SEAT")
    return sf._seat(args.seat)


def cmd_add(args: argparse.Namespace, root: Path) -> int:
    ctx = open_campaign(root, args.repo)
    seat = _seat_arg(args)
    stamp, when = _now(args)
    scopes = _scopes(args.coord)
    status = args.status
    owner = sf._seat(args.owner) if args.owner else (seat if status in ("claimed", "in-progress") else None)
    if status in ("claimed", "in-progress", "review-needed") and not owner:
        raise ValueError(f"A {status} item needs an --owner")
    if status == "blocked" and not (args.why or "").strip():
        raise ValueError("A blocked item needs --why (what it waits on)")
    with campaign_lock(ctx.items):
        items = load_items(ctx)
        item_id = _item_id(args.id) if args.id else _auto_id(scopes, items)
        path = _item_path(ctx, item_id)
        if path.exists():
            raise ValueError(f"Item {item_id} already exists. Pick another --id or use note.")
        missing = [d for d in args.depends or [] if _item_id(d) not in items]
        if missing:
            raise ValueError(f"Unknown dependency: {', '.join(missing)}")
        item = {
            "schema_version": ITEM_SCHEMA,
            "id": item_id,
            "repo_id": ctx.repo_id,
            "title": args.title.strip(),
            "scopes": scopes,
            "status": status,
            "lane": args.lane or None,
            "owner": owner,
            "reviewer": None,
            "for_seat": sf._seat(args.for_seat) if args.for_seat else None,
            "not_seats": [s.strip().lower() for s in args.not_seats or [] if s.strip()],
            "needs_review": bool(args.review),
            "next_step": (args.next or "").strip() or None,
            "blocked_on": (args.why or "").strip() or None,
            "depends_on": [_item_id(d) for d in args.depends or []],
            "links": list(args.link or []),
            "commits": list(args.commit or []),
            "created_utc": stamp,
            "created_by": seat,
            "updated_utc": stamp,
            "updated_by": seat,
            "history": [],
        }
        if owner:
            _require_allowed(item, owner, ctx.root)
            if status in ("claimed", "in-progress"):
                _require_no_freeze(ctx, owner, item, when)
        note = (args.note or "").strip()
        if owner and owner != seat:
            note = (note + " " if note else "") + f"recorded for {owner}"
        _log(item, stamp, seat, "add", note)
        _check_item_text(item)
        _write_item(path, item)
        render_board(ctx, {**items, item_id: item})
    return _emit({"status": "PASS", "action": "add", "item": item, "board": str(ctx.board)}, args.json, 0)


def _auto_id(scopes: list[str], existing: dict[str, dict]) -> str:
    p = mf.parse_scope(scopes[0])
    base = {"cell": f"r{p.row}-t{p.tier}", "row": f"r{p.row}", "tier": f"t{p.tier}"}.get(p.kind)
    base = (base or re.sub(r"[^a-z0-9]+", "-", p.canonical.lower()).strip("-"))[:56]
    candidate, n = base, 2
    while candidate in existing:
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _mutate(args: argparse.Namespace, root: Path, change) -> int:
    ctx = open_campaign(root, args.repo)
    seat = _seat_arg(args)
    stamp, when = _now(args)
    with campaign_lock(ctx.items):
        items = load_items(ctx)
        item_id = _item_id(args.id)
        if item_id not in items:
            raise ValueError(f"No campaign item {item_id!r}. Run view to list items.")
        item = items[item_id]
        note, hint = change(item, seat, ctx, when, args, items)
        item["updated_utc"] = stamp
        item["updated_by"] = seat
        extra = (getattr(args, "note", None) or "").strip()
        _log(item, stamp, seat, args.cmd, "; ".join(n for n in (note, extra) if n))
        _check_item_text(item)
        _write_item(_item_path(ctx, item_id), item)
        render_board(ctx, items)
    payload = {"status": "PASS", "action": args.cmd, "item": item, "board": str(ctx.board)}
    if hint:
        payload["hint"] = hint
    return _emit(payload, args.json, 0)


def _closed(item: dict) -> None:
    if item["status"] in CLOSED:
        raise ValueError(f"{item['id']} is {item['status']}. Add a new item instead.")


def _claim(item, seat, ctx, when, args, items):
    _closed(item)
    if item["status"] == "review-needed":
        family_note = _require_reader(ctx.root, item, seat, args)
        _require_allowed(item, seat, ctx.root)
        reviewer = item.get("reviewer")
        note = family_note
        if reviewer and reviewer != seat:
            if not args.force:
                raise Conflict(f"{reviewer} already claimed the review of {item['id']}.")
            if not (args.reason or "").strip():
                raise ValueError("--force needs a --reason, recorded in the item's history")
            note = "; ".join(n for n in (f"took the review over from {reviewer}: {args.reason.strip()}", family_note) if n)
        _require_no_freeze(ctx, seat, item, when)
        item["reviewer"] = seat
        return note or "claimed the review", "Once read, close it with done --commit <each commit you read>, or release it."
    note = _require_owner(item, seat, args, "release")
    _require_allowed(item, seat, ctx.root)
    _require_no_freeze(ctx, seat, item, when)
    renewed = item.get("owner") == seat
    item["owner"] = seat
    if item["status"] == "planned":
        item["status"] = "claimed"
    hint = f"Still blocked: {item['blocked_on']}" if item["status"] == "blocked" else ""
    return note or ("renewed claim" if renewed else ""), hint


def _start(item, seat, ctx, when, args, items):
    _closed(item)
    if item["status"] == "review-needed" and item.get("owner") != seat:
        raise Conflict(f"{item['id']} is waiting for review. Claim the review instead.")
    note = _require_owner(item, seat, args, "release")
    _require_allowed(item, seat, ctx.root)
    if args.freeze:
        lease = acquire_freeze(ctx.root, seat, item["scopes"], args.freeze, f"campaign {item['id']}")
        froze = f"froze {', '.join(lease['scopes'])} until {lease['expires_utc']}"
        note = "; ".join(n for n in (note, froze) if n)
        hint = ""
    else:
        _require_no_freeze(ctx, seat, item, when)
        scopes = " ".join(item["scopes"])
        hint = f"Freeze before editing: matrix_freeze.py freeze --seat {seat} --scope {scopes} --ttl 60"
    if item["status"] == "review-needed":
        note = "; ".join(n for n in (note, "back to rework") if n)
        item["reviewer"] = None
    item.update(owner=seat, status="in-progress", blocked_on=None)
    return note, hint


def _review(item, seat, ctx, when, args, items):
    _closed(item)
    if item["status"] not in ("claimed", "in-progress"):
        raise ValueError(f"Only claimed or in-progress work goes to review ({item['id']} is {item['status']}).")
    if item.get("owner") != seat:
        raise Conflict(f"Only the owner ({item.get('owner')}) hands {item['id']} to review.")
    item.update(status="review-needed", reviewer=None)
    if args.next:
        item["next_step"] = args.next.strip()
    return "", (
        f"Another seat claims the review: campaign.py --repo {ctx.repo_id} claim {item['id']} --seat <seat>. "
        "Thaw your freeze if the reader needs to edit."
    )


def _block(item, seat, ctx, when, args, items):
    _closed(item)
    note = _require_owner(item, seat, args, "block")
    item.update(status="blocked", blocked_on=args.why.strip())
    return note, ""


def _done(item, seat, ctx, when, args, items):
    _closed(item)
    owner = item.get("owner")
    note = ""
    if item["status"] == "review-needed" or item.get("needs_review"):
        if item["status"] != "review-needed":
            raise ValueError(f"{item['id']} needs an independent read. The owner hands it over with review.")
        if item.get("reviewer") and item["reviewer"] != seat:
            raise Conflict(f"{item['reviewer']} claimed this review.")
        # A reader who claimed the review passed this check then; a direct close is checked now.
        family_note = "" if item.get("reviewer") == seat else _require_reader(ctx.root, item, seat, args)
        _require_allowed(item, seat, ctx.root)
        item["reviewer"] = seat
        note = "; ".join(n for n in (f"read by {seat}", family_note) if n)
    else:
        note = _require_owner(item, seat, args, "close")
        if not owner:
            _require_allowed(item, seat, ctx.root)
    reviewed = item["status"] == "review-needed"
    item["status"] = "done"
    item["commits"] = item.get("commits", []) + [c for c in args.commit or [] if c not in item.get("commits", [])]
    item["links"] = item.get("links", []) + [x for x in args.link or [] if x not in item.get("links", [])]
    if not reviewed:
        return note, ""
    # Fixed at the reader's close: the commits they name, else those listed now. One linked later can't borrow the review.
    item["reviewed_commits"] = list(dict.fromkeys(args.commit or item["commits"]))
    return note, f"Counted as read: {', '.join(item['reviewed_commits']) or 'no commits'}"


def _drop(item, seat, ctx, when, args, items):
    _closed(item)
    note = _require_owner(item, seat, args, "drop")
    item["status"] = "dropped"
    return "; ".join(n for n in (note, args.why.strip()) if n), ""


def _release(item, seat, ctx, when, args, items):
    _closed(item)
    if item["status"] == "review-needed" and item.get("reviewer") == seat:
        item["reviewer"] = None
        return "released the review", ""
    if not item.get("owner"):
        raise ValueError(f"{item['id']} has no owner to release.")
    note = _require_owner(item, seat, args, "release")
    if item["status"] == "review-needed":
        raise ValueError("Work under review keeps its owner. Close or rework it instead.")
    item["owner"] = None
    if item["status"] in ("claimed", "in-progress"):
        item["status"] = "planned"
    return note, "Thaw any freeze you hold for it: matrix_freeze.py thaw --seat <seat> --scope ..."


def _note(item, seat, ctx, when, args, items):
    note = ""
    if any(v is not None for v in (args.title, args.for_seat, args.not_seats, args.review, getattr(args, "lane", None))):
        note = _require_owner(item, seat, args, "change")
    if args.title:
        item["title"] = args.title.strip()
    if getattr(args, "lane", None) is not None:
        item["lane"] = args.lane.strip() or None
    if args.for_seat is not None:
        item["for_seat"] = sf._seat(args.for_seat) if args.for_seat.strip() else None
    if args.not_seats is not None:
        item["not_seats"] = [s.strip().lower() for s in args.not_seats if s.strip()]
    if args.review is not None:
        item["needs_review"] = args.review == "yes"
    if args.next is not None:
        item["next_step"] = args.next.strip() or None
    if args.why is not None and item["status"] == "blocked":
        item["blocked_on"] = args.why.strip() or item["blocked_on"]
    for dep in args.depends or []:
        dep = _item_id(dep)
        if dep not in items or dep == item["id"]:
            raise ValueError(f"Unknown dependency: {dep}")
        if dep not in item.get("depends_on", []):
            item.setdefault("depends_on", []).append(dep)
    for key, values in (("links", args.link), ("commits", args.commit)):
        for value in values or []:
            if value not in item.get(key, []):
                item.setdefault(key, []).append(value)
    return note, ""


def cmd_view(args: argparse.Namespace, root: Path) -> int:
    ctx = open_campaign(root, args.repo)
    _, when = _now(args)
    items = load_items(ctx)
    seat = sf._seat(args.seat) if getattr(args, "seat", None) else None
    if args.depth == "D0":
        return _pulse(args, root, ctx, items, seat, when)
    full = args.depth == "D2"
    lines = view_lines(ctx, items, now=when, stale_hours=args.stale_hours, all_rows=args.all, seat=seat)
    payload = {
        "status": "PASS",
        "action": "view",
        "repo_id": ctx.repo_id,
        "headline": headline(items),
        "counts": _counts(items),
        **_shown(
            root,
            items,
            [i for i in sorted(items.values(), key=_sort_key) if full or args.closed or i["status"] in OPEN],
            when,
            history=full or args.include_history,
            stale_hours=args.stale_hours,
        ),
    }
    # The text board repeats the items, so JSON carries it only at full depth.
    return _emit({**payload, "lines": lines} if full or not args.json else payload, args.json, 0)


def _pulse(args: argparse.Namespace, root: Path, ctx: Ctx, items: dict[str, dict], seat: str | None,
           when: datetime) -> int:
    """D0: the counts and, for a seat, its own items and the reviews it may take."""
    payload = {"status": "PASS", "action": "view", "repo_id": ctx.repo_id, "headline": headline(items),
               "counts": _counts(items)}
    lines = [f"Campaign · {ctx.repo_id} · {payload['headline']}"]
    if seat:
        mine = pickup_summary(root, ctx, seat, brief=True, now=when)
        for key, label in (("yours", "Yours"), ("review_wanted", "Reviews you may take")):
            payload[key] = mine[key]
            if mine[key]:
                lines += [f"{label}:"] + [f"  {row['line']}" for row in mine[key]]
    return _emit(payload if args.json else {**payload, "lines": lines}, args.json, 0)


def cmd_list(args: argparse.Namespace, root: Path) -> int:
    ctx = open_campaign(root, args.repo)
    _, when = _now(args)
    items = load_items(ctx)
    picked = [
        i for i in sorted(items.values(), key=_sort_key)
        if (not args.status or i["status"] in args.status)
        and (not args.owner or i.get("owner") == args.owner)
        and (not getattr(args, "lane", None) or i.get("lane") == args.lane)
        and (args.closed or i["status"] in OPEN)
    ]
    payload = {"status": "PASS", "action": "list",
               **_shown(root, items, picked, when, history=args.include_history)}
    if not args.json:
        payload["lines"] = [summary_line(i, items) for i in picked] or ["(none)"]
    return _emit(payload, args.json, 0)


def cmd_show(args: argparse.Namespace, root: Path) -> int:
    ctx = open_campaign(root, args.repo)
    path = _item_path(ctx, args.id)
    if not path.is_file():
        raise ValueError(f"No campaign item {args.id!r}. Run view to list items.")
    item = _read_item(path, ctx.repo_id)
    lines = [summary_line(item), f"title: {item['title']}"]
    for key in ("lane", "owner", "reviewer", "for_seat", "next_step", "blocked_on", "created_utc", "updated_utc"):
        if item.get(key):
            lines.append(f"{key}: {item[key]}")
    for key in ("not_seats", "depends_on", "links", "commits", "reviewed_commits"):
        if item.get(key):
            lines.append(f"{key}: {', '.join(item[key])}")
    if item.get("needs_review"):
        lines.append("needs_review: yes")
    lines.append("history:")
    lines += [
        f"  {h.get('utc')} {h.get('seat')} {h.get('action')} -> {h.get('status')}"
        + (f" ({h['note']})" if h.get("note") else "")
        for h in item.get("history", [])
    ]
    return _emit({"status": "PASS", "action": "show", "item": item, "lines": lines}, args.json, 0)


def cmd_next_review(args: argparse.Namespace, root: Path) -> int:
    """List unclaimed review-needed items eligible for cross-family review by ``--seat``."""
    ctx = open_campaign(root, args.repo)
    _, when = _now(args)
    seat = sf._seat(args.seat) if getattr(args, "seat", None) else None
    if not seat:
        raise ValueError("Pass --seat or set HZM_SEAT to find eligible cross-family reviews.")
    items = load_items(ctx)
    freezes = freeze_view(ctx.root, when)
    leases = [lease for _, lease in freezes[0]]
    eligible: list[dict] = []
    skipped: list[dict[str, str]] = []
    for item in sorted(items.values(), key=_sort_key):
        if item["status"] != "review-needed":
            continue
        if item.get("reviewer"):
            skipped.append({"id": item["id"], "reason": f"already claimed by {item['reviewer']}"})
            continue
        excl = _excluded(item, seat, root)
        if excl:
            skipped.append({"id": item["id"], "reason": excl})
            continue
        owner = item.get("owner") or ""
        issue = sf.independence_issue(root, owner, seat) if owner else None
        if issue:
            skipped.append({"id": item["id"], "reason": issue})
            continue
        frozen = freeze_conflicts(ctx.root, seat, item["scopes"], when, freezes)
        if frozen:
            holders = ", ".join(sorted({str(h.get("owner_seat") or "?") for h in frozen}))
            skipped.append({"id": item["id"], "reason": f"frozen by {holders}"})
            continue
        eligible.append(item)
    limit = max(1, int(getattr(args, "limit", 5) or 5))
    picked = eligible[:limit]
    lines = [
        f"{summary_line(i, items)}  -> claim: hzm-campaign claim {i['id']} --repo {ctx.repo_id} --seat {seat}"
        for i in picked
    ] or [f"(no eligible cross-family review-needed items for {seat})"]
    return _emit(
        {
            "status": "PASS",
            "action": "next-review",
            "repo_id": ctx.repo_id,
            "seat": seat,
            "eligible_count": len(eligible),
            "items": [compact(i, items, when, leases) for i in picked],
            "skipped": skipped,
            "lines": lines,
        },
        args.json,
        0,
    )


def cmd_render(args: argparse.Namespace, root: Path) -> int:
    ctx = open_campaign(root, args.repo)
    with campaign_lock(ctx.items):
        board = render_board(ctx)
    return _emit({"status": "PASS", "action": "render", "board": str(board), "lines": [f"[RENDERED] {board}"]},
                 args.json, 0)


VERBS = {
    "add": "ADDED", "claim": "CLAIMED", "start": "STARTED", "review": "FOR REVIEW", "block": "BLOCKED",
    "done": "DONE", "drop": "DROPPED", "release": "RELEASED", "note": "NOTED",
}


def _emit(payload: dict, as_json: bool, code: int) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return code
    status = payload.get("status")
    if status == "FAIL":
        print(f"[FAIL] {payload.get('error')}", file=sys.stderr)
        return code
    if status == "CONFLICT":
        print(f"[CONFLICT] {payload.get('error')}", file=sys.stderr)
        return code
    if "lines" in payload:
        print("\n".join(payload["lines"]))
        return code
    item = payload.get("item") or {}
    owner = f" · {item['owner']}" if item.get("owner") else ""
    reader = f" · read by {item['reviewer']}" if item.get("reviewer") else ""
    print(f"[{VERBS.get(payload.get('action'), 'OK')}] {item.get('id')} ({' '.join(item.get('scopes', []))})"
          f" · {item.get('status')}{owner}{reader}")
    if payload.get("hint"):
        print(payload["hint"])
    print(f"Board: {payload.get('board')}")
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Harmonizer campaign plan: planned Matrix work by depth and status.")
    p.add_argument("--root", help="Workspace root containing projects.json")
    p.add_argument("--repo", help="Project ID from projects.json or repository path")
    p.add_argument("--json", action="store_true")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--root", default=argparse.SUPPRESS)
    common.add_argument("--repo", default=argparse.SUPPRESS, help="Project ID from projects.json or repository path")
    common.add_argument("--as-of", help="Explicit UTC timestamp")
    actor = argparse.ArgumentParser(add_help=False, parents=[common])
    actor.add_argument("--seat", default=os.environ.get("HZM_SEAT"), help="Acting seat (default HZM_SEAT)")
    actor.add_argument("--note", help="Short note for the item's history")
    force = argparse.ArgumentParser(add_help=False)
    force.add_argument("--force", action="store_true", help="Override another seat's hold (needs --reason)")
    force.add_argument("--reason", default="")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("add", parents=[actor], help="Plan a work item at Matrix coordinates")
    pa.add_argument("--coord", nargs="+", required=True, help="R#·T#, R#, T#, NEW:<slug>, SINGLETON:<name>")
    pa.add_argument("--title", required=True)
    pa.add_argument("--id", help="Item ID (default from the first coordinate)")
    pa.add_argument("--next", help="Next concrete step")
    pa.add_argument("--status", default="planned", choices=[s for s in STATUSES if s not in CLOSED])
    pa.add_argument("--lane", choices=LANES, help="Orchestration triad lane (human_action | human_directed_ai | ai_only)")
    pa.add_argument("--owner", help="Holding seat when recording work already under way")
    pa.add_argument("--why", help="What a blocked item waits on")
    pa.add_argument("--for", dest="for_seat", help="Only this seat may take it (e.g. colin for a sign-off)")
    pa.add_argument("--not", dest="not_seats", nargs="*", help="Seats that may not take it (globs allowed)")
    pa.add_argument("--review", action="store_true", help="Needs an independent read by another seat")
    pa.add_argument("--depends", nargs="*", help="Item IDs that must be done first")
    pa.add_argument("--link", nargs="*", help="Repo-relative paths or URLs")
    pa.add_argument("--commit", nargs="*", help="Related commits")

    for name, help_text in (
        ("claim", "Take an item, or the review of an item waiting for review"),
        ("start", "Mark an item in progress (claims it if needed)"),
        ("review", "Hand your item to another seat for an independent read"),
        ("block", "Record what your item waits on"),
        ("done", "Close an item (a reviewed item closes by its reader)"),
        ("drop", "Remove an item from the plan"),
        ("release", "Give up your claim or review"),
        ("note", "Update next step, links, commits or rules"),
    ):
        pp = sub.add_parser(name, parents=[actor, force], help=help_text)
        pp.add_argument("id")
        if name == "start":
            pp.add_argument("--freeze", type=int, metavar="MINUTES", help="Also freeze the item's scopes")
        if name in ("review", "note"):
            pp.add_argument("--next", help="Next concrete step")
        if name in ("block", "drop"):
            pp.add_argument("--why", required=True)
        if name in ("done", "note"):
            pp.add_argument("--commit", nargs="*")
            pp.add_argument("--link", nargs="*")
        if name == "note":
            pp.add_argument("--why", help="Update a blocked item's reason")
            pp.add_argument("--title")
            pp.add_argument("--lane", choices=[*LANES, ""], help="Orchestration triad lane ('' clears)")
            pp.add_argument("--for", dest="for_seat", help="Only this seat may take it ('' clears)")
            pp.add_argument("--not", dest="not_seats", nargs="*", help="Seats that may not take it")
            pp.add_argument("--review", choices=["yes", "no"], help="Needs an independent read")
            pp.add_argument("--depends", nargs="*")

    pv = sub.add_parser("view", parents=[common], help="Matrix grid and open items")
    pv.add_argument("--seat", default=os.environ.get("HZM_SEAT"), help="Mark your items")
    pv.add_argument("--all", action="store_true", help="Show every register row, not only rows with open work")
    pv.add_argument("--stale-hours", type=float, default=STALE_HOURS)
    depth = pv.add_mutually_exclusive_group()
    depth.add_argument("--depth", choices=["D0", "D1", "D2"], default="D1",
                       help="D0: counts and your items. D1 (default): open items. D2: every item with its history")
    depth.add_argument("--compact", dest="depth", action="store_const", const="D1", help="Same as --depth D1")
    pv.add_argument("--closed", action="store_true", help="With --json, include done and dropped items")
    pl = sub.add_parser("list", parents=[common], help="One line per item")
    pl.add_argument("--status", nargs="*", choices=STATUSES)
    pl.add_argument("--lane", choices=LANES, help="Filter by orchestration triad lane")
    pl.add_argument("--owner")
    pl.add_argument("--closed", action="store_true", help="Include done and dropped items")
    for sp in (pv, pl):
        sp.add_argument("--include-history", action="store_true", help="With --json, include each item's history")
    ps = sub.add_parser("show", parents=[common], help="One item with its history")
    ps.add_argument("id")
    pnr = sub.add_parser(
        "next-review",
        parents=[common],
        help="List unclaimed review-needed items eligible for cross-family review by --seat",
    )
    pnr.add_argument("--seat", default=os.environ.get("HZM_SEAT"), help="Candidate reviewer seat (default HZM_SEAT)")
    pnr.add_argument("--limit", type=int, default=5, help="Maximum eligible items to return (default 5)")
    sub.add_parser("render", parents=[common], help="Rewrite CAMPAIGN.md from the item records")
    return p


HANDLERS = {
    "add": cmd_add,
    "view": cmd_view,
    "list": cmd_list,
    "show": cmd_show,
    "next-review": cmd_next_review,
    "render": cmd_render,
    "claim": lambda a, r: _mutate(a, r, _claim),
    "start": lambda a, r: _mutate(a, r, _start),
    "review": lambda a, r: _mutate(a, r, _review),
    "block": lambda a, r: _mutate(a, r, _block),
    "done": lambda a, r: _mutate(a, r, _done),
    "drop": lambda a, r: _mutate(a, r, _drop),
    "release": lambda a, r: _mutate(a, r, _release),
    "note": lambda a, r: _mutate(a, r, _note),
}


def main(argv: list[str] | None = None) -> int:
    sf._use_utf8_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("a project must be supplied with --repo")
    try:
        return HANDLERS[args.cmd](args, sf.discover_root(args.root))
    except Conflict as exc:
        return _emit({"status": "CONFLICT", "error": str(exc), "conflicts": exc.details}, args.json, EXIT_CONFLICT)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)


if __name__ == "__main__":
    raise SystemExit(main())
