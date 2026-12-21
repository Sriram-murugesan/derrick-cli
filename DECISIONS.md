# Decisions

Newest last. To change a decision, add a new entry that replaces it.

## 001: A library, not a service
The CLI and native host each run the engine in-process. This avoids managing and securing a
background service. The cost is that a task ends when its process does, and the two processes
share only the database.

## 002: Python packages named `derrick_*`, in a uv workspace
The original layout would have created top-level imports such as `events` and `runtime`, which
are likely to clash with other packages. Each package is added in the milestone that needs it.

## 003: Contracts are a module with no internal dependencies
Types used by several modules live in `contracts`. This prevents most circular imports. A small
test enforces the rules, rather than another dependency.

## 004: Commands as well as events
Events only flow from the runtime to interfaces. Approvals and cancellation must flow back, so
interfaces send commands.

## 005: The host decides where a task came from
A web page could manipulate a browser task. The native host marks its tasks as `browser` and
restricts their tools. Commands have no origin field, so a client cannot claim to be the CLI.

## 006: Only `execution` runs tools
The registry stores tools and `permissions` decides, but only `execution` acts. With one path,
there is one place to check that permission was enforced.

## 007: Sessions and memory are separate
Sessions own conversation history. Memory owns facts that outlive it.

## 008: Capabilities belong to models
Support for tools and structured output differs between models at the same provider.

## 009: Native Ollama API
Ollama's OpenAI-compatible API can't set the context size per request, so long prompts may be
silently cut. The cost is a separate adapter.

## 010: Only the router retries
SDK retries are turned off. Two layers would multiply attempts and break timeouts.

## 011: No sandbox, no terminal tools
Derrick uses bubblewrap on Linux. Where a sandbox doesn't work, tools that run code are disabled
rather than run unprotected. macOS and Windows lose terminal tools for now.

## 012: Tool arguments stay raw until parsed
`ToolCall` keeps the model's arguments as a string. Malformed JSON is common, and this lets the
runtime show the model its error.

## 013: Strict contracts
Unknown fields are rejected. For untrusted input, an error is safer than ignoring a field. The
cost is that changing a serialized field needs a new schema version.

## 014: Apache-2.0
Permissive, with a patent grant.

## 015: Named Derrick
The project was first called Forge Engine, but Foundry and Atlassian Forge both install a `forge`
command. Renamed before the first commit, so nothing needs migrating.

## 016: Config is never read from the workspace
A downloaded repository could otherwise point a provider at its own server and collect the
user's API key. Settings and `.env` come only from the user's config directory.

## 017: Providers stream with `AsyncGenerator`
The contract first said `AsyncIterator`, which can't be closed. Stopping a response early needs
to close the connection, or a local model would keep generating.

## 018: Retry only before output
Once any text has arrived, the user may have seen it, and a second attempt would contradict it.

## 019: A supported feature must be known, not guessed
If Derrick can't tell whether a model supports tools or structured output, it refuses and says
how to enable it in config. Some providers silently ignore unsupported features, which would be
harder to diagnose. The cost is some setup for unknown models.

## 020: Responses are validated by Derrick, not the SDK
The OpenAI SDK doesn't check that responses have the right shape. Derrick validates the fields
it uses, so a strange response is a clear error instead of a crash.

## 021: Publishing an event never waits
Interfaces can be slow, but shouldn't hold up a task or delay cancelling it. Waiting text is
merged instead, so queues stay short without dropping anything.

## 022: A failed model call can be retried after showing text
This adds to 018, which still applies to the router. If a model produces something unusable, the
runtime sends `ModelCallFailed`, which tells the interface to discard the partial text.

## 023: Tool calls run one at a time
Models can ask for several at once. Running them in order keeps permission requests and file
changes predictable. The cost is speed.

## 024: Only the `instructions` module creates system messages
A test enforces this. It is easier to check than reviewing every use for untrusted text.

## 025: The sandbox is tried, not just looked for
Some systems install bubblewrap but block it. Derrick runs a command in it at startup, and has no
terminal tool unless that works. In CI, a broken sandbox fails the tests instead of skipping them.

## 026: All of `.git` is read-only in the sandbox
Protecting only hooks and config isn't enough: a test showed that a command could rename `.git` and
make a new one. The cost is that commands can't commit.

