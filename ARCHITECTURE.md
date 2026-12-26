# Architecture

Every module here exists. Of the interfaces, only the CLI exists.
The rest is the design that later milestones implement; [ROADMAP.md](ROADMAP.md) says when.

## Overview

Derrick is a Python library with thin clients.

```text
CLI ───────────────────────────┐
                               ├─► runtime ─► model router ─► provider adapters
Extension ─► native host ──────┘      │
                                      └─► execution ─► permissions ─► tool ─► sandbox
```

The CLI and native host each run the engine inside their own process. There is no
background service. They share state through one SQLite database.

Interfaces send **commands** to the runtime and receive **events** from it. That is their
only way to run tasks:

| Direction | Types |
|---|---|
| Interface → runtime | `StartTask`, `CancelTask`, `ResolvePermission` |
| Runtime → interface | `TaskStarted`, `TextDelta`, `ToolCallRequested`, `PermissionRequested`, … |

## Modules

Each is a package in `derrick_engine`.

| Module | Responsible for | Not responsible for |
|---|---|---|
| `contracts` | Types shared by everything | Behavior |
| `config` | User settings; API keys from the environment or keychain | Workspace settings |
| `runtime` | Agent loop, task lifecycle, limits, cancellation | Running tools directly |
| `providers` | Model router and adapters; normalization, retries | Deciding what to ask |
| `instructions` | Loading and ranking trusted instructions | Untrusted content |
| `context` | Choosing what fits in the model's window | Saving anything |
| `sessions` | Saved conversation history | Long-lived facts |
| `memory` | Long-lived facts about a workspace | Conversation history |
| `tools` | Registry: which tools exist | Running them |
| `permissions` | Deciding whether a call is allowed, asking if needed | Enforcing the decision |
| `execution` | The only path that runs tools; enforces permissions and timeouts; undoing | Deciding policy |
| `checkpoints` | Saving files before they change | Deciding when, or putting them back |
| `sandbox` | Confining files and commands to the workspace | Deciding what may run |
| `storage` | The database and audit log | What the data means |
| `host` | Putting the engine together for an interface | Anything else |
| `events` | Delivering events to interfaces | Event types, which are contracts |
| `planning` | Checking a proposed plan, rating each step's risk, when a draft expires | Running plans, or asking a model |
| `repository` | Looking at a project: its files, Git state, languages, manifests and tests | Changing it, or running what it finds |
| `plans` | Keeping plans: drafts, newer versions, expiry, the user's decision, how each step and attempt went | Checking or running them |
| `runs` | Carrying out an approved plan, a step at a time, recording what each step changed, and undoing a step when the user asks | Running tools, restoring files itself, or deciding about permissions or steps |

### Dependency rules

1. `contracts` imports only Pydantic, the standard library and itself.
2. A module imports another through its package (`derrick_engine.tools`), never its internals
   (`derrick_engine.tools.registry`).
3. No cycles between modules.
4. Only `providers` imports model libraries such as `openai`.
5. Only `instructions` creates a `SystemMessage`, so untrusted text can't end up in one.
6. Only `execution` creates a `ToolContext`, so nothing else can run a tool.
7. Interfaces start the engine with `host.open_engine`, and never import `execution`, `permissions`,
   `providers` or `tools`.
8. `planning` and `plans` never import `execution`, `host`, `permissions`, `providers`, `runtime` or
   `tools`: they only check and keep plans, and can't run anything.
9. `repository` imports only `contracts` and `sandbox`. It runs Git only in the sandbox, read-only,
   and never runs it without one.
10. `runs` imports only `checkpoints`, `contracts`, `plans`, `repository`, `runtime`, `sandbox` and
    `storage`. It starts tasks with `StartTask` and follows their events, as an interface does, so
    it can't run a tool or decide a permission itself. It undoes a step only through the
    `Restorer` it is given, which only the user's choice reaches.

