# Run a multi-seat campaign

A campaign item records who will take a piece of work and who can review it. A lease records who can edit a file now. A release decision belongs to the person responsible for the project. Keeping these three records separate lets two teams cooperate without granting publication rights when someone claims a task.

See the [campaign record and CLI reference](CAMPAIGN_ITEMS.md) and the [cross-model swarm protocol](SWARM_PROTOCOL.md) for the full operating procedure.

## Pick up and claim work

Use a project and seat from your own workspace registry. Run these commands from the cockpit directory. Replace `demo`, `writer`, and `reader` with your own IDs.

```sh
python tools/seat_flag.py pickup --repo demo --seat writer
python tools/campaign.py add --repo demo --seat writer --coord R1.T1 --title "Check survey denominator" --id survey-check --review
python tools/campaign.py start survey-check --repo demo --seat writer --freeze 60
python tools/campaign.py review survey-check --repo demo --seat writer
python tools/campaign.py claim survey-check --repo demo --seat reader
python tools/campaign.py done survey-check --repo demo --seat reader
```

The campaign board holds planned work and dependencies. A freeze covers active file or cell ownership. Each item records transitions and supporting revisions. A reviewer can reopen the work when evidence changes. Private repositories can keep coordination records inside the checkout. Configure a private runtime directory for public projects. Keep actual briefs, message threads, allocation records, and worker patches there.

## Coordinate a larger change

| Stage | What the next person receives |
| --- | --- |
| Plan | The objective, reference revision, file owners, acceptance checks, and limits on children, depth, concurrent runs and total runs. Give shared configuration to one integrator. |
| Build | Each writer has its own worktree and a disjoint set of paths. Each hands back a patch, a digest and the checks it ran. |
| Integrate | The integrator verifies patch scope, applies changes together, runs the combined suite and identifies the resulting commit. |
| Review | A reader outside the contributor list checks that commit against the original criteria. For a blind review, give them the brief and source before sending anyone else's verdict. Record checks that could not run. |
| Decide | The human sees the revision, findings, repairs and outstanding questions. A review or completed task never provides its own release authorization. |

Use a single host for worktree claims and local locks. Remote copies of the task board are useful for reading and handoff. Independent clones can claim the same item before learning about each other. A disposable worktree also shares the host process's permissions. Enforce filesystem restrictions at the host boundary for an untrusted adapter.

## Change seats or stop

If a worker runs out of allocation, preserve its last commit, pending reservations, remaining files and next check. The next seat can resume from those records. Resolve an uncertain provider launch before returning its reservation. A family change can bring another perspective, but shared sources can still produce correlated errors.

Freeze checks before dispatch. If two repair rounds leave the same blocking finding, bring the counterexample and attempted repairs back to the lead. See the [runtime guide](SEAT_CHANNELS_AND_CROSS_INVOKE.md) for the commands for dispatch, allocation and applying a worker artifact.