## 027: Reading files in the workspace doesn't ask
The user chose the workspace, and constant questions teach people to approve without reading. The
cost is that they are sent to the model provider without asking, except for secrets (029). Config can
change this.

## 028: A command that fails is an error with output
A non-zero exit code is reported to the model as an error, along with whatever was printed.

## 029: Files that hold secrets are off limits
Asking wouldn't work for commands, which can read any file in the workspace, so these files are
emptied in the sandbox and refused by the file tools. Keys in other files are removed from tool
output by their format. A file can't then be written with the placeholder, which would destroy the
key. The cost is that a program that needs its `.env` won't work in the sandbox.

## 030: systemd limits what commands use
Limits set on a process don't apply to what it starts, so a command could get around them by starting
more. Linux control groups cover everything, and `systemd-run` sets one up without administrator
rights. It is not required: without it, Derrick falls back to limits on each process.

## 031: Interfaces share one way to start the engine
`host.open_engine` connects the parts, so that the CLI and the native host can't differ in how tools
are checked. A test stops the CLI importing the parts itself.

## 032: Approving a workspace's instructions covers their exact text
Otherwise a repository could win approval with harmless instructions, then change them in an update.

## 033: The config file is edited as text
`derrick models use` replaces only the lines it must, because rewriting the file from its parsed form
would lose the user's comments. The result is checked before saving.

## 034: The chat uses prompt_toolkit
Python's own input can't draw an input box or menus, and stops everything else while it waits. Rich
can draw, but not read keys.

## 035: A permission menu starts with nothing chosen
And ignores anything typed before it appeared. Otherwise, pressing Enter at the wrong moment could
approve something the user hadn't read.

## 036: Edits replace exact text
`edit_file` takes the old text and the new, not line numbers or a patch, which models get wrong. The old
text must appear exactly once, so an edit can't land in the wrong place.

## 037: Searching uses Git, in a read-only sandbox
`git grep` is on nearly every developer's machine, and knows which files to ignore. Python's own regular
expressions can hang the whole program on a bad pattern, but a separate program can be stopped.

## 038: The conversation is shortened only in what is sent
Saved history stays complete, so a better way of shortening it can be used later, and nothing is lost if
a summary is poor.

## 039: Memories need the user's approval, every time
They become instructions in every later conversation. Otherwise a hostile file could have the model
remember something, and control it from then on.

## 040: `derrick run` never asks
It is for scripts, where nobody may be there. Anything that needs permission is refused unless the
command line allowed it.

## 041: Every command is treated as destructive
Looking for `rm` misses scripts, other languages and redirection, and would give false confidence. So the
whole workspace is saved before every command. The cost is time and disk space in large projects.

## 042: Saved contents are files, not database rows
They can be large, many are identical, and the audit log must not hold them. Naming each by its hash stores
it once and shows if it's damaged.

## 043: What can't be undone is always asked about
Otherwise "don't ask again" in a small project would carry on silently once it had grown too big to save.

## 044: `--yes` and "don't ask again" don't cover commands
Permission to run one command isn't permission to run any. `--yes` covers edits, and "don't ask again"
covers exactly the same command. This replaces part of 040, and makes existing scripts that rely on
`--yes` to run commands add `--allow run_command`.

## 045: Commands can't see `.git`
A secret committed by mistake stays in Git's history, and one only added stays in its objects, where
nothing can filter it out. Hiding `.git` is the only complete answer. The cost is that commands can't run
Git, or tools that ask it for a version. The `git` tool, which can't show a file's contents by its hash,
remains, and `sandbox.share_git` turns it back on.

## 046: Files that may hold secrets need permission each time
Nothing can tell for sure whether `prod.yaml` holds a password, so guessing either way is wrong. Asking
every time means the user decides, with the file named. Allowing it in the config only lets commands see
them, because a config setting isn't a decision about a particular file.

## 047: Secrets are removed from the audit log
It records what a model asked for, and a model may be tricked into repeating a secret. Arguments are
cleaned value by value, as some secrets are only recognized at the start of a line.

