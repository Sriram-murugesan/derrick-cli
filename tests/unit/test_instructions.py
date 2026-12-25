import os
from pathlib import Path

import pytest
from derrick_engine.contracts import TaskPurpose
from derrick_engine.instructions import (
    InstructionError,
    load_system_message,
    read_workspace_instructions,
)


@pytest.fixture
def user(tmp_path: Path) -> Path:
    path = tmp_path / "user"
    path.mkdir()
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def load(user: Path, workspace: Path | None = None) -> str:
    return load_system_message(
        workspace, is_approved=lambda text: True, user_directory=user
    ).content


def test_core_instructions_need_no_files(user: Path) -> None:
    assert load(user).startswith("You are Derrick")


def test_missing_directory_is_fine(tmp_path: Path) -> None:
    assert load(tmp_path / "nope").startswith("You are Derrick")


def test_order_of_priority(user: Path, workspace: Path) -> None:
    (user / "instructions.md").write_text("from the user\n")
    (workspace / "DERRICK.md").write_text("from the workspace\n")
    content = load(user, workspace)
    assert (
        content.index("You are Derrick")
        < content.index("from the user")
        < content.index("from the workspace")
    )


def test_blank_file_adds_nothing(user: Path) -> None:
    (user / "instructions.md").write_text("  \n")
    assert load(user) == load(user / "nope")


def test_workspace_file_cannot_link_outside(user: Path, workspace: Path, tmp_path: Path) -> None:
    (tmp_path / "id_rsa").write_text("PRIVATE KEY")
    (workspace / "DERRICK.md").symlink_to(tmp_path / "id_rsa")
    with pytest.raises(InstructionError, match="outside"):
        read_workspace_instructions(workspace)
    assert "PRIVATE KEY" not in load(user, workspace)


def test_unapproved_instructions_are_left_out(user: Path, workspace: Path) -> None:
    (workspace / "DERRICK.md").write_text("version 2")
    for approved, included in (("version 1", False), ("version 2", True)):
        message = load_system_message(workspace, is_approved=approved.__eq__, user_directory=user)
        assert ("version 2" in message.content) is included
    assert "version 2" not in load_system_message(workspace, user_directory=user).content


def test_workspace_itself_can_be_a_link(user: Path, workspace: Path, tmp_path: Path) -> None:
    (workspace / "DERRICK.md").write_text("hello")
    link = tmp_path / "link"
    link.symlink_to(workspace)
    assert "hello" in load(user, link)


def test_huge_file_is_rejected(user: Path) -> None:
    (user / "instructions.md").write_text("x" * (64 * 1024 + 1))
    with pytest.raises(InstructionError, match="larger"):
        load(user)


def test_binary_file_is_rejected(user: Path) -> None:
    (user / "instructions.md").write_bytes(b"\xff\xfe")
    with pytest.raises(InstructionError, match="UTF-8"):
        load(user)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_unreadable_file_is_an_error(user: Path) -> None:
    (user / "instructions.md").write_text("x")
    (user / "instructions.md").chmod(0)
    with pytest.raises(InstructionError, match="PermissionError"):
        load(user)


def test_memories(user: Path) -> None:
    content = load_system_message(user_directory=user, memories=["use tabs", "be nice"]).content
    assert content.endswith("asked you to remember\n\n- use tabs\n- be nice")


def test_planning_says_approving_changes_nothing(user: Path) -> None:
    """Otherwise a model tells the user approving applies the changes, next to Derrick saying
    it doesn't."""
    text = load_system_message(
        None, is_approved=lambda text: True, user_directory=user, purpose=TaskPurpose.PLAN
    ).content
    assert "Approving a plan changes nothing and runs nothing" in text
    assert "Never say that approving it will apply the changes" in text
