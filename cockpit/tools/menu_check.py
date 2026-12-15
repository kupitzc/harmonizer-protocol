#!/usr/bin/env python3
"""Does a summary keep every decision its reader has to make, and nothing it doesn't need?

A handoff, a start-up packet or a digest is a summary. Whether it is good enough depends on the menu: the list of
decisions the reader can make next. Given some workspace states, the packet each one produces, and the right
decisions in each, this reports:

  merged   two states call for different decisions but get the same packet. The packet is missing something.
  split    two states call for the same decisions but get different packets. The packet carries something unneeded.
  unused   packet fields that can be dropped, one at a time, without merging anything.

"No merged pairs" is the exactness condition of R38 (Proposition 1). Adding "no split pairs" makes it the coarsest
exact packet: it separates nothing the reader doesn't need. It can still be worded at length. Both are checked only on the states supplied: a pass is evidence about those
states, not a proof about every workspace.

Keep pins (commit hashes, timestamps, message IDs) out of the comparison with --pin. They are for tracing, and
they change when no decision does.

Usage:
  python tools/menu_check.py check cases.json [--pin repo_head --pin updated_utc] [--allow-split] [--json]

cases.json: {"states": {"name": {"packet": {...}, "decisions": {"question": answer}}}, "pins": ["repo_head"]}
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping
from itertools import combinations
from pathlib import Path
from typing import Any


def _key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def strip_pins(value: Any, pins: frozenset[str]) -> Any:
    """Drop pinned keys at every depth."""
    if isinstance(value, Mapping):
        return {k: strip_pins(v, pins) for k, v in value.items() if k not in pins}
    if isinstance(value, (list, tuple)):
        return [strip_pins(v, pins) for v in value]
    return value


def check(states: Mapping[str, Mapping[str, Any]], pins: list[str] | tuple[str, ...] = ()) -> dict:
    """Compare every pair of states. Each state has a 'packet' and its correct 'decisions'."""
    if len(states) < 2:
        raise ValueError("Give at least two states to compare")
    menus = {name: frozenset(s["decisions"]) for name, s in states.items()}
    menu = next(iter(menus.values()))
    if not menu:
        raise ValueError("The menu is empty. Name at least one decision")
    odd = sorted(name for name, m in menus.items() if m != menu)
    if odd:
        raise ValueError(f"Every state must answer the same questions. Check: {', '.join(odd)}")

    pinned = frozenset(pins)
    packets = {name: strip_pins(s["packet"], pinned) for name, s in states.items()}
    seen = {name: _key(p) for name, p in packets.items()}
    want = {name: _key(s["decisions"]) for name, s in states.items()}

    merged, split = [], []
    for a, b in combinations(states, 2):
        if seen[a] == seen[b] and want[a] != want[b]:
            lost = sorted(q for q in menu if _key(states[a]["decisions"][q]) != _key(states[b]["decisions"][q]))
            merged.append({"states": [a, b], "lost": lost})
        elif seen[a] != seen[b] and want[a] == want[b]:
            split.append({"states": [a, b]})

    def merges_without(drop: set[str]) -> bool:
        kept = {n: _key({k: v for k, v in p.items() if k not in drop}) for n, p in packets.items()}
        return any(kept[a] == kept[b] and want[a] != want[b] for a, b in combinations(states, 2))

    unused: list[str] = []
    if not merged and all(isinstance(p, dict) for p in packets.values()):
        unused = [f for f in sorted(set().union(*packets.values())) if not merges_without({f})]
    classes = len(set(want.values()))
    return {
        "exact": not merged,
        "coarsest": not merged and not split,
        "states": len(states),
        "menu": sorted(menu),
        "distinct_decisions": classes,
        "distinct_packets": len(set(seen.values())),
        "floor_bits": math.log2(classes),
        "median_packet_chars": sorted(len(v) for v in seen.values())[len(seen) // 2],
        "merged": merged,
        "split": split,
        "unused_fields": unused,
    }


def render(r: dict) -> str:
    out = [
        f"{'EXACT' if r['exact'] else 'NOT EXACT'} on {r['states']} states and {len(r['menu'])} decisions"
        + ("; nothing needless separated" if r["coarsest"] else ""),
        f"  {r['distinct_decisions']} different situations, {r['distinct_packets']} different packets",
    ]
    for m in r["merged"]:
        out.append(f"  MISSING  {m['states'][0]} and {m['states'][1]} look the same; reader can't settle: {', '.join(m['lost'])}")
    for s in r["split"]:
        out.append(f"  EXTRA    {s['states'][0]} and {s['states'][1]} look different; the decisions are the same")
    if r["unused_fields"]:
        out.append(f"  Droppable one at a time: {', '.join(r['unused_fields'])}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="Check packets against the decisions they must support")
    p.add_argument("cases", type=Path)
    p.add_argument("--pin", action="append", default=[], help="Field to leave out of the comparison (repeatable)")
    p.add_argument("--allow-split", action="store_true", help="Pass an exact packet that carries extra detail")
    p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        doc = json.loads(args.cases.read_text(encoding="utf-8"))
        result = check(doc["states"], [*doc.get("pins", []), *args.pin])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False) if args.json else render(result))
    return 0 if result["coarsest"] or (result["exact"] and args.allow_split) else 1


if __name__ == "__main__":
    raise SystemExit(main())
