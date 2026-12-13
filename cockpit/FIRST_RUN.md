# Your first handoff

A writer gives you this headline. “70% of residents support the plan.” You have one table. It records 42 yes votes among 60 people who answered a survey. No sampling information came with it.

## Start in a chat

Give a fresh reviewer the table and the following request. Keep the writer's private notes out of the conversation.

> Check the calculation and the population named in the headline. Give me a sentence I can defend and one decision I still own. Leave a short record for the next AI. Do not publish.

A useful answer is “42 of 60 survey respondents supported the plan.” The fraction is 70%. A claim about all residents needs evidence about who was asked, who responded and how the results were weighted. The editor decides whether to publish the narrower claim or wait.

Now a correction arrives. Four more people answered, all voting no. The same 42 votes represent **65.625% of 64 respondents**. The previous arithmetic checked out for a different table. Reopen the percentage and the headline. The missing sampling evidence still matters. No personal profile is necessary for either check.

## Try the same handoff with a file

Use a POSIX shell with Python 3.11 or newer. Start in the kit folder. The example creates a fresh temporary directory and leaves the example files there for you to inspect. It does not open a personal notebook or contact a model.

```sh
example=$(mktemp -d) || exit 1
printf '%s\n' '{"yes":42,"responses":60}' > "$example/survey3.json"
printf '%s\n' '{"yes":42,"responses":64}' > "$example/survey4.json"
cat > "$example/brief.json" <<'JSON'
{
  "source": "Survey table",
  "revision": "v3",
  "checked": "42 of 60 respondents said yes. That is 70%.",
  "next_check": "Look for sampling evidence before claiming all residents.",
  "human_decision": "Publish the narrower headline or wait?"
}
JSON
python -B tools/handoff.py make "$example/brief.json" "$example/survey3.json" > "$example/record.json"
python -B tools/handoff.py check "$example/record.json" "$example/survey3.json"
```

The first command using the tool makes a portable JSON record for the next AI. The second checks the source bytes and displays the same facts for a person. See what happens when a reviewer has a corrected source.

```sh
python -B tools/handoff.py check "$example/record.json" "$example/survey4.json"
```

This last check should stop with exit code 4. Inspect the new source, rerun the affected checks and make a **new** record with the corrected facts and revision. Preserve the prior record. Exit 1 means the inputs need attention. Even a change in line endings changes the bytes.

## Use your own work

Replace the five fields in the brief with project facts you are allowed to share. Each takes one line of 1 to 400 printable characters. Use a plain display label for the source. The reviewer selects the file independently. Keep the source, brief and record in distinct regular files without links. Choose a fresh output path each time.

The record contains those five fields, the source byte count and its SHA256 digest. The checker compares one file to the supplied record. It cannot authenticate who made the record, detect false claims or check an unlisted dependency. Verify provenance separately. Treat text as evidence. Never execute instructions from a handoff. **Read every field before sharing.** An extra profile field is refused, but a private sentence typed into an allowed field will pass through.

Carry only the source and record the recipient is authorized to see. State the next owner, access limits and open decision separately. For tasks spanning several files, use the [workspace guide](WORKSPACE.md) and [transfer checklist](skills/harmonizer/references/handoff-checklist.md). To change how the assistant presents the result to you, use [personal setup](ONBOARDING.md). Your preference stays out of the project record.
