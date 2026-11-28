"""Create the December officer election polls described in Bylaws Article III.

Article III.A lists the officer positions, III.B says "All positions will be
nominated and confirmed by member vote via the club website in December of
each year", and III.C says "Officer terms are 1 (one) year". This script
creates one generic poll per position, with every eligible member as an option.

Eligible candidates are members (``member`` flag set) whose dues are paid
through the end of the current membership year (Article II.A: dues are
"renewable each January"), excluding the seed admin account. Members who
joined in October and whose dues already cover next year (Article II.B) are
included, since their dues run past Dec 31.

Dry run by default: it prints exactly what it would create. Pass ``--commit``
to write. All polls are created in ONE transaction, so a failure never leaves
a half-built election. Positions that already have an election poll with the
same title are skipped, so re-running is safe.

Run in production (from /opt/sabc on the droplet):

    docker compose -f docker-compose.prod.yml exec web \\
        python -m scripts.create_officer_election_polls --created-by-email you@example.com

    # then, if the output looks right:
    docker compose -f docker-compose.prod.yml exec web \\
        python -m scripts.create_officer_election_polls --created-by-email you@example.com --commit
"""

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import List, Optional, Sequence

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.db_schema import Angler, Poll, PollOption, get_session
from core.helpers.members import SEED_ADMIN_EMAIL
from core.helpers.timezone import make_aware

#: Bylaws Article III.A, in the order the bylaws list them.
OFFICER_POSITIONS: Sequence[str] = (
    "President/Secretary",
    "Treasurer",
    "Weighmaster",
    "Assistant Weighmaster",
)

DEFAULT_DURATION_DAYS = 14


@dataclass
class PlannedPoll:
    position: str
    title: str
    description: str
    starts_at: datetime
    closes_at: datetime
    candidates: List[str] = field(default_factory=list)
    already_exists: bool = False


def poll_title(position: str, term_year: int) -> str:
    return f"{term_year} Officer Election: {position}"


def poll_description(position: str, term_year: int) -> str:
    return (
        f"Vote for the member you want to serve as {position} for the "
        f"{term_year} membership year. Per Bylaws Article III, all officer "
        "positions are nominated and confirmed by member vote via the club "
        "website in December of each year. Officer terms are 1 (one) year."
    )


def eligible_candidates(session: Session, membership_year: int) -> List[str]:
    """Names of members whose dues are paid through Dec 31 of ``membership_year``.

    Raises:
        ValueError: if two eligible members share a name, since poll options
            are plain text and voters could not tell them apart.
    """
    rows = (
        session.query(Angler.name)
        .filter(
            Angler.member.is_(True),
            Angler.dues_paid_through.isnot(None),
            Angler.dues_paid_through >= date(membership_year, 12, 31),
            Angler.email.is_(None) | Angler.email.notilike(SEED_ADMIN_EMAIL),
        )
        .order_by(func.lower(Angler.name))
        .all()
    )
    names = [name.strip() for (name,) in rows if name and name.strip()]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ValueError(
            "These eligible members share a name, so voters couldn't tell them "
            f"apart on the ballot: {', '.join(duplicates)}. Make the names "
            "distinct in /admin/users first."
        )
    return names


def plan_polls(
    session: Session,
    membership_year: int,
    starts_on: date,
    duration_days: int = DEFAULT_DURATION_DAYS,
) -> List[PlannedPoll]:
    """Work out every poll to create, without writing anything."""
    term_year = membership_year + 1
    starts_at = make_aware(datetime(starts_on.year, starts_on.month, starts_on.day))
    closes_at = starts_at + timedelta(days=duration_days)
    candidates = eligible_candidates(session, membership_year)

    planned = []
    for position in OFFICER_POSITIONS:
        title = poll_title(position, term_year)
        exists = session.query(Poll.id).filter(Poll.title == title).first() is not None
        planned.append(
            PlannedPoll(
                position=position,
                title=title,
                description=poll_description(position, term_year),
                starts_at=starts_at,
                closes_at=closes_at,
                candidates=list(candidates),
                already_exists=exists,
            )
        )
    return planned


def create_polls(
    session: Session, planned: Sequence[PlannedPoll], created_by: Optional[int]
) -> List[int]:
    """Add the planned polls and options to ``session``. Caller commits."""
    created_ids = []
    for plan in planned:
        if plan.already_exists:
            continue
        poll = Poll(
            title=plan.title,
            description=plan.description,
            poll_type="generic",
            created_by=created_by,
            starts_at=plan.starts_at,
            closes_at=plan.closes_at,
            multiple_votes=False,
        )
        session.add(poll)
        session.flush()
        for order, name in enumerate(plan.candidates):
            session.add(
                PollOption(
                    poll_id=poll.id,
                    option_text=name,
                    option_data=json.dumps({}),
                    display_order=order,
                )
            )
        created_ids.append(poll.id)
    return created_ids


def print_plan(planned: Sequence[PlannedPoll]) -> None:
    fmt = "%a %b %-d %Y %-I:%M %p %Z"
    for plan in planned:
        status = "SKIP (already exists)" if plan.already_exists else "CREATE"
        print(f"\n[{status}] {plan.title}")
        print(f"  Opens:  {plan.starts_at.strftime(fmt)}")
        print(f"  Closes: {plan.closes_at.strftime(fmt)}")
        print(f"  Description: {plan.description}")
        print(f"  Candidates ({len(plan.candidates)}):")
        for name in plan.candidates:
            print(f"    - {name}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    today = date.today()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--year",
        type=int,
        default=today.year,
        help="Current membership year; candidates need dues through Dec 31 of it, "
        "and polls are titled for the following year's term (default: this year).",
    )
    parser.add_argument(
        "--start",
        type=date.fromisoformat,
        default=None,
        help="Opening date, YYYY-MM-DD, at midnight club time (default: Dec 1 of --year).",
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DURATION_DAYS)
    parser.add_argument("--created-by-email", help="Admin account to record as the polls' creator.")
    parser.add_argument("--commit", action="store_true", help="Actually create the polls.")
    args = parser.parse_args(argv)

    starts_on = args.start or date(args.year, 12, 1)

    with get_session() as session:
        created_by = None
        if args.created_by_email:
            admin = (
                session.query(Angler)
                .filter(func.lower(Angler.email) == args.created_by_email.lower())
                .first()
            )
            if not admin or not admin.is_admin:
                print(f"No admin account with email {args.created_by_email}", file=sys.stderr)
                return 1
            created_by = admin.id

        try:
            planned = plan_polls(session, args.year, starts_on, args.days)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1

        if not planned[0].candidates:
            print(
                f"ERROR: no members have dues paid through Dec 31 {args.year}.",
                file=sys.stderr,
            )
            return 1

        print_plan(planned)

        if not args.commit:
            print("\nDry run: nothing was written. Re-run with --commit to create these polls.")
            return 0

        created = create_polls(session, planned, created_by)
        session.commit()
        print(f"\nCreated {len(created)} poll(s): ids {created}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