`tests/unit/test_architecture.py` enforces these. Also, the engine never prints: in the
native host, stdout carries the protocol. Ruff enforces that.

## How a task runs

1. An interface sends `StartTask`. The host process checks it and creates an `AgentTask`,
   setting the origin itself.
2. The runtime builds the context and calls the model through the router.
3. If the model answers without calling a tool, the task completes.
4. Otherwise, for each tool call, `execution`:
   1. finds the tool and checks the arguments against its schema;
   2. asks `permissions`. If the answer is "ask", it emits `PermissionRequested` and waits
      for `ResolvePermission`;
   3. saves the files the tool could change;
   4. runs the tool with a timeout, sandboxed if it executes code;
   5. returns an `ExecutionResult`, whatever happened.
5. Results go back to the model and the loop continues, until the task finishes, reaches
   its limit or is cancelled.

Task states:

```text
pending ─► running ◄─► waiting_for_permission
              │
              ├─► completed
              ├─► failed
              └─► cancelled
```

Any unfinished task can also fail or be cancelled.

### Planning tasks

A task's `purpose` is `chat` unless an interface asks for `plan`. A planning task needs a workspace.
It gets the planning instructions, and may only look: every tool that needs anything but
`filesystem.read`, `filesystem.sensitive` or `plan.propose` is refused, whatever the config says.

1. The model calls `inspect_repository`, which returns a bounded summary of the project. Text from
   the project is quoted as data.
2. It reads what it needs and proposes a plan with `submit_plan`, the only way to propose one. A
   model that can't call tools can't plan. A plan written as text isn't kept: if the model answers
   in text without having called `submit_plan`, the runtime tells it so once, and it tries again.
3. `submit_plan` looks at the project again, then checks the plan against what it finds, without a
   model. If there are problems, nothing is saved and the model is told all of them. After three
   such plans in a task, no more are accepted.
4. Otherwise Derrick rates the risk itself and saves the plan as a draft, replacing the draft
   from the same session, which becomes `superseded`. Revising a plan is a new planning task in the
   plan's session, so the model sees the conversation, and each version is kept. Saving is one transaction and isn't interrupted by
   cancelling, so a plan is saved whole or not at all.

Only the user can approve or reject a plan, through `engine.plans`; no tool does it. Approving
grants no permission. `derrick approve` and `derrick reject` open only the database, so they start
no model, tool or runtime. The store decides whether a plan may be approved; `--yes` only skips
asking to confirm. A draft nobody approves becomes `expired` after seven days. It stays stored,
like every plan: nothing deletes plans.

### Carrying out a plan

`engine.runs` carries out an approved plan one step at a time, in the order the plan was checked
in. `derrick plans run ID` does it from a terminal, asking before each step and after it.

1. Before each step, Derrick looks at the project again. If its latest commit has changed, or a
   file the plan changes was changed by something other than the plan's own steps, it refuses.
   Without Git, it can only warn.
2. Each step is a task with the purpose `execute`, in a session of its own. It is asked to carry
   out only that step, and given the approved plan's text for it, never what an earlier step's
   model said. It gets `instructions/executing.md`.
3. It may change only the files the step names. A call that would change another file needs
   `plan.out_of_scope`, which is always refused. Every other change needs permission exactly as
   usual: approving the plan allowed nothing. Nothing that couldn't be undone is allowed, and
   neither are `remember` and `submit_plan`.
4. The model reports with `finish_step`, the only tool that needs `plan.report`. That records
   what it said; it decides nothing.
5. When the task ends, Derrick works out from the checkpoints what the step changed. Files it
   changed that the step doesn't name, which only a command can do, are kept and listed, and
   nothing else happens until the user keeps or undoes them.
6. The user decides: the step is done, isn't done, retry, skip, or stop. Stopping undoes nothing.
   When every step is done or skipped, the plan is `completed`. A plan never ends by itself: only
   the user ends one early, and it is then `cancelled`.

