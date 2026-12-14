"""How to start Git safely.

A repository's own settings can make Git run programs, such as a file system monitor or a pager,
so Git runs only in the sandbox, and with those turned off.
"""

GIT_COMMAND = (
    *("git", "--no-pager", "--no-optional-locks"),
    *("-c", "core.fsmonitor=false", "-c", "core.quotePath=false", "-c", "color.ui=false"),
)
