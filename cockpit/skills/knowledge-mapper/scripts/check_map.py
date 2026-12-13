"""Check a knowledge map. Usage: check_map.py DRAFT.json [CONFIRMED.json]

DRAFT is what the AI wrote:
{"user_said": "what the user told you, copied exactly",
 "quotes": {"node:python": "six years of Python", "trust:xgboost": "I just call .fit()", "avoid:0": "no beginner intros"},
 "graph": { ...the map, in the knowledge-graph-schema.json format... }}

CONFIRMED comes from the user, never from the AI. Each claim is copied whole, exactly as the user approved it:
{"confirmed": {"node:python": {"id": "python", "label": "Python", "tier": "strong", "source": "self_reported"},
               "avoid:0": "Beginner introductions"}}

Prints one JSON object. Use only "accepted_graph" and "markdown" to set anyone's level. Everything in
"provisional" still needs the user's yes. Change one word of a claim and its old confirmation stops counting.
Exit code: 0 all confirmed, 3 some provisional, 1 problems and nothing accepted.
A quote shows where an idea came from. It doesn't prove the claim. This can't tell who wrote CONFIRMED.
"""
import json
import os
import re
import sys
from datetime import date

TIERS = {"expert": "Expert", "strong": "Strong", "strong_rusty": "Strong, rusty", "conceptual": "Gets the idea, not the build",
         "faded_detail": "Faded detail", "wide_reader": "Reads widely, untrained", "edge": "New to you",
         "ignored": "Skips on purpose", "unknown": "Not sure yet"}
TOP = ({"schema_version", "updated_date", "nodes", "edges", "taken_on_trust", "communication_profile"}, {"owner_label", "short_summary"})
NODE = ({"id", "label", "tier", "source"}, {"cutoff_date", "ai_guidance", "notes", "evidence_receipt", "evidence_date"})
TRUST = ({"id", "component", "plain_function", "question_to_ask", "status", "graduation_check"}, {"domain_id", "verified_date", "verification_receipt"})
EDGE = ({"from_id", "to_id", "relation"}, {"risk_note"})
PROFILE = ({"explanation_style", "avoid"}, {"bridge_anchors", "modal_preferences"})
PREFIX = {"explanation_style": "style", "avoid": "avoid", "bridge_anchors": "anchor", "modal_preferences": "mode"}


def squash(s):
    return " ".join(str(s).split()).casefold()


def same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a field appears twice")
    return out


