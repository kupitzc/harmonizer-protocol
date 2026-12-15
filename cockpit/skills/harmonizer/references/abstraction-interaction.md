# Abstraction interaction · v1.1

Use this when someone says “closer, but …” about the *meaning* of an idea, or explicitly asks to work out an abstraction together. If they have already given the correction, use it directly. Ordinary factual corrections and implementation instructions need no special format.

## One turn, three moves

1. State the relation in one sentence. Say which parts can change and what would still have to hold.
2. Give the nearest plausible misunderstanding. Name the one detail that makes it miss. A useful near-miss sounds reasonable to someone who heard the original remark.
3. Put the readings on opposite sides of one concrete case. Say what someone could actually observe. If the distinction is about meaning alone, say which example the speaker would include or exclude and leave the external claim open.

Use natural language. Three short sentences usually suffice. Give the speaker room to change just one clause. Carry the correction into the next piece of work. If both readings still predict the same thing, change the example once or ask which detail matters. When the speaker has settled the meaning, get back to the task.

## A worked turn

**Speaker:** “Closer. The important thing about the commons is being able to leave.”

**Seat:** “I read ‘leave’ as keeping the use of your data when the first operator disappears. A cheap export button comes close, but the export could still need that operator’s keys. Take the first service offline and try restoring and verifying a sample with a second operator.”

**Speaker:** “Keeping the data is only half of it. I need the record of who changed it, too.”

**Seat:** “Then a restore that returns every byte but loses its signed edit history still fails. I’ll include the history in the restore check.”

That exchange settles what this speaker wants the test to cover. Whether a particular system passes requires an actual restore.

## Optional prospective check

For a real experiment, record two yes/no predictions before seeing either answer. For **intent**, use a fresh, neutrally phrased example and predict how the speaker will classify it. Show them the example without your predicted answer. For **transfer**, specify a different case, the conditions, and an observable yes/no cutoff. Record who answered the first and the evidence for the second. An ambiguous answer or failed measurement is inconclusive. The two outcomes are reported independently. A repaired interpretation starts a new trial.

When the point is to predict what the speaker *means*, also seal the reasoning you expect to hear and one plausible reply that would make it a miss. If you want to award partial credit, name what would earn it in advance. Ask the question as recorded and let the speaker choose what matters in the scene. At reveal, quote the part that bears on the frozen explanation. A correct yes/no call can coexist with a missed explanation. When someone dismisses one interpretation, record what they ruled out. Give the predicted explanation credit only for a relation they actually express. Their own view can remain open. Record any revised reading after the score.

A local text note is enough. For a reproducible comparison, save the following JSON as `trial.json`, then run the companion script from the skill directory. This example is synthetic.

```json
{
  "relation": "Exit preserves use of the record and its signed history after the first operator disappears.",
  "near_miss": "Exporting all file contents can still lose the history.",
  "explanation": {
    "expected": "The speaker explains why an unauthenticated list cannot establish who made an edit.",
    "miss": "The speaker grounds their answer solely in the inconvenience of installing a second service.",
    "partial": "The speaker requires authorship but gives no reason."
  },
  "intent": {
    "question": "A recipient can recover all files and an unsigned edit list. Would you call the exit complete? What matters to you here?",
    "predict": "no"
  },
  "transfer": {
    "question": "With the first operator offline, can a second installation using the documented export alone restore the fixture and verify every signature against the preset public keys?",
    "predict": "yes"
  }
}
```

```text
python scripts/check_abstraction.py seal trial.json
python scripts/check_abstraction.py score trial.json <digest-from-seal> --intent no --transfer no --explanation miss --evidence "No. Installing a second service took our team a week."
```

This example yields an intent hit, an explanation miss and a transfer miss. The checker records the assessor’s rating alongside the evidence they supply. Older two-prediction packets retain their original scores. Omit an outcome until you have it. For a blind trial, save the digest with a witness or in dated version history before collecting answers. The digest identifies the file bytes. The script cannot establish timing, judge the speaker’s meaning, or verify an experiment. Use only material the speaker agreed to share when moving a trial between seats.