## 048: API keys are kept in the system's keychain
A plain-text file readable only by the user still ends up in backups and is easy to copy by mistake.
The `keyring` library uses the macOS Keychain, Windows Credential Manager or the Secret Service on
Linux. Backends that keep keys in a file of their own, or nowhere, are refused, so there is never a
silent fallback; environment variables are the alternative. A key is saved only once its provider
accepts it. The old `.env` file is still read, so upgrading breaks nothing, with a warning and
`derrick auth migrate`.

## 049: `derrick setup` replaces `derrick init`
It matches what the command does. `init` still works, hidden from help.

## 050: Derrick processes take turns in a workspace
A command's checkpoint compares the whole workspace before and after. A second Derrick writing a file
meanwhile would have that file undone with the command, without a warning. A file lock per workspace
makes them wait for each other. The user's own edits can't be locked out, which is documented.

## 051: Linux only, with Windows through WSL2
The sandbox and the safe file handling rely on Linux. Supporting other systems natively means new
security-critical code that can't be tested here, so 1.0 refuses to start on them, and points Windows
users to WSL2. Native Windows is planned for later.

## 052: Secrets are removed from prompts, answers and random-looking tokens
A user may paste a key into a chat. It would be saved, and sent to the provider. Derrick also knows
the user's own keys exactly, so removes them wherever they appear, whatever they look like. Detecting
unknown keys by randomness alone mistakes names in code for keys, so a token must also switch between
upper case, lower case and digits more than words do. This was measured, not guessed, and is still
not complete, which is documented.

## 053: Upgrading the database: copied first, one transaction, never deleted
Users keep their conversations across versions. A copy is made before each upgrade, so a mistake in
one can be undone by hand. The upgrade itself is one transaction, so being killed halfway leaves the
old database. A damaged database is reported, with how to keep it, never deleted or replaced: it may
be the only copy of the user's work.

## 054: A used-up allowance and a missing model are not retried
Providers send both as ordinary errors, often 429 or 404. Retrying wastes the user's time and, for a
quota, may cost money. They are told apart by the provider's message, which is only used to decide
the kind.

## 055: Secret patterns check candidates in code
Conditions written into a regular expression as look-aheads made it scan a long line again from every
position. A 100,000 character answer from a model took minutes. Each pattern now finds candidates in
one pass, and code checks them.

## 056: Two packages, released together, with bounded dependencies
`derrick-cli` needs exactly the `derrick-engine` of the same version (`==`), because the engine's
Python interface isn't stable yet and the two are only tested together. Every other dependency has
an upper bound, so a new major version elsewhere can't break an installed Derrick, and its lower
bound is tested: CI runs the tests with the oldest version of each that the packages accept. The
packages say they need Linux, because that is where the sandbox works. A test builds both and checks
what would be published, so that private files, such as the logo, can't be included by accident.

## 057: The documentation is tested
Guides that name a command, setting or page that doesn't exist mislead the people who most need
them. A test checks that every link and anchor works, every `derrick` command and option and every
`/` command in the guides exists, and every settings example is valid. The guides describe only what
Derrick does now; plans are in the roadmap.

## 058: `derrick run` exits with 3 when something was refused
A script needs to know whether the work was done. When the model tries something that isn't
allowed, it usually carries on and answers anyway, so exiting with 0 would report success for work
that may be incomplete. 3 is used, rather than 1, so that scripts can tell "refused" from "failed".
Both actions the user's flags didn't allow and actions the config denies count.

## 059: The audit log can be read with `derrick audit`
Users who want to check what Derrick did shouldn't need SQLite. The command only reads. It shows a
one-line summary of each action, never file contents, which aren't recorded anyway, and shows what
a model wrote with control codes made visible, like everything else from a model.

## 060: The repository is called derrick-cli
It was still called forge-engine. Using the name of the package people install makes the project
easier to find. GitHub sends the old address to the new one.

## 061: Releases are published by a workflow, without a token
Pushing a version tag publishes both packages from GitHub Actions, using PyPI's trusted publishing.
No token can leak, and PyPI accepts uploads only from this workflow and environment. The tag must be
on `main`, where CI must pass, and must match both versions. TestPyPI comes first, and PyPI waits
for the maintainer's approval. The workflow uses `uv publish` rather than another action.