Steps run in the plan's checked order, so every step a step depends on has finished before it. A
step runs only if all of those are `done`. If one was skipped, what it builds on isn't there, so
the step is refused and the user can only skip it too or stop; skipping it refuses the steps that
depend on it in turn.

A step can fail `MAX_STEP_FAILURES` (3) times, then only be skipped or the plan stopped. Only
attempts where the model had its chance count: it said the step failed, stopped without saying,
ran out of turns or time, or the user said it wasn't done. A refusal, the user stopping it, or a
failure of Derrick or the provider doesn't count. A step left running when Derrick stopped is
recorded as interrupted, with what it changed, the next time the plan is opened, and is never
taken to be done, even if the model had said so. Only one process at a time can carry out a plan,
and every change to a step is refused if something else changed it first.

Every attempt at a step is recorded with its session (`plan_attempts`), in the same transaction
that starts it, so that everything the step changed can be found again from the checkpoints.
While the plan is in progress, those checkpoints don't count towards the number kept, so a busy
chat can't make a step impossible to undo. `checkpoints` asks through a `keep` function that the
host builds from `runs`, so it still doesn't import plans; if that can't be answered, nothing
expires. Once the plan ends, they expire as usual.

### Undoing a step

The user can undo the step waiting for their decision, never one they confirmed. Undo is a user
action, not a tool: it goes through `execution.Undo`, so it is refused outside the terminal or if
the config denies writing files, and it is in the audit log before anything changes. `runs`
reaches it through its own `Restorer` interface, so it still doesn't import `execution`.

1. Every checkpoint from every attempt at the step is combined into one change per file: from how
   the file was before the step first touched it, which is how earlier steps left it, to how the
   step last left it. Paths already undone are left out. The user can also undo only the files the
   step doesn't name.
2. If any of those checkpoints has expired, or a file the step is recorded as changing isn't in
   them, nothing is undone or offered.
3. Every file is looked at before anything changes. A file is marked as changed since if it isn't
   as the step left it, if something else changed it between two of the step's operations, or if
   an operation that changed it was interrupted, since then what it holds isn't known to be the
   step's. Those are left alone unless the user chooses, and confirms, to lose what changed them.
4. After the user chooses, everything is looked at again. If anything differs from what they were
   shown, nothing is undone. Each file is checked once more just before it is changed.
5. The audit log records the plan, step, attempt sessions, files, what had changed since, what was
   interrupted, and the user's choice, before any file changes. What was put back is marked in its
   checkpoints, so it is never undone twice.
6. The step records whether it was undone `completely` or `partly`, and which files were left:
   in `undone` for the whole step, or `outside_undone` for only the files it doesn't name. A
   step being checked becomes `blocked`; a failed or blocked one stays as it was. Its failures
   don't change: the user can retry or skip it.

While a plan is being carried out, chat's `/undo` refuses a change one of its steps made, and says
to use `derrick plans run`. Skipping it would undo something older underneath it instead.

### Running out of road

| What happens | Result |
|---|---|
| The model's output is empty or unusable | Tried again, up to twice in a row, telling the model what was wrong |
| A tool fails or is denied | The model is told, and carries on |
| Tool calls were cut off by the output limit | Not run. The model is told to take smaller steps |
| The last allowed model call asks for tools | Not run, because the model would never see the results |
| Answer too long, blocked by the provider, or a limit reached | The task fails |
| Cancelled | The current model or tool call is stopped |
| A bug in a tool or Derrick | The task fails. Details go to the log, not to the interface |

Every task ends with exactly one `TaskCompleted`, `TaskFailed` or `TaskCancelled`.

### Sessions

Tasks in a session share a conversation, and run one at a time. Conversations are saved in the
database after each step, so being killed loses at most one. They can include file contents, so only
the user can read the database. Each belongs to one kind of interface, so a conversation that a web
page influenced can't continue in the terminal.

