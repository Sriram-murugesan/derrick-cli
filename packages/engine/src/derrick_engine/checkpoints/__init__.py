"""Saves files before they are changed, so that the user can undo it."""

from derrick_engine.checkpoints.checkpoints import Checkpoints, identify_file
from derrick_engine.checkpoints.contents import DamagedError
from derrick_engine.checkpoints.records import (
    Change,
    ChangeStatus,
    Checkpoint,
    CheckpointError,
    CheckpointStatus,
)
from derrick_engine.checkpoints.undoing import (
    Combined,
    StepUndoPlan,
    UndoAction,
    UndoError,
    UndoFile,
    UndoPlan,
    UndoResult,
)

__all__ = [
    "Change",
    "ChangeStatus",
    "Checkpoint",
    "CheckpointError",
    "CheckpointStatus",
    "Checkpoints",
    "Combined",
    "DamagedError",
    "StepUndoPlan",
    "UndoAction",
    "UndoError",
    "UndoFile",
    "UndoPlan",
    "UndoResult",
    "identify_file",
]
