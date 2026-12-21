# Troubleshooting

Start with:

```bash
derrick doctor
```

It checks your settings, the database, the sandbox, and your model, and says how to fix what's
wrong.

## Installing

**`derrick: command not found`.** uv installs commands in `~/.local/bin`, which may not be in your
`PATH`. Run `uv tool update-shell`, then open a new terminal.

**"Derrick needs Linux".** Derrick doesn't run on macOS, or directly on Windows. On Windows, use
WSL2: see [platforms](platforms.md).

## The sandbox

**"Derrick can't run commands, because bubblewrap isn't installed".** Install it, for example with
`sudo apt install bubblewrap`. Until then Derrick can read and change files, but can't run commands,
search, or use Git.

**"Derrick can't run commands, because your system blocks bubblewrap".** Usually Ubuntu's
restriction on user namespaces. See [platforms](platforms.md#linux) for how to allow bubblewrap.
Inside a container, the container may need to allow user namespaces too.
Until then `derrick plans run` refuses to carry out plans, saying the sandbox can't be used.

**"Memory limits are weaker, because systemd can't be used".** A warning, not an error. Commands
still run in the sandbox, but their memory is limited for each process rather than in total.

**A command can't find a program**, such as `node` or `cargo`. Commands only see system programs,
well-known development tools, and the project's own `.venv`. Add the directory that holds the
program to the config:

```yaml
sandbox:
  programs:
    - ~/.local/opt/node/bin
```

**A command fails because it needs the network**, such as `npm install`. Commands have no network.
Run that one yourself.

**`git` fails inside a command.** Commands can't see `.git`, so that secrets in its history stay
hidden. Derrick uses its own `git` tool to look at history. If you accept the risk,
`sandbox.share_git: true` in the config gives commands `.git` back.

## API keys and providers

**"Keys can't be saved, because this computer has no keychain that Derrick can use".** Common on
servers and in WSL2. Give the key in an environment variable instead, such as `GROQ_API_KEY`: see
[installation](installation.md#api-keys). Derrick never falls back to saving keys in a file.

**"this needs a terminal, so the key isn't shown or saved in history".** `derrick auth login` reads
the key without showing it, so it must be run in a terminal, not with the key piped in. In scripts,
use an environment variable.

**"API key in a plain-text file (run: derrick auth migrate)".** An older version saved the key in
`~/.config/derrick/.env`. `derrick auth migrate` moves it to your keychain. Until then, Derrick
mentions it once a day, and `derrick doctor` always does.

**A provider error.** Derrick says what kind it is and what to do. See
[providers](providers.md#when-a-provider-fails). To check every provider at once: `derrick providers
test`.

**"No model has been chosen".** Run `derrick setup`, or `derrick models use PROVIDER/MODEL`.

**"It isn't known to support tools".** Derrick needs a model that can call tools. Choose another,
or, if you know the model does, say so in the config: see
[providers](providers.md#other-openai-compatible-providers).

## The database

Derrick keeps conversations and its audit log in `~/.local/share/derrick/derrick.db`. It never
deletes or replaces this file to recover from a problem.

**"... is busy: another Derrick may be using it".** Another Derrick process is writing to it. Wait a
moment and try again.

**"... can't be written, because the disk is full".** Free some space. Nothing already saved is
lost.

**"... can't be opened for writing. Check its permissions".** The file or its directory isn't
writable by you, often after running Derrick with `sudo`. Fix the owner, for example `sudo chown -R
"$USER" ~/.local/share/derrick`.

**"... is damaged, so Derrick can't use it".** The file was left as it is. To start afresh while
keeping it, rename it as the message says (`mv ... derrick.db.damaged`); Derrick then makes a new
one. Tools such as `sqlite3`'s `.recover` command may get your conversations back from the old file.

**"... is from a newer version of Derrick".** You went back to an older version. Upgrade Derrick
again. When a version upgraded the database, it left a copy of the old one next to it, such as
`derrick.db.1.backup`.

**"... needs upgrading, but couldn't be copied first".** Derrick copies the database before
upgrading it, and won't upgrade without the copy. Usually the disk is full.

## Undo

**"There is nothing to undo".** Undo covers files changed by Derrick in this project. It can't undo
anything else, such as what a command did to a database or a server.

**Undo says a file was changed since.** You, or another program, changed it after Derrick did. Undo
leaves your version unless you say otherwise.

**Derrick says a command can't be undone.** The project is too big to save first (over 500 MB or
50,000 files by default), or has a file that can't be copied. You can raise the limits:

```yaml
checkpoints:
  max_megabytes: 2000
  max_files: 200000
```

## Still stuck?

Search the [issues](https://github.com/Sriram-murugesan/derrick-cli/issues), or open one with what
you ran, what happened, and the output of `derrick doctor` and `derrick --version`. Check that it
contains no API keys or private code. For a security problem, see [SECURITY.md](../SECURITY.md)
instead.
