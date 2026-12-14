"""Understanding a project by looking at it: read-only, and without asking a model."""

from derrick_engine.repository.analysis import Analysis, analyze, manifests_to_read
from derrick_engine.repository.gather import Clock, InspectionLimits, inspect
from derrick_engine.repository.summary import SUMMARY_CHARS, summarize
from derrick_engine.repository.text import quoted, untrusted

__all__ = [
    "SUMMARY_CHARS",
    "Analysis",
    "Clock",
    "InspectionLimits",
    "analyze",
    "inspect",
    "manifests_to_read",
    "quoted",
    "summarize",
    "untrusted",
]
