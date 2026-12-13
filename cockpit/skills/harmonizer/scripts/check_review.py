"""Check one review before anyone clears it. Usage: check_review.py CONTRACT.json RECORD.json

CONTRACT comes from the person or coordinator in charge. The reviewer must not write or edit it:
{"revision": "abc123", "criteria": [{"id": "F01"}, {"id": "F03", "min": 0, "max": 1}]}

RECORD comes from the reviewer:
{"revision": "abc123", "reviewer": "Seat B", "reviewer_started_by": "human",
 "contributors": ["Seat A"], "saw_other_verdicts": false,
 "criteria": [{"id": "F01", "met": true, "evidence": "tests passed"},
              {"id": "F03", "observed": 0.5}]}

Prints one JSON object. Only its "disposition" field is the result. Evidence is never repeated.
Exit code: 0 READY FOR THE HUMAN, 1 REJECTED or PENDING, 2 the files couldn't be read (PENDING).
It can't tell who wrote a file, or whether a record is true.
"""
import json
import math
import os
import re
import sys

READY, PENDING, REJECTED = "READY FOR THE HUMAN", "PENDING", "REJECTED"
TOP = {"revision", "reviewer", "reviewer_started_by", "contributors", "saw_other_verdicts", "criteria"}


def unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a field appears twice")
    return out


def load(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.loads(f.read(), object_pairs_hook=unique)


def name(v, what):
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{what} is required")
    return " ".join(v.split()).casefold()


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and (isinstance(v, int) or math.isfinite(v))


def criterion_id(v):
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", v):
        raise ValueError("a criterion id needs 1 to 64 letters, digits, dots, dashes, or underscores")
    return v


def bounds(c):
    """Return the allowed range in c, or None."""
    if "min" not in c and "max" not in c:
        return None
    lo, hi = c.get("min"), c.get("max")
    if not (number(lo) and number(hi) and lo <= hi):
        raise ValueError("a range needs numeric min and max, in order")
    return lo, hi


def judge(c, agreed):
    """Return met, not met, or unknown for one criterion."""
    extra = set(c) - {"id", "met", "evidence", "observed", "min", "max"}
    if extra:
        raise ValueError("a criterion has an unknown field")
    if c.get("evidence") is not None and not isinstance(c["evidence"], str):
        raise ValueError("evidence must be text")
    own = bounds(c)
    if agreed and own and agreed != own:
        raise ValueError("a record can't change the contract's range")
    if agreed is None and (own is not None or "observed" in c):
        raise ValueError("numeric criteria need bounds in the trusted contract")
    span = agreed
    if span is not None:
        if "met" in c:
            raise ValueError("a range criterion can't also say whether it was met")
        if not span:
            raise ValueError("observed needs a range")
        x = c.get("observed")
        if x is None:
            return "unknown"
        if not number(x):
            raise ValueError("observed must be a number")
        return "met" if span[0] <= x <= span[1] else "not met"
    met = c.get("met")
    if met is None:
        return "unknown"
    if not isinstance(met, bool):
        raise ValueError("met must be true, false, or null")
    if not met:
        return "not met"
    return "met" if (c.get("evidence") or "").strip() else "unknown"


def criteria(v, what):
    if not isinstance(v, list) or not v or not all(isinstance(c, dict) for c in v):
        raise ValueError(f"the {what} needs at least one criterion")
    return [(criterion_id(c.get("id")), c) for c in v]


def check(contract, record):
    if not isinstance(contract, dict) or set(contract) != {"revision", "criteria"}:
        raise ValueError("the contract needs exactly revision and criteria")
    agreed = {}
    for i, c in criteria(contract["criteria"], "contract"):
        if set(c) - {"id", "min", "max"}:
            raise ValueError("a contract criterion can have only id, min, and max")
        if i in agreed:
            raise ValueError("the contract lists an id twice")
        agreed[i] = bounds(c)
    if not isinstance(record, dict) or set(record) != TOP:
        raise ValueError(f"the record needs exactly these fields: {sorted(TOP)}")
    for k in ("revision", "reviewer", "reviewer_started_by"):
        name(record[k], k)
    name(contract["revision"], "the contract's revision")
    if not isinstance(record["contributors"], list) or not record["contributors"]:
        raise ValueError("list everyone who wrote or repaired this revision")
    wrote = {name(x, "contributor") for x in record["contributors"]}
    if not isinstance(record["saw_other_verdicts"], bool):
        raise ValueError("saw_other_verdicts must be true or false")
    seen, status = [], {}
    for i, c in criteria(record["criteria"], "record"):
        seen.append(i)
        s = judge(c, agreed.get(i))
        if i in agreed:
            status[i] = "not met" if "not met" in (s, status.get(i)) else s if i not in status else "unknown"
    why = []
    missing, extra = [i for i in agreed if i not in seen], sorted({i for i in seen if i not in agreed})
    twice = sorted({i for i in seen if seen.count(i) > 1})
    stale = contract["revision"].strip() != record["revision"].strip()
    if stale:
        why.append("the record is for a different revision")
    why += [f"{label}: {', '.join(ids)}" for label, ids in (("missing ids", missing), ("extra ids", extra), ("duplicate ids", twice)) if ids]
    if name(record["reviewer"], "reviewer") in wrote:
        why.append("reviewer worked on this revision")
    if name(record["reviewer_started_by"], "reviewer_started_by") in wrote:
        why.append("reviewer was started by someone who worked on it")
    if record["saw_other_verdicts"]:
        why.append("reviewer saw other verdicts first")
    why += [f"{i}: {s}" for i, s in status.items() if s != "met"]
    failed = "not met" in status.values() and not stale  # an old revision proves nothing about this one
    return {"disposition": REJECTED if failed else PENDING if why else READY, "reasons": why,
            "criteria": {i: status.get(i, "missing") for i in agreed}}


if __name__ == "__main__":
    try:
        if len(sys.argv) != 3:
            raise ValueError("give two files: the contract, then the record")
        if os.path.realpath(sys.argv[1]) == os.path.realpath(sys.argv[2]):
            raise ValueError("the contract and the record must be different files")
        out = check(load(sys.argv[1]), load(sys.argv[2]))
        code = 0 if out["disposition"] == READY else 1
    except (ValueError, OSError, RecursionError) as e:
        out, code = {"disposition": PENDING, "reasons": [f"incomplete: {e}"], "criteria": {}}, 2
    print(json.dumps(out, indent=2))
    sys.exit(code)