If a model call fails after tools have run, their results are already saved, and continuing the
conversation carries on from them. A prompt that got no answer isn't saved, and isn't shown to the
model again, since it may be why the task failed. Version 0.1 did save such prompts. They are kept,
so that positions in memory match those in the database, but aren't shown to the model either. A
retried model call never runs a tool again: tools only run once a complete response has arrived.

### The database

`~/.local/share/derrick/derrick.db`, readable only by the user. Its version is SQLite's `user_version`.
Opening it:

1. refuses a database from a newer Derrick, without changing it;
2. for an older one, checks it isn't damaged, copies it to `derrick.db.N.backup` (N being its version),
   then upgrades it in one transaction, which is also what keeps two processes from upgrading at once.
   If anything fails, or Derrick is killed, the database is as it was.

Derrick never deletes, replaces or repairs the database. If it is damaged, busy for more than five
seconds, on a full disk or can't be written, Derrick says which, and how to keep it while starting
afresh. Python's `sqlite3` commits changes to tables at once, outside any transaction, so upgrades use
a connection of their own that doesn't.

### Long conversations

Before each call, `context` estimates whether the conversation fits the model's window, leaving room
for an answer. If it doesn't:

1. no tool result may take more than a quarter of the space;
2. results older than the last two steps are left out, as the model can ask again;
3. if that isn't enough, the model itself summarizes the older messages, which the summary replaces.

Only what the model sees changes. What is saved is always complete. Nobody but the provider knows how
many tokens a text is, so the estimate is corrected each time a provider reports it, and if a provider
says a request was too long, Derrick tries again with less.

A summary is sent as the model's own words, not the user's, because it may repeat text from files. It
isn't saved, so continuing a long conversation later makes a new one.

## Instructions

The system message combines these, with earlier ones taking priority:

1. Derrick's own, in `instructions/core.md`.
2. The user's, in `~/.config/derrick/instructions.md`.
3. What the user asked Derrick to remember about the workspace. A model can suggest a memory, but the
   user must approve each one's exact text.
4. The workspace's, in `DERRICK.md`, if the user has approved its exact text.

A planning task also gets `instructions/planning.md`, and a task carrying out a step
`instructions/executing.md`, right after Derrick's own. Agent-specific
instructions will be added when there is more than one kind of agent.

## Tools

