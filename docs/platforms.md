# Platforms

| Platform | Status |
|---|---|
| Linux, x86-64 | Supported. Tested on Ubuntu 24.04 |
| Linux, ARM64 | Expected to work, not yet tested |
| Windows, through WSL2 | Supported. Tested on Ubuntu 24.04 with WSL 3.0 |
| Windows, directly | Not supported yet. `derrick` stops and says to use WSL2 |
| macOS | Not supported yet. `derrick` stops and says so |

Python 3.12, 3.13 and 3.14 are tested.

## Why Linux

Derrick runs commands in a sandbox made with **bubblewrap**, which uses features of the Linux
kernel. Other systems need a different sandbox, built and tested separately. Windows also lacks the
system calls that Derrick uses to keep file tools and undo inside the project when a link points
elsewhere.

Rather than run with weaker protection than it claims, Derrick stops with an explanation on other
systems, before doing anything else.

## Linux

You need [bubblewrap](https://github.com/containers/bubblewrap). `derrick doctor` checks that it
really works, not just that it is installed: some systems block what it needs.

**Ubuntu 24.04 and later** can stop programs from using user namespaces, which bubblewrap needs. If
`derrick doctor` says your system blocks bubblewrap, allow it with an AppArmor profile:

```bash
sudo tee /etc/apparmor.d/bwrap <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,

  include if exists <local/bwrap>
}
EOF
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

This lets bubblewrap, and only bubblewrap, create user namespaces, as it could before Ubuntu
restricted them.

**Without systemd** (in some containers, for example), Derrick can't limit a whole command's memory,
so it limits each of the command's processes instead. `derrick doctor` warns about this.

## Windows, through WSL2

[Install WSL2](https://learn.microsoft.com/windows/wsl/install) with a recent Ubuntu, then follow
the [Linux installation](installation.md) inside it.

- Keep your projects inside Linux, such as in `~/projects`, not under `/mnt/c`. Files there are much
  faster, and behave as Derrick expects. Under `/mnt/c`, Windows ignores Linux file permissions by
  default, so undo can't notice or restore a change to them, and some commands behave differently.
- WSL2 usually has no keychain, so give API keys in environment variables: see
  [installation](installation.md#api-keys).

WSL1 doesn't run bubblewrap, so Derrick can't run commands there.

## Later

Native Windows is planned after 1.0. macOS isn't scheduled yet. Each needs its own sandbox, and
tests that its protection is as strong. See the [roadmap](../ROADMAP.md).
