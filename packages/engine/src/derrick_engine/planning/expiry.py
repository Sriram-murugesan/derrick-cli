"""When unapproved drafts expire."""

from datetime import datetime, timedelta

from derrick_engine.contracts import Plan, PlanStatus

DRAFT_LIFETIME = timedelta(days=7)


def expires_at(plan: Plan) -> datetime | None:
    """When a draft expires, or None if the plan isn't a draft."""
    return plan.created_at + DRAFT_LIFETIME if plan.status is PlanStatus.DRAFT else None


def is_expired(plan: Plan, now: datetime) -> bool:
    """Whether a draft has expired at `now`, which must include a time zone.

    Depends only on its arguments, never the clock, so the answer can be tested exactly.
    """
    if now.tzinfo is None:
        raise ValueError("now must include a time zone")
    deadline = expires_at(plan)
    return deadline is not None and now >= deadline