## 062: A limit per minute is never taken for a used-up allowance
Groq's message for a limit per minute ends with a link to its billing page. The word "billing" made
1.0.0rc1 treat a wait of a few seconds as an allowance used up, and give up at once, so free plans
failed on any task longer than a few steps. Now a limit per day counts as used up, a limit per minute
or second never does, and words like "billing" count only outside links. When there is no
`Retry-After` header, the wait the message gives ("try again in 4.37s") is used.

## 063: A plan is a proposal that Derrick checks for itself
For Derrick 2.0, a model can propose a plan: requirements, how to tell they are met, and steps with
the files they change. Derrick doesn't trust it. It checks every link, the order of the steps and
each file against the project, all without a model, so the same plan always gets the same answer,
and it lists every problem at once so the model can fix them together. Derrick rates each step's
risk itself, from what the step does (deleting files, touching secrets, build or deployment files,
uncommitted changes, many files). The model's own estimate can raise that rating but never lower it.
Secrets are removed from a plan before it is kept. A plan may be kept as a draft before anyone
approves it, and a draft nobody approves expires exactly seven days after it was made. Approving a
plan never grants any permission: every step still goes through the permission manager.

## 064: Derrick looks at a project without running anything in it
To plan, the model needs to know what a project is, but must never be shown the whole of it.
Derrick lists the files, reads a few manifests, and gives the model a summary of at most 6,000
characters. It stops at 20,000 files or after 10 seconds. A repository's own Git settings can make
Git run programs, so Git runs only in the sandbox, read-only, with those settings turned off. With
no sandbox, Git isn't run at all. A project inside a repository that starts in a folder above it
can't use Git either, because the sandbox shows only the project. Plans are then told that
uncommitted changes aren't known, rather than that there is no repository. Test commands found in
manifests are only reported, never run. Files that may hold secrets are listed but never read, and
anything taken from the project's files is quoted, with control codes shown and secrets removed.

## 065: A planning task proposes a plan and changes nothing
A task's purpose is chat or plan, and it defaults to chat, so commands from older interfaces still
mean the same and their schema version stays 1. A planning task may only read the project and
propose a plan: the permission manager refuses every other tool, whatever the config allows, so a
mistaken config can't let planning change files or run commands. Reading a sensitive file still
asks. A plan can only be proposed by calling `submit_plan`, because a tool call has a schema every
provider understands; Derrick doesn't parse plans out of text. The schema is written out without
references, which some providers don't follow. Proposing needs `plan.propose`, allowed by default
because saving a draft changes nothing and grants nothing; the config can deny it. Each plan is
checked against a fresh look at the project, not the one the model saw. A model gets three tries a
task, so a model that keeps failing can't loop. Plans are kept as whole documents in a `plans`
table (database version 3); steps get a table of their own when Derrick runs them. A draft that
expires is marked `expired` the next time plans are read, and plans are never deleted. The store
can approve or reject a plan, but no tool can, so only the user decides. `inspect_repository` is
offered to chat tasks too, since it only reads, as the other reading tools do.

## 066: Plans are made and decided on from the terminal
`derrick plan` runs a planning task and shows the plan as Derrick kept it, not the model's account
of it, since only the kept plan was checked. `--revise` continues the plan's own session, so the
model sees its earlier plan and the answers, and a plan now replaces the draft from the same
session rather than the same task. The old version stays as `superseded`, and a failed revision
leaves the draft as it was. Warnings about the project are kept with the plan, so they can be shown
later. `derrick approve` and `derrick reject` use only the database: nothing that could act is
started. The plan store still decides what may be approved, so `--yes` skips only the question,
and without a terminal `--yes` is required. Plan IDs can be shortened, but only to a start that
matches one plan. Reading a file that may hold secrets is asked about in a terminal, and refused
without one, as in `derrick run`.

