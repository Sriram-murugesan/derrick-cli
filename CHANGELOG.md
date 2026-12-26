# Changelog

All notable changes to Derrick are listed here. The format follows [Keep a
Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic
Versioning](https://semver.org/). `derrick-cli` and `derrick-engine` are released together, with the
same version.

## 1.0.0 - Unreleased

The first stable release. It is 1.0.0rc4, now marked as stable; the sections below, from 1.0.0rc1
on, list what it contains.

## 1.0.0rc4 - 2026-12-26

The fourth release candidate. It fixes what trying rc3 with free models found: mistakes and limits
that providers report in different ways, plans written as text, and `/undo` after a test run.

### Fixed

- When a model's tool call couldn't be parsed, Groq says so, and Derrick tries again, telling the
  model what was wrong. Through OpenRouter, the same mistake arrives as a plain HTTP 400, which
  Derrick took for a mistake in its own request: the task ended with "Upstream error from Groq:
  Parsing failed". It is now recognised and tried again, as it is from Groq itself.
- `/undo` after a fix and a test run undid the test run instead of the fix. It now passes over a
  change that only filled caches such as `__pycache__` and `.pytest_cache`.
- `derrick plan` gave up with "no plan was kept" when the model wrote its plan as text instead of
  submitting it, as Groq's `gpt-oss-20b` sometimes does. The model is now reminded once to submit
  it.
- A model whose free-tier limit on output per minute is smaller than one answer, such as Qwen on
  Groq, made Derrick wait and retry for about a minute, then say "Wait a little, then try again",
  which could never work. It now stops at once and says to choose another model. A 429 "Request
  too large" for input now shortens the conversation, like a 413.

## 1.0.0rc3 - 2026-12-24

The third release candidate. It fixes what the first runs of plans with real models found: planning
on Groq's free tier, the sandbox being blocked on Ubuntu 24.04 and later, account identifiers in
provider errors, and how plans and commands explain themselves.

### Changed

- Commands find the project's own Python environment, `.venv`, first on `PATH`. Nothing Derrick runs
  itself, such as Git, does.
- A plan step is told where the project is, that commands have no network, and whether the project
  has a `.venv`. If 5 commands in a row fail, the attempt is stopped and counts as failed.
- When a model's answer can't be used, such as a tool call whose arguments aren't valid JSON, the
  model is told what was wrong when Derrick tries again, in Derrick's own words. The provider's
  message is never passed on to it.
- While Derrick waits to try a provider again, it says so: "Waiting 12s for the provider's rate
  limit". Each retry is also logged.
- The notice that API keys are in the old plain-text file is shown once a day, not by every command.
  `derrick doctor` and `derrick setup` always show it.
- The warning before a command is shorter and quieter, as it is shown for every command. While a
  plan is carried out, it points to undoing the step in `derrick plans run`, not chat's `/undo`.
- The model's closing words after making a plan, or a step, are shown as Markdown, cleaned as chat's
  answers are.
- The planning model is told that approving a plan changes and runs nothing, so it doesn't say
  otherwise.

### Fixed

- Planning with Groq's free tier gave up after hitting its limit of tokens per minute 5 times,
  though waiting would have worked. A rate limit that says when it ends no longer uses up attempts:
  Derrick waits for it, up to 5 minutes in all for one call (`retry.max_rate_limit_wait_seconds`).
  It waits for the longer of the provider's `Retry-After` header and its message's "try again
  in…", and at least 1 second.
- Approving a plan that is already approved, or rejecting one already rejected, said "a plan cannot
  go from approved to approved" and failed. It now says it already is, and how to carry it out.
- The planning model was told it had "1 more tries".
- "The model's answer was unusable" now says why. When a conversation was too long for the model,
  it no longer says the answer was unusable.
- After you said a step was done, `derrick plans run` went straight on to the next step, leaving the
  last step shown as "verifying". It now says the step is done and shows the plan's progress first.
- A provider's error message showed the user's account or organization identifier, such as Groq's
  `org_…` in a rate-limit message. Such identifiers, and email addresses, are now removed from what
  is shown and logged, as the API key already was.
- Where the system blocks the sandbox, such as on Ubuntu 24.04 and later without an AppArmor profile
  for bubblewrap, `derrick plans run` said Git couldn't be used. It now says the sandbox can't be
  used, points to `derrick doctor`, and refuses before asking anything. When Git can't be used for
  another reason, such as taking too long, the reason is now given.

### Known limitations

- Plans have been tried with free models from Groq and OpenRouter. Small models may need a few tries
  to propose a plan in the right form.
- Steps are carried out one at a time, never in parallel, by one model.
- Whether a step is done is your decision. Derrick shows what the step changed and what the model
  says, but doesn't run the step's checks itself.
- If a new commit is made in the project while a plan is being carried out, the rest of the plan is
  refused, and a new plan is needed.
- Undoing covers only the project's files. It can't undo anything a step did outside them, though
  commands still run without network access.
- The warning before a command is shown for every command, as Derrick doesn't guess what a command
  does.

## 1.0.0rc2 - 2026-12-21

The second release candidate. It adds plans: Derrick proposes a plan for a change, you approve it,
and Derrick carries it out a step at a time while you decide after each step.

### Added

- Plans: `derrick plan "…"` looks at a project, asks the model for a plan, checks it, rates its
  risk and keeps it as a draft, without changing any file. `derrick plans list` and
  `derrick plans show` show plans, `derrick plan --revise` answers a plan's questions, and
  `derrick approve` and `derrick reject` decide on one. Approving doesn't carry out the plan.
- `derrick plans run` carries out an approved plan a step at a time, each step changing only the
  files it names, with every change still needing permission. After each step you check it and
  decide: done, not done, try again, skip, undo, or stop. Undoing a step puts each file back as the
  step found it, leaves alone files that changed since unless you say otherwise, and says when it
  only partly undid the step. `derrick plans show` shows how it is going. The database is upgraded
  to version 5, after a backup.
- A step that depends on a skipped step is never carried out: `derrick plans run` offers only to
  skip it too, or stop. While a plan is being carried out, what its steps changed stays saved for
  undoing, however many changes are made in chats meanwhile.

### Changed

- While a plan is being carried out, `/undo` in a chat won't undo a change one of its steps made,
  and says to undo the step from `derrick plans run` instead.

### Fixed

- A provider's limit per minute, such as Groq's on its free plan, was taken for credits that are
  used up, so tasks stopped with the wrong advice. Derrick now waits as long as the provider says,
  then carries on. Limits per day are still reported as used up.

### Known limitations

- Plans haven't yet been tried with a real model: they have been tested only against a simulated
  provider. Please report how they work with yours.
- Steps are carried out one at a time, never in parallel, by one model.
- Whether a step is done is your decision. Derrick shows what the step changed and what the model
  says, but doesn't run the step's checks itself.
- If a new commit is made in the project while a plan is being carried out, the rest of the plan is
  refused, and a new plan is needed.
- Undoing covers only the project's files. It can't undo anything a step did outside them, though
  commands still run without network access.

## 1.0.0rc1 - 2026-12-12

The first public release, as a release candidate.

### Added

- **The `derrick` command**: chat about a project in the terminal (`derrick`), or do one task from a
  script (`derrick run`). Conversations are saved, and can be continued with `--continue` or
  `--resume`.
- **Any model that can call tools**, from OpenRouter, Groq, Ollama or any OpenAI-compatible
  provider. Change the model without changing anything else.
- **Tools** to list, find, read, search, edit and write files, look at Git history, and run
  commands.
- **Permissions**: Derrick asks before it changes a file or runs a command, showing exactly what it
  will do. Defaults can be changed in the config. Some things are always asked about.
- **A sandbox for commands**, using bubblewrap: no network, no home directory, no `.git`, and only
  the project can be changed, with limits on memory, CPU, processes and time.
- **Undo**: files are saved before each change or command, and `/undo` puts them back. It asks
  first, and doesn't overwrite your own later changes unless you say so.
- **Secret protection**: files such as `.env` and private keys are never shown to the model, and
  secrets Derrick recognizes are removed from everything it shows or saves.
- **API keys in the system keychain**, checked with the provider first and never written to a file.
  `derrick setup`, `derrick auth` and `derrick providers` manage them.
- **Project memory and instructions**: `/remember` keeps facts about a project, and a `DERRICK.md`
  is used once you have approved its text.
- **Reliability**: clear advice for each kind of provider failure, no retrying of failures that
  can't pass, conversations kept when a provider or the disk fails, and safe upgrades of the
  database, which is copied first and never deleted.
- **`derrick doctor`**, which checks the setup and says how to fix what's wrong.
- An audit log of every action, and whether it was allowed, shown by `derrick audit`.
- Exit codes for scripts: `derrick run` exits with 3 when something the model tried was refused,
  so the task may not be done.

### Platforms

Linux, and Windows through WSL2. Python 3.12 to 3.14. Derrick stops with an explanation on macOS and
native Windows.

### Changed since the development versions

- API keys that development versions kept in `~/.config/derrick/.env` are still read, with a
  warning. `derrick auth migrate` moves them to the keychain.
- `derrick init` is now `derrick setup`. The old name still works.
- The database is upgraded on first use, after a copy is saved next to it.
- A conversation from a development version whose last message got no answer now continues
  correctly. Before, the next message was not saved.
