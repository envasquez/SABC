"""Integration tests for voting and poll routes."""

from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core.db_schema import Event, Poll
from core.helpers.timezone import now_local


class TestPollListRoute:
    """Test poll listing route."""

    def test_polls_list_for_member(self, member_client: TestClient):
        """Test member can access polls list."""
        response = member_client.get("/polls")
        assert response.status_code == 200

    def test_polls_list_with_active_poll(self, member_client: TestClient, db_session: Session):
        """Test polls list shows active polls."""
        event = Event(
            name="Event",
            date=datetime.now().date() + timedelta(days=7),
            year=datetime.now().year,
            event_type="tournament",
        )
        db_session.add(event)
        db_session.commit()

        poll = Poll(
            event_id=event.id,
            title="Active Poll",
            poll_type="simple",
            starts_at=now_local() - timedelta(hours=1),
            closes_at=now_local() + timedelta(days=1),
        )
        db_session.add(poll)
        db_session.commit()

        response = member_client.get("/polls")
        assert response.status_code == 200

    def test_tournament_polls_order(self, member_client: TestClient, db_session: Session):
        """Active closing soonest first, upcoming opening soonest first, closed newest first."""
        now = now_local()

        def add(title: str, starts_days: int, closes_days: int) -> None:
            db_session.add(
                Poll(
                    title=title,
                    poll_type="tournament_location",
                    starts_at=now + timedelta(days=starts_days),
                    closes_at=now + timedelta(days=closes_days),
                )
            )

        # Added out of order on purpose.
        add("Upcoming Dec", 300, 320)
        add("Closed Old", -90, -60)
        add("Active Late", -1, 20)
        add("Upcoming Feb", 35, 55)
        add("Closed Recent", -40, -10)
        add("Active Soon", -2, 10)
        db_session.commit()

        # 4 polls per page.
        pages = {
            "1": ["Active Soon", "Active Late", "Upcoming Feb", "Upcoming Dec"],
            "2": ["Closed Recent", "Closed Old"],
        }
        for page, expected in pages.items():
            html = member_client.get(f"/polls?tab=tournament&p={page}").text
            positions = [html.index(title) for title in expected]
            assert positions == sorted(positions), page


class TestCreatePollRoute:
    """Test poll creation routes (admin only)."""

    def test_create_poll_form_loads_for_admin(self, admin_client: TestClient):
        """Test admin can load poll creation form."""
        response = admin_client.get("/admin/polls/create")
        assert response.status_code == 200


class TestPollHelpers:
    """Test poll helper functions."""

    def test_process_closed_polls(self, db_session: Session):
        """Test closed polls processing.

        The db_session fixture creates the schema; without it the
        underlying SELECT raises since process_closed_polls now
        re-raises SQLAlchemyError instead of silently returning 0.
        """
        from routes.voting.helpers import process_closed_polls

        # Should complete without error even with no polls
        assert process_closed_polls() == 0