def load(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.loads(f.read(), object_pairs_hook=unique)


def check(pack):
    """Return problems with the shape of the draft."""
    bad = []
    if not isinstance(pack, dict) or set(pack) != {"user_said", "quotes", "graph"} or not isinstance(pack["graph"], dict):
        return ["the draft needs exactly user_said, quotes and graph. Confirmations go in their own file"]
    g = pack["graph"]
    if not isinstance(pack["user_said"], str) or not isinstance(pack["quotes"], dict):
        return ["user_said must be text, and quotes an object"]

    def fields(o, spec, what):
        if not isinstance(o, dict):
            bad.append(f"{what}: not an object")
            return False
        for k in spec[0] - set(o):
            bad.append(f"{what}: missing {k}")
        for k in set(o) - spec[0] - spec[1]:
            bad.append(f"{what}: field not allowed: {k}")
        return spec[0] <= set(o)

    def words(o, keys, what):
        for k in keys:
            if k in o and (not isinstance(o[k], str) or not o[k].strip()):
                bad.append(f"{what}: {k} must be text")

    def day(v, what):
        try:
            fine = date.fromisoformat(v).isoformat() == v
        except (TypeError, ValueError):
            fine = False
        if not fine:
            bad.append(f"{what}: needs a YYYY-MM-DD date")

    def verified(key, o, receipt, when):
        words(o, [receipt], key)
        if not o.get(receipt):
            bad.append(f"{key}: verified needs a receipt")
        day(o.get(when), f"{key} {when}")

    if not fields(g, TOP, "map"):
        return bad
    if g["schema_version"] != "knowledge_mapper.graph.v1":
        bad.append("map: wrong schema_version")
    day(g["updated_date"], "map updated_date")
    words(g, ["owner_label", "short_summary"], "map")
    for k in ("nodes", "edges", "taken_on_trust"):
        if not isinstance(g[k], list):
            return bad + [f"map: {k} must be a list"]
    ids, names, tids = set(), set(), set()
    for n in g["nodes"]:
        if not fields(n, NODE, "area"):
            continue
        key = f"node:{n['id']}"
        words(n, ["label", "ai_guidance", "notes"], key)
        if not isinstance(n["id"], str) or not re.fullmatch(r"[a-z0-9_-]+", n["id"]):
            bad.append(f"{key}: id needs lowercase letters, digits, _ or -")
            continue
        if n["id"] in ids:
            bad.append(f"{key}: duplicate id")
        ids.add(n["id"])
        names.add(squash(n["label"]))
        if not isinstance(n["tier"], str) or n["tier"] not in TIERS:
            bad.append(f"{key}: no such tier: {n['tier']}")
        if n["source"] not in ("self_reported", "artifact_verified", "inferred"):
            bad.append(f"{key}: no such source: {n['source']}")
        c = n.get("cutoff_date")
        if c is not None and not (isinstance(c, str) and re.fullmatch(r"[0-9]{4}(-(0[1-9]|1[0-2]))?", c)):
            bad.append(f"{key}: cutoff_date must be YYYY or YYYY-MM")
        if n["tier"] == "strong_rusty" and "cutoff_date" not in n:
            bad.append(f"{key}: a rusty area needs cutoff_date (null if unknown)")
        if n["source"] == "artifact_verified":
            verified(key, n, "evidence_receipt", "evidence_date")
        elif "evidence_date" in n:
            day(n["evidence_date"], f"{key} evidence_date")
    for t in g["taken_on_trust"]:
        if not fields(t, TRUST, "trust item"):
            continue
        key = f"trust:{t['id']}"
        words(t, ["id", "component", "plain_function", "question_to_ask", "graduation_check"], key)
        if t["id"] in tids:
            bad.append(f"{key}: duplicate id")
        tids.add(str(t["id"]))
        if squash(t["component"]) in names or t["id"] in ids:
            bad.append(f"{key}: listed as both an area and a trust item")
        if t.get("domain_id") is not None and t["domain_id"] not in ids:
            bad.append(f"{key}: points to an area that isn't there")
        if t["status"] not in ("unverified", "partially_checked", "verified"):
            bad.append(f"{key}: no such status: {t['status']}")
        if t["status"] == "verified":
            verified(key, t, "verification_receipt", "verified_date")
        else:
            words(t, [field for field in ("verification_receipt",) if t.get(field) is not None], key)
            if t.get("verified_date") is not None:
                day(t["verified_date"], f"{key} verified_date")
    pairs = set()
    for e in g["edges"]:
        if fields(e, EDGE, "link"):
            pair = (str(e["from_id"]), str(e["to_id"]))
            if pair in pairs:
                bad.append(f"link: {pair[0]} to {pair[1]} appears twice")
            pairs.add(pair)
            for k in ("from_id", "to_id"):
                if e[k] not in ids:
                    bad.append(f"link: {k} points to an area that isn't there: {e[k]}")
            if e["relation"] not in ("depends_on", "assumed_by", "relates_to", "bridge_anchor_for"):
                bad.append(f"link: no such relation: {e['relation']}")
            words(e, ["risk_note"], "link")
    p = g["communication_profile"]
    if fields(p, PROFILE, "preferences"):
        for k in set(p) & set(PREFIX):
            if not isinstance(p[k], list) or not all(isinstance(x, str) and x.strip() for x in p[k]):
                bad.append(f"preferences: {k} must be a list of text")
    return bad


def sort_claims(pack, confirmed):
    """Split a well-formed draft into the accepted graph and the provisional claims."""
    g, said, provisional = pack["graph"], squash(pack["user_said"]), []

    def accept(key, claim, blocked=""):
        q = pack["quotes"].get(key)
        if not isinstance(q, str) or len(squash(q)) < 3 or squash(q) not in said:
            why = "no matching quote"
        elif key not in confirmed:
            why = "not confirmed"
        elif not same(confirmed[key], claim):
            why = "the user confirmed something different"
        else:
            why = blocked
        if why:
            provisional.append({"key": key, "why": why, "claim": claim})
        return not why

    out = {"schema_version": g["schema_version"], "updated_date": g["updated_date"]}
    for k in ("owner_label", "short_summary"):
        if k in g and accept(k, g[k]):
            out[k] = g[k]
    out["nodes"] = [n for n in g["nodes"] if accept(f"node:{n['id']}", n)]
    ids = {n["id"] for n in out["nodes"]}
    out["edges"] = [e for e in g["edges"] if accept(f"link:{e['from_id']}>{e['to_id']}", e, "" if {e["from_id"], e["to_id"]} <= ids else "an area it links isn't confirmed")]
    out["taken_on_trust"] = [t for t in g["taken_on_trust"] if accept(f"trust:{t['id']}", t, "" if t.get("domain_id") in ids | {None} else "its area isn't confirmed")]
    p = g["communication_profile"]
    out["communication_profile"] = {k: [x for i, x in enumerate(p[k]) if accept(f"{PREFIX[k]}:{i}", x)] for k in p}
    return out, provisional


def cell(v):
    return " ".join(str(v).split()).replace("|", "\\|")


def detail(o, keys):
    return [f"  - {title}: {cell(o[k])}" for k, title in keys if o.get(k)]


def markdown(g):
    out = ["# Knowledge map", "", f"Updated {g['updated_date']}. Confirmed entries only."]
    out += [f"\n{cell(g[k])}" for k in ("owner_label", "short_summary") if k in g]
    how = {"self_reported": "you said so", "inferred": "a guess you confirmed", "artifact_verified": "checked"}
    for n in g["nodes"]:
        if n is g["nodes"][0]:
            out += ["", "## Areas", ""]
        out.append(f"- **{cell(n['label'])}** ({n['id']}): {TIERS[n['tier']]}, {how[n['source']]}. Last current: {n.get('cutoff_date') or 'unknown'}")
        out += detail(n, (("ai_guidance", "How to treat it"), ("notes", "Notes"), ("evidence_receipt", "Receipt"), ("evidence_date", "Checked on")))
    for t in g["taken_on_trust"]:
        if t is g["taken_on_trust"][0]:
            out += ["", "## Taking on trust", ""]
        out.append(f"- **{cell(t['component'])}** ({cell(t['id'])}): {t['status'].replace('_', ' ')}")
        out += detail(t, (("plain_function", "What it does"), ("question_to_ask", "Ask this"), ("graduation_check", "How to check it"), ("domain_id", "Area"), ("verification_receipt", "Receipt"), ("verified_date", "Checked on")))
    for e in g["edges"]:
        if e is g["edges"][0]:
            out += ["", "## Links", ""]
        out.append(f"- {e['from_id']} {e['relation'].replace('_', ' ')} {e['to_id']}")
        out += detail(e, (("risk_note", "Risk"),))
    for k, title in (("explanation_style", "Explain it like this"), ("modal_preferences", "Formats"), ("bridge_anchors", "Good comparisons"), ("avoid", "Skip")):
        if g["communication_profile"].get(k):
            out += ["", f"## {title}", ""] + [f"- {cell(x)}" for x in g["communication_profile"][k]]
    return "\n".join(out)


def main(args):
    if len(args) not in (1, 2):
        return 1, {"status": "NOT ACCEPTED", "problems": ["give the draft file, then the confirmed file if there is one"]}
    try:
        if len(args) == 2 and os.path.realpath(args[0]) == os.path.realpath(args[1]):
            raise ValueError("the draft can't confirm itself")
        pack, yes = load(args[0]), load(args[1]) if len(args) == 2 else {"confirmed": {}}
        if not isinstance(yes, dict) or set(yes) != {"confirmed"} or not isinstance(yes["confirmed"], dict):
            raise ValueError("the confirmed file needs exactly one field, confirmed")
        problems = check(pack)
        if problems:
            return 1, {"status": "NOT ACCEPTED", "problems": problems}
        graph, provisional = sort_claims(pack, yes["confirmed"])
        problems = check({**pack, "graph": graph})
        if problems:
            return 1, {"status": "NOT ACCEPTED", "problems": problems}
    except (ValueError, OSError, TypeError, KeyError, AttributeError, RecursionError) as e:
        return 1, {"status": "NOT ACCEPTED", "problems": [f"couldn't read it: {e}"]}
    return (3 if provisional else 0), {"status": "SOME PROVISIONAL" if provisional else "ALL CONFIRMED",
                                       "accepted_graph": graph, "markdown": markdown(graph), "provisional": provisional}


if __name__ == "__main__":
    code, result = main(sys.argv[1:])
    print(json.dumps(result, indent=2))
    sys.exit(code)
