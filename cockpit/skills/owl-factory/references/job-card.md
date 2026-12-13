# Job card

For long, risky, or parallel jobs. Skip it for anything that takes one step.

| Field | Fill in |
|---|---|
| **Job ID** | Short and unique. A retry gets a new one |
| **Action ID** | For anything that must happen only once, like a payment or an email. Every retry keeps the same one |
| **Makes** | Exact files or results, in a fresh place |
| **From** | Inputs and their versions |
| **Does** | The exact command or action |
| **Check** | What proves it worked, written before running |
| **Limit** | Time, cost, or tries |
| **Shared things** | Anything another job or person might be using |
| **Don't** | What this job must not touch |
| **Needs a yes?** | Any sending, spending, publishing, or deleting |

## How it ended

Pick exactly one. Write only that one, with the proof:

- **Done:** ran, you saw it, and the check passed.
- **Check failed:** ran, but the result is wrong or empty.
- **Failed:** didn't finish.
- **Out of time:** hit its limit.
- **Blocked:** couldn't start. Say why.
- **Stopped:** someone canceled it.
- **Outcome unknown:** a real action may have happened. Stop. Don't rerun it or undo it until a record shows which.

Only **Done** counts as drawn.
