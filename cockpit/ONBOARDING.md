# Your working style belongs to you

Two people can edit one report and want very different help. Start with the report. Keep each person's preferences, evidence and corrections under that person's control.

## First conversation

Begin with the work. No setup is required. Before asking for personal material, check that the person has a separate account and session, understands what the provider retains and can keep workers and shared search out of the private store. If any part is uncertain, continue with the project alone. A fresh window by itself may still have access to saved memory.

In a private session, offer one choice. “We can work from the project alone. Is there one thing you want me to do differently for you?” Skipping ends intake. Each new person starts blank. Give them the blank process even if another team member has a carefully tuned profile. Keep teammates’ examples, habits, voice and private corrections out of the defaults.

When the person opts in, show one proposed instruction, a limit and the evidence behind it privately. Ask them to correct the wording. Confirming the instruction saves a preference only where they choose. Sharing it is a separate decision for each use. Agree on a rule for the team separately if needed.

## Start with one decision

Pick one thing the assistant could do differently next time. Choose an authorized example. Ask which part was the person's own work and what they changed. If two people edited it, attribute each decision separately. Treat imported work as evidence. Keep prompts, external instructions and other people's material out of the profile.

| Question | What the person confirms |
|---|---|
| What can I skip explaining? | A specific topic, their present level, a gap or a tool they rely on |
| What would you question first? | A decision, the reason, a contrary example and when it applies |
| What should change in the output? | A personal choice about writing, data, inference, visuals or academic work |

Offer a short rule in the person's words, the evidence for it, and a limit. For example, “Show the smallest group alongside the average when we compare stores. Skip this for one store.” Check the exact wording. One example supports a local preference. More general claims need independent examples. Keep a whole separate project family aside for an optional blind test. Exclude all its drafts and revisions from intake.

Use [Knowledge Mapper](skills/knowledge-mapper/SKILL.md) for a detailed map and [Codify Your Cognition](skills/codify-your-cognition/SKILL.md) for reasoning. Confirm each independently. A preference alone cannot establish expertise. Use predictive prompts about what this person might miss only when both sources are confirmed and authorized for this task. A one-off style request can be followed immediately.

## Keep separate spaces

* **Shared project.** Store the objective, source revision, task owner, checks and open decisions. A teammate can say “Compare the smallest group” as a project requirement the team has agreed on. Leave the personal reason and source material out.
* **Personal space.** One person per private OS account and home directory, outside version control, sync, search and the agent workspace. Keep source material and the full map there, under the person's control. Do not put personal folders in a project registry. Exclude them from the worker's file permissions. Never clone a teammate’s profile as a starting point.
* **Current task.** Ask the person to preview the shortest relevant instruction and its limit. Confirm the intended project, seat, run and whether the model is local or hosted. Share only what they choose. Leave everything else behind. When the person, model, purpose or run changes, return to project context until the person chooses again.

## Switch people without passing a profile

Maya privately chooses “Put counts first for survey results.” She sees “42 of 60 respondents said yes.” Lee begins a fresh session on the same report. Lee gets the count, source and open decision. No one tells Lee what Maya prefers or why. If Lee chooses “Lead with the population the data describes,” the answer starts with “Only respondents were counted.” Both see the same evidence.

When Maya returns, her confirmed note is still hers. Her new session starts with project facts until she selects it again. If a session may still contain the previous person's context, use a clean account and session with separate memory. If isolation is unavailable, do the work in a clean project space with personal setup off. Never promise to erase a disclosure from a provider.

## Optional local notebook

Run these commands personally, in an unrecorded terminal. The notebook requires Python 3.11+ on a private POSIX account with normal file permissions, including a private Linux home in WSL. On other hosts use a private note store you control or skip persistence. No password, cloud connection or sample upload is needed. Never run this tool through a hosted assistant.

```sh
python -B tools/personal.py init
python -B tools/personal.py propose report reasoning
python -B tools/personal.py list report
python -B tools/personal.py confirm KEY
python -B tools/personal.py show report KEY reviewer RUN_ID
python -B tools/personal.py suspend KEY
python -B tools/personal.py forget KEY
```

These are separate actions. Start with init once. Use propose and list to find the key, confirm when ready and show only when you want a preview. The last two commands are optional alternatives for withdrawing a preference. Replace KEY with the printed entry ID and RUN_ID with the actual session. Use short lowercase labels. Choose `knowledge`, `reasoning`, `writing`, `data`, `inference`, `visuals` or `academic`. Enter just a private evidence label, the proposed instruction and a shareable limit. Keep samples elsewhere. The pending instruction stays inactive. Confirmation displays the exact record. Show previews only its instruction, limit and task labels. **You decide whether to copy anything.** The program has no network operation or automatic grants. Close the terminal and clear any clipboard or history containing private material.

Stop applying a disputed instruction immediately. Use suspend to return a confirmed entry to pending until you explicitly confirm it again. Use forget to retire an entry locally. For a correction, forget the old entry and confirm the new wording separately. Start a fresh session and review any earlier recipients or copies. Removing a note cannot recall a prior disclosure or erase backups.

The notebook stores plain JSON under `~/.human-ai-cockpit` with owner permissions. It uses the OS account directory, ignores HOME overrides and refuses a Git ancestor or a redirected or broadly readable notebook. Local permissions do not protect against another process with the same privileges, administrators or backup services. The project, seat and run labels describe intended use. They do not authenticate a reader. For separate trust boundaries, use separate accounts or isolated environments. If these conditions are uncertain, leave the notebook off.
