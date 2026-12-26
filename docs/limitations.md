# Known limitations

What Derrick can't do yet, or can't do reliably. [Security](security.md) explains the security
limitations in more detail.

## Safety

- **Commands can delete or damage anything in the project.** Derrick doesn't try to tell safe
  commands from dangerous ones, because that can't be done reliably. It asks about each one instead.
- **Undo only covers the project's files.** It can't undo what a command did to a database, a
  server, a package registry, or anything else outside the project.
- **Undo can't tell who changed a file while a command ran.** Changes you or another program make
  then count as the command's.
- **Models can be manipulated** by instructions in files, comments or command output. Permissions,
  the sandbox and undo still apply, but a manipulated model may ask for harmful actions that look
  reasonable.
- **Not every secret is recognized.** One that looks like ordinary text, short tokens, and about one
  in five random-looking ones reach the model and are saved.
- **Files that run later**, such as build scripts and tests, can be changed by a command, and run
  outside the sandbox when you run them.

## Platforms

- **Linux only**, including Windows through WSL2. Not macOS or native Windows.
- **ARM64 hasn't been tested** on a real system yet.
- **No sandbox, no commands.** Without a working bubblewrap, Derrick can't run commands, search or
  use Git.

## Working with models

- **Results depend on the model.** Small models may misuse tools, stop early, or claim to have done
  things they haven't. Check what Derrick did, not just what it says.
- **Long conversations are shortened.** When a conversation gets too long for the model, older parts
  are summarized, and details can be lost.
- **One model per conversation at a time**, chosen by you. Derrick doesn't choose or switch models
  by itself.
- **Commands have no network**, so Derrick can't install packages or fetch anything itself.
- **Commands are stopped after two minutes**, so long builds and test suites may not finish.

## Other

- **Text appears unchanged as the model writes it**, so a secret the model repeats could be shown on
  screen, though it is removed before it is saved.
- **The database is checked for damage only when it is upgraded.** Damage elsewhere is found, and
  reported, when that part is used.
- **A busy database is waited for 5 seconds**, then Derrick says another process is using it.
- **No editor or browser integration, MCP servers or plugins** yet. See the
  [roadmap](../ROADMAP.md).
- **The Python interface of `derrick-engine` isn't stable**, and may change in any release.
