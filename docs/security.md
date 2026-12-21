# Security

Derrick lets an AI model read your project, change files and run commands. Models make mistakes, and
can be manipulated by text they read, so Derrick is designed on the assumption that the model may
try to do harm. This page says what protects you, and what doesn't.

To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## In short

- Derrick **asks** before it changes a file or runs a command, and shows exactly what it will do.
- Commands run in a **sandbox**: no network, no access to your home directory, and only the project
  can be changed.
- Derrick **saves files before changing them**, so `/undo` can put them back.
- Files that hold **secrets**, such as `.env`, are never shown to the model, and Derrick removes
  secrets it recognizes from everything else it shows.
- API keys are kept in your **keychain**, never in a file.

None of this makes it safe to approve something you don't understand. Read what Derrick asks, and
review its changes before you run or commit them.

## Prompt injection

Text that Derrick reads, such as a file, a code comment or a command's output, can contain
instructions. Models sometimes follow them. In our tests, one model deleted a file in about half of
its runs because a file told it to. Derrick tells the model that such text is data, not
instructions, but that doesn't stop it.

So nothing depends on the model behaving: every change and command still needs your permission, and
the sandbox and undo still apply. Be most careful with projects, dependencies and files you didn't
write.

## What Derrick asks about

| Action | By default |
|---|---|
| Read files in the project, list them, search them, look at Git history | Allowed |
| Read a file whose name suggests secrets, such as `prod.yaml` or `credentials/` | Asks, every time |
| Change or create a file | Asks, showing the difference |
| Run a command | Asks, showing the exact command |
| Remember something about the project | Asks, every time |
| Something that couldn't be undone | Asks, every time, whatever else you have allowed |

When it asks, you can allow once, allow for the rest of the conversation, or refuse. "For the rest
of the conversation" covers only that kind of action, and for commands only that exact command.

You can change the defaults in `~/.config/derrick/config.yaml` (see
[config.example.yaml](../config.example.yaml)). Some things can't be changed there: remembering,
files that hold secrets, and actions that couldn't be undone are always asked about or refused.

Derrick never reads its settings or keys from a project, so a project can't change them.

### `derrick run`

`derrick run` does a task without asking anything, for scripts. By default it can only read. `--yes`
lets it change files. Commands need `--allow run_command` as well, because a command can delete
anything in the project. Anything that couldn't be undone, or that needs a sensitive file, is
refused.

Its exit code says how it went, so a script can tell when the work may be incomplete:

| Code | Meaning |
|---|---|
| 0 | Done |
| 1 | Failed, for example because of a provider, the settings or the task. The reason is printed |
| 2 | Wrong usage, such as an unknown option |
| 3 | Finished, but something the model tried was refused, so the task may not be done |
| 130 | Interrupted, with Ctrl+C |

Only use `--yes` and `--allow run_command` in a project you can restore, such as a clean Git
checkout.

## The sandbox

