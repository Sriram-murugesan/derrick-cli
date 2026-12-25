# Installing Derrick

## What you need

- **Linux**, or **Windows with WSL2**. Derrick doesn't run on macOS or directly on Windows yet:
  see [platforms](platforms.md).
- **Python 3.12 or later.** uv can provide it, so you don't need to install it yourself.
- **[uv](https://docs.astral.sh/uv/)**, to install Derrick. [pipx](https://pipx.pypa.io/) works too.
- **[bubblewrap](https://github.com/containers/bubblewrap)**, so that Derrick can run commands in a
  sandbox. Without it Derrick still works, but can't run commands, search files or use Git.
- **A keychain**, such as GNOME Keyring or KWallet, to keep API keys. Most desktop Linux systems
  have one. Without it, you give keys in environment variables instead: see [API keys](#api-keys).
- An account with a model provider, such as OpenRouter or Groq, or [Ollama](https://ollama.com) on
  your own machine. See [providers](providers.md).

## Install

1. Install bubblewrap:

   | System | Command |
   |---|---|
   | Ubuntu, Debian, and WSL2 with either | `sudo apt install bubblewrap` |
   | Fedora | `sudo dnf install bubblewrap` |
   | Arch | `sudo pacman -S bubblewrap` |

   On Ubuntu 24.04 and later, AppArmor blocks bubblewrap until you allow it: if `derrick doctor`
   says so, add the profile shown in [platforms](platforms.md#linux).

2. Install uv, if you don't have it, as its
   [documentation](https://docs.astral.sh/uv/getting-started/installation/) describes.

3. Install Derrick:

   ```bash
   uv tool install derrick-cli
   ```

   This installs the `derrick` command. If your shell can't find it, run `uv tool update-shell` and
   open a new terminal. With pipx instead: `pipx install derrick-cli`.

4. Choose a provider and model, and save your API key:

   ```bash
   derrick setup
   ```

5. Check that everything works:

   ```bash
   derrick doctor
   ```

   Each line says what works, or what is wrong and how to fix it. See
   [troubleshooting](troubleshooting.md) if something is wrong.

Then go to a project's folder and run `derrick`.

## API keys

`derrick setup` and `derrick auth login PROVIDER` check a key with the provider, then save it in
your keychain. Derrick never saves a key in a file.

If there is no keychain, as on most servers and in WSL2, Derrick says so. Give each key in an
environment variable instead, such as `GROQ_API_KEY` or `OPENROUTER_API_KEY`. An environment
variable also takes priority over the keychain, which is useful for scripts and CI.

If you put `export GROQ_API_KEY=...` in a shell startup file such as `~/.bashrc`, the key is kept
there as plain text, which any program you run can read. A password manager's command-line tool can
supply it instead.

`derrick auth status` shows where each key comes from, never the key itself.

## Upgrade

```bash
uv tool upgrade derrick-cli
```

Your settings, conversations and API keys are kept. When a new version changes the database, Derrick
first saves a copy of it next to the original, named like `derrick.db.1.backup`.

## Uninstall

```bash
uv tool uninstall derrick-cli
```

This leaves your data. To remove that as well:

| What | Where | How to remove it |
|---|---|---|
| API keys | your keychain | `derrick auth logout PROVIDER` for each, before uninstalling |
| Settings | `~/.config/derrick/` | delete the directory |
| Conversations, audit log, checkpoints | `~/.local/share/derrick/` | delete the directory |
| What Derrick remembers about a project | `~/.local/share/derrick/derrick.db` | as above |
| A project's instructions | `DERRICK.md` in the project | yours to keep or delete |

If `XDG_CONFIG_HOME` or `XDG_DATA_HOME` is set, Derrick uses those directories instead.

## From source

To work on Derrick itself, see [CONTRIBUTING.md](../CONTRIBUTING.md). To run your own copy:

```bash
git clone https://github.com/Sriram-murugesan/derrick-cli.git
cd derrick-cli
uv tool install --editable packages/cli
```
