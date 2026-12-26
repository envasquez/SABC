"""Tests for scripts/create_season.py."""

import json
from datetime import date, timedelta

import pytest
from sqlalchemy.orm import Session

from core.db_schema import Angler, Event, Lake, Poll, PollOption, Tournament
from scripts.create_season import (
    create_season,
    easter,
    main,
    memorial_day,
    plan_season,
    tournament_date,
)

# What production actually ran in 2026 (saustinbc.com/calendar).
ACTUAL_2026 = [
    date(2026, 1, 25),
    date(2026, 2, 22),
    date(2026, 3, 22),
    date(2026, 4, 26),
    date(2026, 5, 17),
    date(2026, 6, 28),
    date(2026, 7, 26),
    date(2026, 8, 23),
    date(2026, 9, 27),
    date(2026, 10, 25),
    date(2026, 11, 15),
    date(2026, 12, 6),
]

EXPECTED_2027 = [
    date(2027, 1, 24),
    date(2027, 2, 28),
    date(2027, 3, 21),  # 4th Sunday Mar 28 is Easter
    date(2027, 4, 25),
    date(2027, 5, 23),  # Memorial Day weekend is May 29-31, no clash
    date(2027, 6, 27),
    date(2027, 7, 25),
    date(2027, 8, 22),
    date(2027, 9, 26),
    date(2027, 10, 24),
    date(2027, 11, 21),
    date(2027, 12, 5),
]


def test_rules_reproduce_2026() -> None:
    assert [tournament_date(2026, m)[0] for m in range(1, 13)] == ACTUAL_2026


def test_rules_for_2027() -> None:
    dates = [tournament_date(2027, m)[0] for m in range(1, 13)]
    assert dates == EXPECTED_2027
    assert all(d.weekday() == 6 for d in dates)


@pytest.mark.parametrize(
    "year,expected",
    [
        (2024, date(2024, 3, 31)),
        (2025, date(2025, 4, 20)),
        (2026, date(2026, 4, 5)),
        (2027, date(2027, 3, 28)),
        (2038, date(2038, 4, 25)),
    ],
)
def test_easter(year: int, expected: date) -> None:
    assert easter(year) == expected


def test_memorial_day() -> None:
    assert memorial_day(2026) == date(2026, 5, 25)
    assert memorial_day(2027) == date(2027, 5, 31)
    assert tournament_date(2025, 5)[0] == date(2025, 5, 18)


@pytest.fixture
def lakes(db_session: Session) -> Session:
    db_session.add_all(
        [
            Lake(yaml_key="travis", display_name="Lake Travis"),
            Lake(yaml_key="lbj", display_name="Lake LBJ"),
        ]
    )
    db_session.add(Angler(name="SABC Admin", email="admin@sabc.com", member=True, is_admin=True))
    db_session.commit()
    return db_session


def test_plan_poll_window_is_three_weeks_ending_a_week_out(lakes: Session) -> None:
    jan = plan_season(lakes, 2027)[0]
    assert jan.date == date(2027, 1, 24)
    assert jan.poll_starts_at.date() == date(2026, 12, 27)
    assert jan.poll_closes_at.date() == date(2027, 1, 17)
    assert jan.poll_starts_at.tzinfo is not None
    assert jan.poll_closes_at - jan.poll_starts_at >= timedelta(days=14)


def test_create_season_links_event_tournament_and_poll(lakes: Session) -> None:
    ids = create_season(lakes, plan_season(lakes, 2027), created_by=None)
    lakes.commit()

    assert len(ids) == 12
    events = lakes.query(Event).filter(Event.event_type == "sabc_tournament").all()
    assert sorted(e.date for e in events) == EXPECTED_2027
    for event in events:
        tournament = lakes.query(Tournament).filter(Tournament.event_id == event.id).one()
        poll = lakes.query(Poll).filter(Poll.event_id == event.id).one()
        assert tournament.poll_id == poll.id
        assert poll.poll_type == "tournament_location"
        assert tournament.aoy_points is False
        assert tournament.is_team is True
        options = lakes.query(PollOption).filter(PollOption.poll_id == poll.id).all()
        assert sorted(json.loads(o.option_data or "{}")["lake_id"] for o in options) == sorted(
            lake.id for lake in lakes.query(Lake).all()
        )


def test_rerun_skips_existing_months(lakes: Session) -> None:
    create_season(lakes, plan_season(lakes, 2027), created_by=None)
    lakes.commit()

    replanned = plan_season(lakes, 2027)
    assert all(p.existing for p in replanned)
    assert create_season(lakes, replanned, created_by=None) == []


def test_main_dry_run_writes_nothing_then_commit_writes(lakes: Session) -> None:
    assert main(["--year", "2027"]) == 0
    lakes.expire_all()
    assert lakes.query(Poll).count() == 0

    args = ["--year", "2027", "--created-by-email", "admin@sabc.com", "--commit"]
    assert main(args) == 0
    lakes.expire_all()
    admin_id = lakes.query(Angler.id).filter(Angler.email == "admin@sabc.com").scalar()
    polls = lakes.query(Poll).all()
    assert len(polls) == 12
    assert {p.created_by for p in polls} == {admin_id}


def test_main_override_moves_a_month(lakes: Session) -> None:
    assert main(["--year", "2027", "--override", "3=2027-03-14", "--commit"]) == 0
    lakes.expire_all()
    march = lakes.query(Event).filter(Event.name == "March 2027 Tournament").one()
    assert march.date == date(2027, 3, 14)


def test_main_rejects_override_outside_month(lakes: Session) -> None:
    assert main(["--year", "2027", "--override", "3=2027-04-04"]) == 1


def test_main_refuses_when_date_is_taken(lakes: Session) -> None:
    lakes.add(
        Event(
            date=date(2027, 1, 24),
            year=2027,
            name="Federal Holiday: Something",
            event_type="holiday",
        )
    )
    lakes.commit()

    assert main(["--year", "2027", "--commit"]) == 1
    lakes.expire_all()
    assert lakes.query(Poll).count() == 0