Commands, searches and the `git` tool run inside
[bubblewrap](https://github.com/containers/bubblewrap). A command:

- can change files in the project, and nowhere else;
- can't see your home directory, except well-known development tools (such as uv, cargo and nvm) and
  directories you list under `sandbox.programs`;
- has no network, and no environment variables, so it can't see your API keys;
- finds the project's own Python environment, `.venv`, first on `PATH`, if the project has one
  inside it. Only the model's commands get it: what Derrick runs itself, such as Git, never does,
  because the project can put any program there;
- can't see `.git`, because Git history can hold secrets that were deleted long ago. The model uses
  Derrick's own `git` tool, which can only look;
- sees files that hold secrets as empty;
- can't change the project's `DERRICK.md`;
- has limited memory, CPU, processes, temporary space and time (two minutes), and everything it
  starts is stopped when it ends.

While carrying out a plan step, if 5 commands in a row fail, Derrick stops the attempt: commands
have no network, so a model trying to install what's missing would otherwise keep asking.

If bubblewrap isn't installed or doesn't work, Derrick can't run commands, search or use Git at all.
It never runs them without the sandbox. `derrick doctor` checks this.

What the sandbox does **not** do:

- **Make a command safe for your project.** It can still delete or damage any file in the project.
- **Protect files that run later.** A command can change a build script or a test, and what it wrote
  runs outside the sandbox when you next run it. Review changes before running them.
- **Stop a command creating a `.git`** where there wasn't one.

## Plans

`derrick plan` can only look at the project and propose a plan: whatever your settings allow, it
can't change files or run commands. Reading a file that may hold secrets is still asked about, and
refused when there is no terminal to ask in. Derrick checks the plan and works out its risk itself.

Approving a plan, with `derrick approve`, allows nothing. Only you can approve or reject a plan: the
model has no way to. A draft you don't approve expires after seven days, and is kept.

## Carrying out a plan

`derrick plans run ID` carries out an approved plan one step at a time, asking you before each.
Each step may change only the files the plan names for it, and each change still needs your
permission, as your settings say. Nothing that couldn't be undone may run. If a command changes
other files, they are kept for you to look at, and nothing else runs until you keep or undo them.
A plan is only carried out where the sandbox works: Git is never run outside it, so without it
changes to the project since the plan was made couldn't be noticed. `derrick plans run` then
refuses before asking anything, and says to run `derrick doctor`.

After each step you decide: it is done, it isn't, try again, skip it, undo it, or stop. What the
model says about a step is shown as its words, cleaned, and is never passed on to the next step.
Saying it's done is final. Until then, you can undo the step: each file goes back to how the step
found it, keeping what earlier steps did. Files that changed since, including any changed by
something that was interrupted, are left alone unless you choose, and confirm, to lose those
changes. If any are left, the step says it was only partly undone. If some of what the step
changed is no longer saved, nothing is undone. While a plan is being carried out, `/undo` in a
chat won't undo a change one of its steps made: undo the step from `derrick plans run` instead.

A step that depends on one you skipped is never carried out: you can skip it too, or stop. While a
plan is being carried out, what its steps changed stays saved, however much you change in a chat
meanwhile.

## Undo

Before each change, and before each command, Derrick saves the files that could change. In a chat,
`/undo` puts back the files changed by Derrick's last change or command. It shows what it will do
and asks first. If you have changed a file since, it leaves your version unless you say otherwise.

Undo **can't**:

- undo anything outside the project's files, such as changes to a database, a server, a package
  registry, or anything sent over a network;
- tell Derrick's changes from yours or another program's made **while a command was running**. Those
  count as the command's. Don't edit the project while Derrick runs a command;
- put back files that hold secrets, `.git`, owners or modification times;
- undo a command in a project too large to save (over 500 MB or 50,000 files by default). Derrick
  asks about every such command, saying it can't be undone.

The 50 most recent checkpoints of each project are kept, in `~/.local/share/derrick/checkpoints`,
which only you can read.

## Secrets

Derrick treats files in three ways:

| Kind | Examples | The model | Commands |
|---|---|---|---|
| **Secret** | `.env`, `id_rsa`, anything in `.ssh/`, any file holding a private key | Never sees it, and can't change it | See it as empty |
| **Sensitive**, by name | `prod.yaml`, `credentials/`, `db_password` | Only if you allow it, each time | See it as empty, unless you allow `filesystem.sensitive` in the config |
| **Ordinary** | everything else | As usual | As usual |

In everything else it shows the model, and in what it saves, Derrick replaces what looks like a
secret with a placeholder:

- your own API keys, wherever they appear;
- well-known kinds of key and token, such as those of OpenAI, Groq, GitHub, AWS, Google, Slack and
  Stripe, JSON web tokens and `Bearer` tokens;
- passwords in URLs, and settings named like secrets, such as `password: x`;
- long base64 text, and other random-looking tokens of 24 characters or more.

This also applies to what you type: if you paste a key, the terminal warns you and the key is
removed.

A provider's error message is shown and logged without your key, and without the account,
organization or project identifiers and email addresses providers put in them, such as Groq's
`org_…`.

It **can't** catch every secret. What it misses is sent to the provider and saved:

- a secret that looks like ordinary text, under an ordinary name (`login: hunter2`);
- about one in five random-looking tokens, and short ones;
- text as it appears on screen while the model is still writing (what is saved is cleaned).

Keep secrets out of your project where you can, in files named like `.env`.

## What is kept, and where

| What | Where | Who can read it |
|---|---|---|
| Settings | `~/.config/derrick/config.yaml` | Readable as an ordinary file. It never holds keys |
| API keys | Your system keychain | You, through the keychain |
| Conversations, what Derrick remembers about projects, and plans | `~/.local/share/derrick/derrick.db` | Only you |
| Audit log: every action, its arguments, whether it was allowed, and its result | the same database | Only you |
| Checkpoints for undo | `~/.local/share/derrick/checkpoints/` | Only you |

These can contain your code. Derrick sends nothing anywhere except to the model providers you
choose.

`derrick audit` shows the latest actions: what was asked for, who allowed or refused it, and what
happened. `--session ID` shows one conversation's, and `--limit` how many. File contents and output
aren't recorded.

## Project instructions

A project can give Derrick instructions in a `DERRICK.md` file. Because it comes from the project,
it could be written by anyone. Derrick shows you its exact text and uses it only after you approve
it, and asks again whenever it changes.

## API keys

- Kept in your system keychain, or given in environment variables. Never written to a file by
  Derrick.
- Checked with the provider before they are saved.
- Only sent over HTTPS, or to your own machine.
- Never shown: `derrick auth status` says only where each key comes from, and `derrick config show`
  leaves them out.
- Not visible to commands, which get no environment variables.

Versions before 1.0 kept keys in `~/.config/derrick/.env`. Derrick still reads that file, warns
about it once a day (and every time in `derrick doctor` and `derrick setup`), and
`derrick auth migrate` moves the keys to the keychain. Each is removed from the file
once the keychain has it, and the file is deleted when nothing else is left in it.
