"""Tests for scripts/create_officer_election_polls.py."""

from datetime import date, timedelta
from typing import Optional

import pytest
from sqlalchemy.orm import Session

from core.db_schema import Angler, Poll, PollOption
from scripts.create_officer_election_polls import (
    OFFICER_POSITIONS,
    create_polls,
    eligible_candidates,
    main,
    plan_polls,
)


def _angler(
    session: Session,
    name: str,
    dues: Optional[date],
    member: bool = True,
    email: Optional[str] = None,
    is_admin: bool = False,
) -> Angler:
    angler = Angler(
        name=name,
        email=email or f"{name.lower().replace(' ', '.')}@example.com",
        member=member,
        is_admin=is_admin,
        dues_paid_through=dues,
    )
    session.add(angler)
    session.commit()
    return angler


@pytest.fixture
def roster(db_session: Session) -> Session:
    _angler(db_session, "Zed Paid", date(2026, 12, 31))
    _angler(db_session, "amy October Joiner", date(2027, 12, 31))  # Article II.B
    _angler(db_session, "Lapsed Member", date(2026, 6, 30))
    _angler(db_session, "No Dues Date", None)
    _angler(db_session, "Former Member", date(2026, 12, 31), member=False)
    _angler(db_session, "SABC Admin", date(2030, 1, 1), email="ADMIN@sabc.com", is_admin=True)
    return db_session


def test_eligible_candidates_requires_dues_through_year_end(roster: Session) -> None:
    assert eligible_candidates(roster, 2026) == ["amy October Joiner", "Zed Paid"]


def test_eligible_candidates_rejects_duplicate_names(roster: Session) -> None:
    _angler(roster, "Zed Paid", date(2026, 12, 31), email="other.zed@example.com")
    with pytest.raises(ValueError, match="Zed Paid"):
        eligible_candidates(roster, 2026)


def test_plan_uses_bylaws_positions_and_two_week_window(roster: Session) -> None:
    planned = plan_polls(roster, 2026, date(2026, 12, 1))

    assert [p.position for p in planned] == list(OFFICER_POSITIONS)
    assert OFFICER_POSITIONS == (
        "President/Secretary",
        "Treasurer",
        "Weighmaster",
        "Assistant Weighmaster",
    )
    first = planned[0]
    assert first.title == "2027 Officer Election: President/Secretary"
    assert "Bylaws Article III" in first.description
    assert "nominated and confirmed by member vote via the club website" in first.description
    assert "Officer terms are 1 (one) year" in first.description
    assert (first.starts_at.year, first.starts_at.month, first.starts_at.day) == (2026, 12, 1)
    assert (first.starts_at.hour, first.starts_at.minute) == (0, 0)
    assert first.starts_at.tzinfo is not None
    assert first.closes_at - first.starts_at == timedelta(days=14)


def test_create_polls_writes_generic_single_vote_polls(roster: Session) -> None:
    planned = plan_polls(roster, 2026, date(2026, 12, 1))
    ids = create_polls(roster, planned, created_by=None)
    roster.commit()

    assert len(ids) == 4
    polls = roster.query(Poll).filter(Poll.id.in_(ids)).all()
    assert {p.poll_type for p in polls} == {"generic"}
    assert all(p.multiple_votes is False for p in polls)
    options = (
        roster.query(PollOption)
        .filter(PollOption.poll_id == ids[0])
        .order_by(PollOption.display_order)
        .all()
    )
    assert [o.option_text for o in options] == ["amy October Joiner", "Zed Paid"]


def test_rerun_skips_existing_polls(roster: Session) -> None:
    create_polls(roster, plan_polls(roster, 2026, date(2026, 12, 1)), created_by=None)
    roster.commit()

    replanned = plan_polls(roster, 2026, date(2026, 12, 1))
    assert all(p.already_exists for p in replanned)
    assert create_polls(roster, replanned, created_by=None) == []


def test_main_dry_run_writes_nothing_and_commit_writes(roster: Session) -> None:
    assert main(["--year", "2026"]) == 0
    roster.expire_all()
    assert roster.query(Poll).count() == 0

    assert main(["--year", "2026", "--created-by-email", "admin@sabc.com", "--commit"]) == 0
    roster.expire_all()
    polls = roster.query(Poll).all()
    assert len(polls) == 4
    admin_id = roster.query(Angler.id).filter(Angler.name == "SABC Admin").scalar()
    assert {p.created_by for p in polls} == {admin_id}


def test_main_rejects_non_admin_creator(roster: Session) -> None:
    assert main(["--year", "2026", "--created-by-email", "zed.paid@example.com"]) == 1
