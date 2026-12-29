"""What each customer is billed, for all its tenants together: a monthly base that includes some sources, and a price for each one over that.

  * The figures are each customer's own (control.billing_plans), and a super admin may change any of them at any
    time; a customer without its own has the defaults below. A change counts for the whole of the current month.
  * A source is a system they connected, however many tables come from it: a database, an API, Google Sheets,
    Excel online, or the files they upload (api.billed_systems). One
    that two of the customer's tenants connect to counts once; its dev and prod databases are two.
  * A month costs what its busiest moment had connected (control.billing_months). A month that's over keeps
    the count and the prices it had.
  * To stop, one of the customer's own power users (in every one of its tenants) cancels on the page. It ends after the notice period, and until
    then they can take it back. Then its tenants are paused, with their data kept.

Nothing here takes a payment or sends an invoice: it says what to put on one. Your own organization isn't billed.
"""

from __future__ import annotations

import datetime as dt
import html
from typing import Any

BASE_CENTS, INCLUDED, EXTRA_CENTS, NOTICE_DAYS = 2500_00, 3, 100_00, 30
DEFAULTS = {"base_cents": BASE_CENTS, "included": INCLUDED, "extra_cents": EXTRA_CENTS, "notice_days": NOTICE_DAYS}


def today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def month_of(day: dt.date) -> str:
    return f"{day:%Y-%m}"


def total_cents(plan: dict[str, Any], sources: int) -> int:
    return plan["base_cents"] + max(0, sources - plan["included"]) * plan["extra_cents"]


def money(cents: int) -> str:
    return f"${cents // 100:,}" + (f".{cents % 100:02}" if cents % 100 else "")


def plan_said(plan: dict[str, Any]) -> str:
    """The plan in a sentence."""
    n, d = plan["included"], plan["notice_days"]
    return (f"{money(plan['base_cents'])} a month with {n} source{'' if n == 1 else 's'} included, {money(plan['extra_cents'])} a month "
            f"for each one more, and {d} day{'' if d == 1 else 's'} notice to cancel")


def month_shown(row: dict[str, Any]) -> dict[str, Any]:
    """A month as the pages show it, in dollars."""
    return {"month": row["month"], "sources": row["sources"], "included": row["included"], "over": max(0, row["sources"] - row["included"]),
            "base": row["base_cents"] / 100, "extra": row["extra_cents"] / 100, "total": total_cents(row, row["sources"]) / 100}


def shown(plan: dict[str, Any], months: list[dict[str, Any]]) -> dict[str, Any]:
    """A customer's billing as the pages show it: the plan, each month so far (newest first), and a cancellation."""
    return {"base": plan["base_cents"] / 100, "included": plan["included"], "extra": plan["extra_cents"] / 100, "notice_days": plan["notice_days"],
            "said": plan_said(plan), "months": [month_shown(m) for m in months],
            "cancelled": {"at": plan["cancelled_at"], "by": plan["cancelled_by"], "last_day": plan["last_day"]} if plan["last_day"] else None}


def cancel_email(name: str, who: str, last_day: dt.date | None) -> tuple[str, str, str]:
    """(subject, text, html) for the super admins, when a customer cancels or takes it back."""
    said = f"{who} cancelled {name}'s eyetable account. Its last day is {last_day:%B} {last_day.day}, {last_day.year}." if last_day \
        else f"{who} took back the cancellation of {name}'s eyetable account. It carries on as before."
    return f"{name} {'cancelled' if last_day else 'is staying'}", said, f"<p>{html.escape(said)}</p>"
