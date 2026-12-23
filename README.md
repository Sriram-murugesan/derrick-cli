# Derrick

An open-source AI coding agent for your terminal that isn't tied to any one model.

Derrick reads your project, changes files and runs commands to do what you ask, with whichever model
you choose: hosted ones from OpenRouter, Groq or any OpenAI-compatible provider, or local ones
through Ollama. It asks before it changes anything, runs commands in a sandbox, and can undo its
changes.

> **Status:** 1.0.0rc3 is a release candidate for the first release. Please
> [report](https://github.com/Sriram-murugesan/derrick-cli/issues) anything that goes wrong.
> Derrick runs on Linux, and on Windows through WSL2.

## Install

You need Linux or WSL2, [uv](https://docs.astral.sh/uv/), and
[bubblewrap](https://github.com/containers/bubblewrap) (`sudo apt install bubblewrap`).
On Ubuntu 24.04 and later, AppArmor blocks bubblewrap until you allow it: if `derrick doctor`
says so, add the profile shown in [platforms](docs/platforms.md#linux).

```bash
uv tool install derrick-cli
derrick setup    # choose a provider and model, and save your API key
derrick doctor   # check that everything works
```

Then, in a project's folder, run `derrick`. See [installation](docs/installation.md) for details.

## Use

| Command | |
|---|---|
| `derrick` | Start a conversation about the project in this folder |
| `derrick --continue` | Continue this project's latest conversation |
| `derrick --resume ID` | Continue any conversation |
| `derrick run "fix the typo" --yes` | Do one task without asking, for scripts |
| `derrick sessions list` | See saved conversations |
| `derrick plan "add login"` | Get a plan for a change, without changing anything |
| `derrick plans list` | See this project's plans |
| `derrick plans show ID` | See a plan in full, and how carrying it out is going |
| `derrick plan --revise ID "…"` | Answer a plan's questions, or change it |
| `derrick approve ID`, `derrick reject ID` | Decide on a plan. Approving allows nothing by itself |
| `derrick plans run ID` | Carry out an approved plan a step at a time, checking and deciding after each |
| `derrick models list` | See the models you can use |
| `derrick models use PROVIDER/MODEL` | Choose a model |
| `derrick tools list` | See what Derrick can do, and what it asks about first |
| `derrick audit` | See what Derrick did, and who allowed it |
| `derrick auth status` | See where each API key is kept |
| `derrick config show` | See your settings |
| `derrick doctor` | Find out what's wrong |

In a conversation, type `/` to see what else you can do:

| | |
|---|---|
| `/undo` | Undo Derrick's last change to your files |
| `/model` | Change the model |
| `/new` | Start a new conversation |
| `/resume` | Go back to an earlier conversation |
| `/remember` | Remember something about this project, such as `/remember we use tabs` |
| `/memory` | See what Derrick remembers, and remove things |
| `/help` | Show what you can do |
| `/exit` | Leave |

Press Ctrl+C to stop Derrick in the middle of something.

## Safety

Derrick assumes the model can make mistakes, or be manipulated by text it reads.

- It **asks** before changing a file or running a command, and shows exactly what will happen.
- Commands run in a **sandbox**, with no network and no access to your home directory or `.git`.
- **`/undo`** puts back files that Derrick changed. It can't undo anything outside the project's
  files, such as changes to a database or a server.
- Files like `.env` are **never shown** to the model, and secrets it recognizes are removed from
  everything else. It doesn't recognize every secret.
- API keys are kept in your **system keychain**, never in a file.

Read what Derrick asks before you approve it. See [security](docs/security.md) for what Derrick
protects and what it can't, and [limitations](docs/limitations.md).

## Documentation

| | |
|---|---|
| [Installation](docs/installation.md) | Requirements, installing, upgrading and uninstalling |
| [Providers and models](docs/providers.md) | Setting up providers and choosing models |
| [Security](docs/security.md) | What Derrick protects, and what it doesn't |
| [Platforms](docs/platforms.md) | Linux, WSL2, and why not macOS or Windows yet |
| [Troubleshooting](docs/troubleshooting.md) | What error messages mean, and what to do |
| [Limitations](docs/limitations.md) | What Derrick can't do yet |
| [Configuration](config.example.yaml) | Every setting, with an explanation |
| [Benchmarks](benchmarks/README.md) | How well some models do |
| [Changelog](CHANGELOG.md) | What changed in each version |

For contributors: [CONTRIBUTING.md](CONTRIBUTING.md), [TESTING.md](TESTING.md),
[ARCHITECTURE.md](ARCHITECTURE.md), [DECISIONS.md](DECISIONS.md), [ROADMAP.md](ROADMAP.md),
[PRD.md](PRD.md) and [TECH_STACK.md](TECH_STACK.md).

## Contributing and security

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) and the [code of
conduct](CODE_OF_CONDUCT.md). Report vulnerabilities privately, as [SECURITY.md](SECURITY.md)
describes.

## License

[Apache-2.0](LICENSE)
