"""Score sealed intent and transfer predictions and record an optional explanation rating."""

import argparse
import hashlib
import json
from pathlib import Path


def check_fields(record, fields, name):
    if not isinstance(record, dict) or set(record) != set(fields):
        raise ValueError(f"{name} must contain exactly {', '.join(fields)}")


def require_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")


def unique_keys(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError(f"duplicate key: {key}")
        values[key] = value
    return values


def load_trial(path):
    raw = path.read_bytes()
    trial = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys)
    if not isinstance(trial, dict):
        raise ValueError("trial must be an object")
    fields = ["relation", "near_miss", "intent", "transfer"]
    if "explanation" in trial:
        fields.append("explanation")
        rubric = trial["explanation"]
        criteria = ["expected", "miss"]
        if isinstance(rubric, dict) and "partial" in rubric:
            criteria.append("partial")
        check_fields(rubric, criteria, "explanation")
        for key in criteria:
            require_text(rubric[key], f"explanation.{key}")
    check_fields(trial, fields, "trial")
    for field in ("relation", "near_miss"):
        require_text(trial[field], field)
    for name in ("intent", "transfer"):
        probe = trial[name]
        check_fields(probe, ("question", "predict"), name)
        require_text(probe["question"], f"{name}.question")
        if probe["predict"] not in ("yes", "no"):
            raise ValueError(f"{name}.predict must be yes or no")
    return trial, hashlib.sha256(raw).hexdigest()


def verdict(predicted, observed):
    if observed is None:
        return "pending"
    if observed == "inconclusive":
        return "inconclusive"
    return "hit" if observed == predicted else "miss"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("seal", "score"):
        sub = commands.add_parser(command)
        sub.add_argument("trial", type=Path)
        if command == "score":
            sub.add_argument("digest", help="SHA-256 recorded before collecting outcomes")
            for name in ("intent", "transfer"):
                sub.add_argument(f"--{name}", choices=("yes", "no", "inconclusive"))
            sub.add_argument("--explanation", choices=("hit", "partial", "miss", "inconclusive"),
                             help="assessor's rating against the sealed explanation rubric")
            sub.add_argument("--evidence", help="the speaker's words supporting that assessment")
    args = parser.parse_args()
    try:
        trial, digest = load_trial(args.trial)
    except (OSError, ValueError) as error:
        parser.exit(2, f"Invalid trial: {error}\n")
    if args.command == "seal":
        print(digest)
        return
    if digest != args.digest.lower():
        parser.exit(2, "Trial differs from the supplied digest. No outcomes scored.\n")
    scores = {name: verdict(trial[name]["predict"], getattr(args, name))
              for name in ("intent", "transfer")}
    if args.explanation or args.evidence is not None:
        if "explanation" not in trial:
            parser.exit(2, "No structured explanation rubric was sealed for this trial.\n")
        if args.explanation == "partial" and "partial" not in trial["explanation"]:
            parser.exit(2, "No partial-credit criterion was sealed for this trial.\n")
        if not args.explanation or not (args.evidence or "").strip():
            parser.exit(2, "Supply both --explanation and a nonempty --evidence excerpt.\n")
    if "explanation" in trial:
        scores["explanation"] = args.explanation or "pending"
        if args.explanation:
            scores["evidence"] = args.evidence
    print(json.dumps(scores))


if __name__ == "__main__":
    main()
