"""Create a season of SABC tournaments: 12 events, their tournaments and lake polls.

Each month gets one ``sabc_tournament`` event, its tournament record and a
``tournament_location`` poll linked to both, built with the same helpers the
admin "create event" form uses.

Tournament dates follow the club's rules (they reproduce 2026 exactly):

* the 4th Sunday of the month by default;
* Easter moves back one week;
* May moves back one week only when its 4th Sunday falls on Memorial Day
  weekend;
* November is the 3rd Sunday (ahead of Thanksgiving);
* December is the 1st Sunday (ahead of Christmas).

``--override MONTH=YYYY-MM-DD`` replaces any month's computed date.

Each poll opens 4 weeks before its tournament and closes 1 week before, at
midnight club time, giving members 3 weeks to vote.

Dry run by default: it prints exactly what it would create. Pass ``--commit``
to write. Everything is created in ONE transaction. Months that already have
an SABC tournament are skipped, so re-running is safe.

Run in production (from /opt/sabc on the droplet):

    docker compose -f docker-compose.prod.yml exec web \\
        python -m scripts.create_season --year 2027 --created-by-email you@example.com

    # then, if the output looks right:
    docker compose -f docker-compose.prod.yml exec web \\
        python -m scripts.create_season --year 2027 --created-by-email you@example.com --commit
"""

import argparse
import calendar
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Sequence

from sqlalchemy import extract
from sqlalchemy.orm import Session

from core.db_schema import Event, Tournament, get_session
from core.helpers.members import find_admin_id
from core.helpers.timezone import make_aware
from routes.admin.events.create_db_ops import (
    create_event_record,
    create_poll_options,
    create_tournament_poll,
    create_tournament_record,
)
from routes.admin.events.param_builders import prepare_event_params

POLL_OPENS_DAYS_BEFORE = 28
POLL_CLOSES_DAYS_BEFORE = 7
ENTRY_FEE = 50.00
FISH_LIMIT = 5

SUNDAY = calendar.SUNDAY
MONDAY = calendar.MONDAY


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The ``n``-th (1-based) ``weekday`` of a month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def memorial_day(year: int) -> date:
    """Last Monday in May."""
    last = date(year, 5, 31)
    return last - timedelta(days=(last.weekday() - MONDAY) % 7)


