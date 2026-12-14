# Call a seat from any directory

Install this checkout with `uv tool install --editable .` and run `hzm bind-workspace PATH` once. Select the trusted cockpit directory containing `projects.json`. The binding belongs to the operating-system user. An explicit `--root` or `HZM_ROOT` can select a different cockpit for a new call.

### Make a project call

From a terminal, editor, or chat with shell access, run this command with your own seat, reviewer and registered project ID.

```sh
hzm call --from writer --to reviewer --repo demo-project --authorized-by owner --prompt "Read the usage guide and explain how a result is verified." --json
```

Inside a registered checkout the closest matching project is selected. From an unrelated directory, supply `--repo` by name. A child process inherits the project, caller identity for its next request, and parent run ID through its environment. A project call starts in the registered checkout, even if the sender is in another repository. A new shell with no project context asks for a project ID. A desktop chat with no shell needs a connected host to make the call.

The default is read-only with nested calls disabled. When the operator wants the first worker to consult a peer, add `--max-nested 1 --max-depth 2` to the first call. The child can then run `hzm call --to reviewer --prompt "Check this finding." --json`. The receipt links the child to the parent. Identity and nesting metadata travel through local CLI processes. An HTTP-only provider needs a host-side tool to initiate its own next call.

For a live call, inspect `status`, `reply_text`, and `run_id`. A completed call returns the provider's final answer. Manual mailboxes and accepted asynchronous jobs return exit code 3 while an answer is outstanding. `--dry-run` previews routing and the exact context without contacting a provider. The legacy standalone `invoke` command retains its explicit global-workspace workflow.

### Read the same project notes through Git or a model API

The operator selects two local documents, one project description and one usage guide, and a separate private Git checkout. Local documents remain authoritative. A guide registration authorizes including those two documents in that project's calls. Choose files appropriate for every provider used on that project. The private repository controls access to the Git copy. A hosted provider also receives the selected text when HZM calls it.

```sh
hzm guide sync --root COCKPIT --project demo-project --description README.md --usage docs/USAGE.md --mirror PRIVATE_CHECKOUT
hzm guide refresh --root COCKPIT --project demo-project
```

Set `projects/** -text` in the mirror's `.gitattributes` before adding files, so Git preserves the source bytes on every platform. Commit and push the generated project directory to the private remote. After edits, run `refresh`, inspect the diff, commit and push. Each call records both document hashes in `project_guide_sha256`.

To keep an enrolled pair in sync automatically, schedule the following command on the source machine under the account that has Git and GitHub CLI access. It reads local edits, including saved edits awaiting a source commit. Enroll only files intended for the readers of the private mirror.

```sh
hzm guide publish --if-changed --root COCKPIT --project demo-project --github OWNER/PRIVATE-REPO
```

The publisher verifies the destination's GitHub identity and private visibility before sending content. It builds a commit from the remote branch, including only the two guides and their manifest. Concurrent remote updates cause a retry on the next invocation. Successful verification is recorded in the cockpit's local `.hzm/project_guides/` directory. Unchanged files use that receipt for up to one hour. Omit `--if-changed` for an immediate remote check.

A collaborator with read access can clone or pull the mirror and read either Markdown file with plain Git. The manifest pins the exact bytes. From the mirror checkout, these commands work without the original project or the operator's cockpit registry.

```sh
git show HEAD:projects/demo-project/description.md
git show HEAD:projects/demo-project/usage.md
hzm guide read --mirror . --project demo-project --json
```

An API without filesystem tools needs the text in its input. HZM reads the registered guide on the caller's host and sends the description and usage in the request. Giving the model a private GitHub URL alone cannot supply those bytes.

### Portable guide verification

A Git reader can fetch `projects/<project>/manifest.json`, `description.md` and `usage.md` at one immutable commit using its own read access. The manifest contains exactly `schema` (`harmonizer.project_guide.v1`), `project_id` and `sha256` with the two lowercase SHA-256 values keyed by `description` and `usage`. Hash the original file bytes, including any BOM or final newline, and check the expected project ID. Get the expected revision from the handoff's trusted sender or release record.

The [True Digital Commons guide verifier](https://github.com/kupitzc/true-digital-commons/tree/main/bridges/project_guide) demonstrates this comparison offline with synthetic documents and a standard TDC receipt. Verification establishes byte identity. Permission to send a guide to another provider and evidence that a reader understood it are separate decisions.