## 067: Carrying out a plan, a step at a time, with the user deciding after each
An approved plan is carried out one step at a time, each as a task of its own that can change only
the files the step names. Approval still allows nothing, so each change needs permission as
before. Calls that would change other files are refused by the permission manager, through a
permission no config can give, like reading secrets is asked about. A command could change
anything, so what it changed is found from its checkpoint afterwards. Changes outside the step
are kept, not undone, because undoing could destroy the user's work too, and the user has to look
at them before anything else runs. For that, nothing that couldn't be undone may run while
carrying out a plan. A model's own account of a step only goes to the user; the next step is told
what the plan says and what Derrick recorded, so that what one step read can't instruct the next.
Three failed attempts at a step are allowed, counting only attempts the model failed, not
refusals, interruptions or outages, which would otherwise use up the attempts for reasons that
aren't the step's. Steps are kept in a `plan_steps` table (database version 4), and changed only
if nothing else changed them first. A lock file stops two processes carrying out one plan. The
project is checked before each step against the plan's Git baseline, allowing for the plan's own
changes. This is the engine only; the command comes next.

## 068: Plans are carried out from the terminal, and a step is undone as a whole
`derrick plans run` carries out a plan interactively, asking before each step and after it, and
needs a terminal, because each change still needs permission and only the user decides about a
step. An approved plan is only started once the user agrees to carry out its first step, because
starting it can't be taken back. Leaving it is always safe: running it again picks up where it
was, starting with any step waiting for a decision, and never moves on by itself after finding a
step interrupted.

Undoing works on a whole step, and only on the newest one: the step waiting for the user's
decision. Confirmed steps are final, so undoing never reaches under a later step. Everything every
attempt changed is combined into one change per file, back to how the step found it, which keeps
what earlier steps did. Undoing only some of a step without saying so would leave the project in
a state nobody chose, so if any of the step's checkpoints expired, or a file it changed isn't in
them, nothing is undone. Every file is looked at first, and again after the user chooses; if
anything differs, nothing is undone. Files that changed since, and any changed by an interrupted
operation, which can't be told apart from someone else's edit, are left alone unless the user
chooses and confirms otherwise. If any are left, the step records that it was only partly undone,
and which files. Each attempt's session is kept in a new table (database version 5), so that none
of a step's changes are lost to undo. While a plan is being carried out, chat's `/undo` refuses a
change one of its steps made, since undoing it alone would leave the step's record wrong and
skipping it would undo something older underneath. Undo is reached from `runs` through an
interface, so `runs` still can't restore files by itself.

## 069: Dependencies are enforced, a plan step's checkpoints are kept, and plans don't fail
A step runs only once every step it depends on is done. Steps already run in dependency order, so
the only way one could run without what it builds on is if that was skipped: then it is refused,
and the user can skip it too or stop, never carry it out. Nothing is marked for the user, so they
see each skipped dependency in turn and decide.

The checkpoints of a plan's steps don't count towards the 50 kept per workspace while the plan is
in progress, so a chat in the same project can't make a step impossible to undo. They are found
through the plan's attempts, which `checkpoints` asks about through a function rather than
importing plans. If that can't be answered, nothing expires, since keeping too much is safe and
losing a checkpoint isn't. Once the plan ends, its steps' checkpoints expire as usual.

Undoing only the files a step doesn't name is recorded in the step's own field, so it isn't
mistaken for undoing the whole step. `failed` is no longer a plan status: nothing ever set it,
because a step that fails waits for the user. A stored plan with that status would be reported as
damaged and left out, like any other unreadable plan, and kept.

## 070: After an unusable answer, the model is told what was wrong, in Derrick's words
Trying again with the same request tends to get the same mistake. So the retry ends with a note
saying what was wrong and how a tool call should look. The note is Derrick's own text: the
provider's message is untrusted and could say anything, so it is shown to the user but never sent
to the model. The note is sent with that request only and never saved, because the answer it is
about wasn't saved either, and it would otherwise make the user's next message look ignored.

The router tells the runtime before each wait, which sends `ModelCallWaiting`, so a rate limit
doesn't look like Derrick has stopped. `ModelCallFailed` now says what kind of failure it was, so
an interface doesn't call a request that was too long an unusable answer.

## Open questions

- **Ollama's `truncate` and `shift` options** should make prompts that are too long fail instead
  of being cut. They appear in its source code but not its documentation, so need a live test.
- **Name availability.** Alibaba has an older container tool called Derrick, which also uses a
  `derrick` command. On PyPI, `derrick` is taken by an unrelated project; `derrick-cli` and
  `derrick-engine` were free on 2026-12-12, and are the names to publish under.