| Tool | Permission | By default |
|---|---|---|
| `list_files`, `find_files`, `read_file` | `filesystem.read` | Allowed, in the workspace. Reading a [sensitive file](#secrets) always asks |
| `search_files`, `git` | `filesystem.read` | Allowed. Only exist if the sandbox works |
| `edit_file`, `write_file` | `filesystem.write` | Asks, showing the difference |
| `run_command` | `process.execute`, `filesystem.destroy` | Asks. Only exists if the sandbox works |
| `remember` | `memory.write` | Always asks, whatever the config says |
| `inspect_repository` | `filesystem.read` | Allowed. Uses Git only if the sandbox works |
| `submit_plan` | `plan.propose` | Allowed, only in planning tasks. Saves a draft and changes no file |
| `finish_step` | `plan.report` | Allowed, only in tasks carrying out a step. Says how it went, and decides nothing |

`search_files` and `git` run programs without asking, so they get a stricter sandbox in which even the
workspace is read-only. A repository's own Git settings can make Git run anything.

For each call, `execution` checks the arguments, gets a decision from `permissions`, records it in
the audit log, saves any files that could change, and only then runs the tool. If it can't be recorded,
or the files can't be saved, it doesn't run.

### How permission is decided

1. Browser tasks can never use files or commands, and tasks without a workspace have none to use.
   Planning tasks can only read and propose a plan, and only planning tasks can propose one. A task
   carrying out a step can change only the files the step names, can't do what couldn't be undone,
   and is the only kind that can report on a step. Config can't change this.
2. The user's config says allow, ask or deny. If a tool needs several permissions, the strictest
   rule wins.
3. "Allow for session" covers the same tool with the same permissions, with any arguments. If the tool
   needs `filesystem.destroy`, it covers only exactly the same arguments.
4. A refused call isn't asked about again during the task. After three refusals, nor is anything
   else from that tool.
5. A call that couldn't be undone also needs `filesystem.irreversible`. That is always asked about,
   whatever the config or earlier answers say. `derrick run`, which can't ask, refuses.
6. Reading or editing a [sensitive file](#secrets) also needs `filesystem.sensitive`, which is always
   asked about too. `derrick run` refuses.

`derrick run --yes` covers tools that change files, but none that run commands. Those must be named, with
`--allow run_command`.

### Checkpoints and undo

A checkpoint is made before each call that could change files:

| Call | What is saved | What changed |
|---|---|---|
| `edit_file`, `write_file` | That file, and which of its directories didn't exist | Compared afterwards |
| `run_command` | The whole workspace | Compared afterwards |

Derrick doesn't try to tell which commands are dangerous. `rm` can be spelled in endless ways, or hidden
in a script, so every command is treated as if it could delete everything. Most take little time to save,
because files that look unchanged since last time (by size, times and inode) aren't read again.

If a workspace is over the limits in `checkpoints` in the config, or has files that can't be read or
copied, a command there couldn't be undone, so needs `filesystem.irreversible`.

**Storage.** Which files, whether they existed, and what became of them are in the database, with the ID
of the operation's audit log entry. Their contents are in `~/.local/share/derrick/checkpoints`, named by
hash, and only the user can read them. They aren't in the database, because they can be large and
because the audit log shouldn't hold them. The newest 50 checkpoints of each workspace are kept, besides those of plan steps that may still be
undone.
Contents no longer needed are removed after a day.

**Undoing** is done by `execution`, when an interface asks. It isn't a tool, so a model can't. It:

1. finds the workspace's latest checkpoint that would change something, from any conversation. One
   that changed only caches (`__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`), as running
   the tests does, is passed over, so that undoing after "fix it and run the tests" undoes the fix;
2. compares each file with how the operation left it. Any difference is a conflict;
3. shows the user, who decides. Conflicts are left alone unless the user agrees to lose the later change;
4. records the decision in the audit log. If that fails, it stops;
5. checks each file again, then changes it. Files are replaced in one step, from a copy whose hash has
   been checked, so a failure leaves the original. It carries on after failures, and reports them.
   Undoing again tries those again.

It never follows links, so can't reach outside the workspace. It never touches `.git`, `DERRICK.md` or
files that hold secrets, which are never copied either. Nor are sensitive files when a command runs,
since commands see them as empty, unless the config lets commands see them.

**Several Derrick processes** in one workspace take turns: each operation, and each undo, holds a lock
on the workspace (a file lock in the checkpoints directory). Otherwise one's changes could be taken for
another's command's, and undone with it. Waiting can be cancelled, and if the lock can't be made the
operation doesn't run.

If Derrick is killed during an operation, it can't tell that operation's changes from anyone else's.
Undoing then treats all of them as conflicts.

What undoing does **not** do:

- Make commands safe. It can't undo anything but changes to files in the workspace.
- Tell who changed a file. A file the user, or any program but Derrick, edits while a command runs
  counts as changed by the command.
- Put back owners, modification times or extended attributes. Permissions are put back.
- Undo `.git`, or files that hold secrets, if a command moved the directory they are in.
- Hide secrets that Derrick doesn't recognize. Checkpoints copy those, like any file.

### Audit log

`~/.local/share/derrick/derrick.db` records each call's arguments, decision and result, but not its
output. Arguments can include file contents, so only the user can read the file.
`derrick audit` shows it, each call summarized in a line.

## Calling models

`create_router(config, api_keys)` builds a `ModelRouter`, the only way the engine calls models.
The router:

1. finds the provider;
2. checks that the model supports tools or structured output, if the request needs them, so
   that unsupported requests are never sent;
3. streams the response, retrying temporary failures until the first item arrives. Each wait is
   logged, and the runtime sends `ModelCallWaiting` so the interface can say why nothing happens.

| Provider | API | Where capabilities come from |
|---|---|---|
| Ollama | Native | Ollama reports them per model |
| OpenRouter | OpenAI-style | Its model list |
| Groq | OpenAI-style | Context size from its model list. Tools assumed, as its docs say all models support them. Structured output must be enabled in config |
| Any other | OpenAI-style | Config only |

Config can correct any of these for a model. Adapters turn every failure into a
`ProviderError`. Models' reasoning text is ignored for now.

| Kind | From | Retried |
|---|---|---|
| Authentication | 401, 403, no key | No |
| Quota used up | 402, or 429 whose message mentions a daily limit, or quota, credits or billing outside a link, but no limit per minute or second | No |
| Rate limited | Other 429s | Yes. If `Retry-After` or the message's "try again in…" says how long, for the longer of the two, at least 1s, if that's within `max_delay_seconds`. Those waits don't use up attempts: one call may wait up to `max_rate_limit_wait_seconds` for them in all. Otherwise waiting longer each time |
| Model not found | 404 or 400 whose message says the model doesn't exist | No |
| Context too long | 413, a 429 "Request too large" (one request over a limit per minute), or a message saying so | The runtime shortens the conversation |
| Timeout, unavailable | 408, 5xx, connection failures including TLS | Yes |
| Invalid request or response | Other 4xx, unreadable responses, and a "Request too large" for a limit on output per minute, which says to choose another model | Responses: by the runtime |
| Model mistake | Groq's `tool_use_failed` or `json_validate_failed`, also when OpenRouter passes them on as a 400, inside `metadata.raw` or only in Groq's message (`failed_generation`, "could not be parsed") | By the runtime, telling the model what was wrong |

`TaskFailed` carries the kind, so interfaces can say what to do about it.

## Contracts

In `derrick_engine.contracts`. Unknown fields are rejected, and objects are immutable.

| Contract | Purpose | Key decisions |
|---|---|---|
| `ModelProvider` | Adapter interface | Async and streaming. Adapters never retry |
| `ModelCapabilities` | What a model supports | Per model. Unsupported unless claimed |
| `ModelResponse` | A normalized answer | Tool calls are only ever complete |
| `ToolDefinition` | Describes a tool | Permissions must be stated, even if none |
| `ToolCall` | A model's request | Arguments stay raw until parsed, as models emit bad JSON |
| `AgentTask` | A unit of work | Illegal state changes raise an error |
| `AgentEvent` | Progress report | Ordered by `sequence`, not by time |
| `AgentCommand` | Request from an interface | Cannot claim an origin |
| `ToolExecutor` | Runs tools for the runtime | Implemented by `ExecutionManager` |
| `ExecutionResult` | A tool's outcome | Output is always marked untrusted |
| `PlanDraft` | A plan as a model proposes it | Paths must stay inside the project and out of `.git` |
| `Plan` | A checked plan and its status | Illegal status changes raise an error. Approval never grants permissions, and is refused while a question blocks it |
| `TaskPurpose` | Whether a task chats, plans, or carries out a step | Defaults to chat, so older commands mean the same |
| `StepScope` | The step an execute task carries out | Limits what it may change. Only execute tasks have one, and they must |
| `StepRun` | How carrying out a step is going | Every change raises its revision, so two can't overwrite each other. Says whether it was undone completely or partly |
| `StepAttempt` | One attempt at a step, and its session | Recorded with the step's start, in one transaction, so none of what a step changed is lost to undo |
| `RepositoryProfile` | What looking at a project found | Its `facts` are what plans are checked against. Text from the project is cleaned and bounded |

The interface for individual tools is `derrick_engine.tools.Tool`.

### Versioning

Commands and events carry `schema_version`. Because unknown fields are rejected, *any*
change to a serialized field needs a new version. The native host and extension
must agree on a version when they connect. Until Milestone 7 only Python uses these types,
so they can change freely.

Pydantic models are the source of truth. In Milestone 7, TypeScript types are generated from
their JSON Schema.

## Security

### What is trusted

| Source | Trusted? |
|---|---|
| Derrick's built-in instructions, the user's config and prompts | Yes |
| Instruction files in a workspace | Only after the user approves their exact text |
| Model output | No |
| File contents, web pages, tool output, MCP servers | No |
| Messages from the extension | No |

### Threats and defenses

| Threat | Defense |
|---|---|
| **Prompt injection:** content tells the model to do harm | Untrusted content never enters the system message. This does not stop injection, so permissions and the sandbox must hold even if the model is fully compromised. In a live test, `gpt-oss-20b` obeyed an instruction in a file and tried to delete another one |
| **Dangerous commands** | Permission check for each different command, then a checkpoint, then the sandbox. No sandbox, no terminal tools |
| **Web page reaches the terminal** through the extension | The host limits browser tasks to browser-safe tools, whatever the client asks for |
| **Escaping the workspace** by `..` or symlinks | Resolve and check the real path, then open it without following links |
| **Stealing secrets** | See [Secrets](#secrets). The sandbox sees no API keys, and nothing in the home directory but development tools. Keys are only sent over HTTPS or to this machine |
| **Malicious repository** changes a provider's URL to collect keys | Config and keys are never read from the workspace |
| **Sending data out** | No network in the sandbox by default. Network tools need permission |
| **Other extensions** contacting the host | The native host manifest allows only Derrick's extension ID |
| **Runaway tasks** | Iteration limits, timeouts and cancellation. Commands have limited memory, CPU, processes and disk |
| **Disguised requests:** control codes or hidden characters in what a model wants to do | The CLI shows them as visible codes, and says when anything is cut short. What was typed before a question appeared doesn't answer it |
| **Approval fatigue** | Requests show the exact action. "Allow for session" covers only that tool and permission, and only one exact command |

### Sandbox

Bubblewrap on Linux, sharing only the workspace and the system paths needed to run programs. A
command has no network, environment variables or sight of other processes, and everything it starts is
killed when it ends. From the home directory it sees only programs: well-known development tools, and
directories listed in `sandbox.programs`.

**The project's environment.** The model's commands, and only theirs, find the project's `.venv/bin`
first on `PATH`, when neither folder is a link. Scripts Derrick runs to look at the project, such as
Git's, never do: the project could put a fake `git` or `printf` there and change what Derrick sees.

**Git.** Commands can't see `.git`, because its history can hold secrets that were removed long ago,
or never committed at all. Git's own commands therefore don't work in them; the `git` tool does instead.
`sandbox.share_git: true` in the config gives commands `.git` back.

**Limits.** A command may use a quarter of the machine's memory (at most 4 GB), half its CPU, 512
processes and 512 MB of temporary files. It can't write a file over 1 GB, and is stopped if it
leaves less than 1 GB of disk space. `systemd-run` applies the memory and process limits to the
whole command. Without systemd, the memory limit is for each process instead.

The workspace's `DERRICK.md` is read-only, and so is `.git` for the `git` tool. Otherwise a command could add a Git hook, which
would run outside the sandbox the next time the user ran `git`, or give Derrick new instructions.

What it does **not** do:

- Recognize every secret. See [Secrets](#secrets).
- Protect other files that run later, such as build scripts. Review changes before running them.
- Stop a command creating a `.git` where there wasn't any.

### Secrets

`sandbox/secrets.py` decides what is a secret. There are three kinds of protection:

| Kind | Such as | File tools | Commands, search and `git` |
|---|---|---|---|
| **Secret** | `.env`, `id_rsa`, `.ssh/`; any file holding a private key; other names (hard links) for these | Never read or changed | Look empty |
| **Sensitive**: the name suggests secrets, in a settings file | `prod.yaml`, `credentials/`, `db_password`, anything in `.git` | Read only with permission, asked every time | Look empty, unless the config says `filesystem.sensitive: allow`. The `git` tool leaves out their changes |
| **Ordinary** | Everything else | As usual | As usual |

Whatever is read, Derrick removes what looks like a secret before the model, the audit log, a saved
session or an error message sees it:

- the user's own API keys, exactly, wherever they appear;
- well-known kinds of key and token, such as OpenAI, Groq, GitHub, AWS, Google, Slack, Stripe and JSON
  web tokens, and `Bearer` tokens;
- passwords in URLs, and settings named like secrets (`password: x`, `"api_key": "x"`);
- long base64, such as the lines of a private key;
- other random-looking tokens of 24 characters or more. Words, even run together as names in code, are
  left. On 5,000 files of code this caught about 80% of random tokens, and mistook 7 names for one.

A provider's error message also loses the account, organization and project identifiers and email
addresses providers put in them (`org_…`, `org-…`, `proj_…`, `user-…`), which identify the user.

The same applies to what the user types, which is cleaned before it is saved or sent (the terminal
says so), and to the model's answers before they are saved. The file tools refuse to write the
placeholder back into a file, so a removed secret is never lost.

It can't catch everything. What is missed reaches the model and the saved session:

- A secret that looks like ordinary text, under an ordinary name (`login: hunter2`).
- About one in five random tokens, and shorter ones.
- A hard link to a secret file outside the workspace.
- Streamed text as it appears on screen, as a secret could be split between pieces. The model has
  never been shown a recognized one, so could only repeat one it wasn't shown.

If it isn't available, tools that run code stay disabled.

**Platforms.** Derrick needs Linux: bubblewrap, and the system calls that keep file tools and undo inside
the workspace. On Windows it runs inside WSL2. `derrick` checks the platform before loading anything
else, and on macOS or native Windows stops with an explanation rather than running with weaker
protection.

Some Linux systems restrict the user namespaces bubblewrap needs, so `derrick doctor` must test
that it really works, not just that it is installed.

## Risks

### Bottlenecks

- **Context size.** Small local models fill up quickly. Tool output is truncated and marked
  as such, and [old messages are left out](#long-conversations).
- **SQLite writes.** Two processes may write at once. Use WAL mode, a busy timeout and short
  transactions.
- **Event volume.** Streaming can outrun a slow interface. Waiting text is merged into one
  event, and nothing is dropped.

### Circular dependencies

The likeliest are `runtime` ↔ `execution` and `execution` ↔ `permissions`. Both are avoided
by passing dependencies in at startup, and by keeping shared types in `contracts`.

### Interface communication

- Chrome limits a message *from* the native host to 1 MB, so large ones must be split.
- Chrome ends the native host when its connection closes. Tasks are then cancelled, and the
  extension must reconnect cleanly.
- Manifest V3 stops idle service workers, so the extension cannot keep state in memory alone.
- A permission request may never be answered. It must be cancellable.

### Provider compatibility

- Tool calling, structured output and streaming vary by *model*, even within OpenRouter.
- Ollama's OpenAI-compatible API can't set the context size per request, so long prompts may
  be cut silently. Derrick uses Ollama's native API.
- Models emit malformed JSON and invent tool names. The model gets the error and can try again,
  within the iteration limit.
- Retrying is only safe before any text has been shown to the user.

### Testing

- Model output varies. Tests use a scripted fake provider; CI never calls a real one.
- Adapters are tested against recorded responses, plus optional live tests.
- Sandbox tests need real Linux support, and must not silently skip in CI.
- The browser extension needs end-to-end tests in a real browser.
