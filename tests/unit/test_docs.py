"""The documentation matches Derrick: links work, and commands and settings exist."""

import re
import shlex
from pathlib import Path
from typing import Any

import pytest
import yaml
from derrick_cli.chat import COMMANDS
from derrick_cli.main import app
from derrick_engine.config import Config
from typer.main import get_command

ROOT = Path(__file__).parents[2]
DOCUMENTS = sorted(
    [
        *ROOT.glob("*.md"),
        *(ROOT / "docs").glob("*.md"),
        *(ROOT / "packages").glob("*/README.md"),
        ROOT / "benchmarks" / "README.md",
    ]
)
GUIDES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]

_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_FENCE = re.compile(r"^```(\w*)\n(.*?)^```", re.MULTILINE | re.DOTALL)
_SPAN = re.compile(r"`([^`\n]+)`")
_HEADING = re.compile(r"^#+ (.+)$", re.MULTILINE)
_COMMAND = re.compile(r"(?<![\w/.-])derrick(?= |$)(.*)$", re.MULTILINE)


def _names(paths: list[Path]) -> list[str]:
    return [str(path.relative_to(ROOT)) for path in paths]


def _anchors(document: Path) -> set[str]:
    """The anchors GitHub makes for a document's headings."""
    text = _FENCE.sub("", document.read_text(encoding="utf-8"))
    return {
        re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        for heading in _HEADING.findall(text)
    }


def _code(document: Path) -> list[str]:
    """Code in a document: fenced blocks and spans."""
    text = document.read_text(encoding="utf-8")
    blocks = [code for _, code in _FENCE.findall(text)]
    return blocks + _SPAN.findall(_FENCE.sub("", text))


@pytest.mark.parametrize("document", DOCUMENTS, ids=_names(DOCUMENTS))
def test_links_work(document: Path) -> None:
    text = _FENCE.sub("", document.read_text(encoding="utf-8"))
    for link in _LINK.findall(text):
        if link.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, anchor = link.partition("#")
        target = (document.parent / path).resolve() if path else document
        assert target.exists(), f"{link} in {document.name}"
        if anchor and target.suffix == ".md":
            assert anchor in _anchors(target), f"{link} in {document.name}"


def _check_command(words: list[str], line: str) -> None:
    command: Any = get_command(app)
    arguments = False
    value = False  # the word is an option's value
    for word in words:
        if value:
            value = False
        elif word.startswith("-"):
            options = {name: p for p in command.params for name in p.opts} | {"--help": None}
            name = word.split("=")[0]
            assert name in options, f"{word} in: derrick{line}"
            parameter = options[name]
            value = parameter is not None and not parameter.is_flag and "=" not in word
        elif hasattr(command, "commands") and not arguments and word.islower():
            found = command.commands.get(word)
            assert found is not None, f"{word} in: derrick{line}"
            command = found
        else:
            arguments = True  # an argument; what follows can't be a command


@pytest.mark.parametrize("document", GUIDES, ids=_names(GUIDES))
def test_commands_exist(document: Path) -> None:
    for code in _code(document):
        for line in _COMMAND.findall(code):
            text = re.split(r"\s(?:#|&&|\||;)", line)[0]
            words = shlex.split(text.replace("...", ""))
            _check_command(words, line)


@pytest.mark.parametrize("document", GUIDES, ids=_names(GUIDES))
def test_chat_commands_exist(document: Path) -> None:
    for code in _code(document):
        if found := re.match(r"(/[a-z]+)(?:\s|$)", code):
            assert found[1] in COMMANDS, f"{found[1]} in {document.name}"


@pytest.mark.parametrize("document", GUIDES, ids=_names(GUIDES))
def test_settings_are_valid(document: Path) -> None:
    text = document.read_text(encoding="utf-8")
    for language, code in _FENCE.findall(text):
        if language == "yaml":
            Config.model_validate(yaml.safe_load(code))


def test_example_settings_are_valid() -> None:
    Config.model_validate(yaml.safe_load((ROOT / "config.example.yaml").read_text()))


def test_every_guide_is_linked_from_the_readme() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for guide in (ROOT / "docs").glob("*.md"):
        assert f"(docs/{guide.name})" in readme, guide.name


@pytest.mark.parametrize("document", ["README.md", "docs/installation.md"])
def test_installing_bubblewrap_mentions_ubuntus_block(document: str) -> None:
    # Installed but blocked, bubblewrap can't run commands or Git, so plans can't be carried out.
    text = (ROOT / document).read_text(encoding="utf-8")
    install = text.index("apt install bubblewrap")
    after = text[install : install + 600]
    assert "AppArmor" in after
    assert "platforms.md#linux" in after


def test_conduct_reports_have_a_private_contact() -> None:
    """The placeholder had to be replaced before 1.0.0."""
    text = (ROOT / "CODE_OF_CONDUCT.md").read_text()
    assert "to be decided" not in text
    assert "/security/advisories/new" in text