def easter(year: int) -> date:
    """Western (Gregorian) Easter Sunday, Anonymous Gregorian algorithm."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    return date(year, month, day + 1)


def tournament_date(year: int, month: int) -> tuple[date, str]:
    """Return the tournament date for a month and why it isn't the 4th Sunday, if it isn't."""
    if month == 11:
        return nth_weekday(year, 11, SUNDAY, 3), "3rd Sunday, ahead of Thanksgiving"
    if month == 12:
        return nth_weekday(year, 12, SUNDAY, 1), "1st Sunday, ahead of Christmas"

    fourth = nth_weekday(year, month, SUNDAY, 4)
    if fourth == easter(year):
        return fourth - timedelta(days=7), "moved back a week: 4th Sunday is Easter"
    if month == 5 and fourth == memorial_day(year) - timedelta(days=1):
        return fourth - timedelta(days=7), "moved back a week: 4th Sunday is Memorial Day weekend"
    return fourth, ""


@dataclass
class PlannedTournament:
    month: int
    date: date
    name: str
    note: str
    poll_starts_at: datetime
    poll_closes_at: datetime
    existing: Optional[str] = None  # set when the month already has a tournament
    conflict: Optional[str] = None  # set when another event already holds the date


def plan_season(
    session: Session, year: int, overrides: Optional[Dict[int, date]] = None
) -> List[PlannedTournament]:
    """Work out every tournament to create, without writing anything."""
    overrides = overrides or {}
    planned = []
    for month in range(1, 13):
        if month in overrides:
            when, note = overrides[month], "date set by --override"
        else:
            when, note = tournament_date(year, month)
        midnight = make_aware(datetime(when.year, when.month, when.day))

        existing = (
            session.query(Event)
            .filter(
                Event.event_type == "sabc_tournament",
                Event.year == year,
                extract("month", Event.date) == month,
            )
            .first()
        )
        clash = None
        if existing is None:
            other = session.query(Event).filter(Event.date == when).first()
            if other is not None:
                clash = f"{other.name} ({other.event_type}) is already on {when}"

        planned.append(
            PlannedTournament(
                month=month,
                date=when,
                name=f"{calendar.month_name[month]} {year} Tournament",
                note=note,
                poll_starts_at=midnight - timedelta(days=POLL_OPENS_DAYS_BEFORE),
                poll_closes_at=midnight - timedelta(days=POLL_CLOSES_DAYS_BEFORE),
                existing=f"{existing.name} on {existing.date}" if existing else None,
                conflict=clash,
            )
        )
    return planned


def create_season(
    session: Session, planned: Sequence[PlannedTournament], created_by: Optional[int]
) -> List[int]:
    """Add events, tournaments and linked polls to ``session``. Caller commits.

    Returns the created poll ids.
    """
    poll_ids = []
    for plan in planned:
        if plan.existing or plan.conflict:
            continue
        event_params, tournament_params = prepare_event_params(
            date=plan.date.isoformat(),
            name=plan.name,
            event_type="sabc_tournament",
            description="",
            start_time="",
            weigh_in_time="",
            lake_name="",
            ramp_name="",
            entry_fee=ENTRY_FEE,
            fish_limit=FISH_LIMIT,
            aoy_points="false",  # team format, no AOY since 2026
        )
        event_id = create_event_record(event_params, session=session)
        create_tournament_record(event_id, tournament_params, session=session)
        poll_id = create_tournament_poll(
            event_id,
            plan.name,
            "",
            datetime(plan.date.year, plan.date.month, plan.date.day),
            created_by,
            session=session,
            starts_at=plan.poll_starts_at,
            closes_at=plan.poll_closes_at,
        )
        create_poll_options(poll_id, session=session)
        session.flush()
        tournament = session.query(Tournament).filter(Tournament.event_id == event_id).one()
        tournament.poll_id = poll_id
        poll_ids.append(poll_id)
    return poll_ids


def print_plan(planned: Sequence[PlannedTournament]) -> None:
    fmt = "%a %b %-d %-I:%M %p"
    for plan in planned:
        if plan.existing:
            status = f"SKIP (already have {plan.existing})"
        elif plan.conflict:
            status = f"CONFLICT ({plan.conflict})"
        else:
            status = "CREATE"
        note = f"  [{plan.note}]" if plan.note else ""
        print(f"{plan.date:%a %b %d %Y}  {plan.name:<26} {status}{note}")
        if not plan.existing and not plan.conflict:
            print(
                f"    poll opens {plan.poll_starts_at.strftime(fmt)}, "
                f"closes {plan.poll_closes_at.strftime(fmt)}"
            )


def parse_override(value: str) -> tuple[int, date]:
    try:
        month_raw, date_raw = value.split("=", 1)
        return int(month_raw), date.fromisoformat(date_raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected MONTH=YYYY-MM-DD, got {value!r}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--year", type=int, required=True, help="Season year, e.g. 2027.")
    parser.add_argument(
        "--override",
        type=parse_override,
        action="append",
        default=[],
        metavar="MONTH=YYYY-MM-DD",
        help="Use this date for a month instead of the computed one. Repeatable.",
    )
    parser.add_argument("--created-by-email", help="Admin account to record as the polls' creator.")
    parser.add_argument("--commit", action="store_true", help="Actually create everything.")
    args = parser.parse_args(argv)

    overrides: Dict[int, date] = {}
    for month, when in args.override:
        if (when.year, when.month) != (args.year, month):
            print(f"ERROR: override {month}={when} is not in month {month} of {args.year}")
            return 1
        overrides[month] = when

    with get_session() as session:
        created_by = None
        if args.created_by_email:
            created_by = find_admin_id(session, args.created_by_email)
            if created_by is None:
                print(f"No admin account with email {args.created_by_email}", file=sys.stderr)
                return 1

        planned = plan_season(session, args.year, overrides)
        print_plan(planned)

        conflicts = [p for p in planned if p.conflict]
        if conflicts:
            print(
                "\nERROR: some dates are already taken. Fix them in /admin/events or "
                "pass --override for those months. Nothing was written.",
                file=sys.stderr,
            )
            return 1

        if not args.commit:
            print("\nDry run: nothing was written. Re-run with --commit to create these.")
            return 0

        poll_ids = create_season(session, planned, created_by)
        session.commit()
        print(f"\nCreated {len(poll_ids)} tournament(s) with polls: poll ids {poll_ids}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
