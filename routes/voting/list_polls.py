from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import case, exists, false, func, select, true

from core.db_schema import Angler, Event, Poll, PollComment, PollVote, engine, get_session
from core.deps import templates
from core.helpers.auth import is_dues_current, require_auth
from core.helpers.logging import get_logger
from core.helpers.poll_day_info import get_poll_day_info
from core.helpers.timezone import now_local
from core.query_service import QueryService
from core.types import UserDict
from routes.dependencies import get_lakes_list
from routes.voting.helpers import (
    get_poll_options,
    get_seasonal_tournament_history,
    process_closed_polls,
)

logger = get_logger(__name__)
router = APIRouter()


@router.get("/polls")
def polls(
    request: Request,
    background_tasks: BackgroundTasks,
    user: UserDict = Depends(require_auth),
    tab: Optional[str] = None,
    p: int = 1,
) -> Response:
    # Only members can view polls
    if not user.get("member"):
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail="Only members can view polls")

    background_tasks.add_task(process_closed_polls)

    # Calculate dues banner visibility (admins never see banner - they can always vote)
    show_dues_banner = False
    if user.get("member") and not user.get("is_admin") and not is_dues_current(user):
        # User is a member but dues have expired
        dismissed_at = user.get("dues_banner_dismissed_at")

        # Get latest poll creation time to check if a new poll was created since dismissal
        with engine.connect() as conn:
            qs = QueryService(conn)
            latest_poll_created = qs.get_latest_poll_created_at()

        if dismissed_at is None:
            # Never dismissed - show banner
            show_dues_banner = True
        elif latest_poll_created and latest_poll_created > dismissed_at:
            # New poll created since dismissal - show banner again
            show_dues_banner = True

    # Pagination settings
    items_per_page = 4
    page = max(1, p)  # Ensure page is at least 1

    with get_session() as session:
        # Get member count
        member_count = (
            session.query(func.count(Angler.id)).filter(Angler.member.is_(true())).scalar() or 0
        )

        # Build status case expression
        # Poll.starts_at / Poll.closes_at are TIMESTAMPTZ (migration d2195fd0305e),
        # so compare against an aware datetime.
        now = now_local()
        status_case = case(
            (Poll.starts_at > now, "upcoming"),
            (
                (Poll.starts_at <= now) & (Poll.closes_at >= now) & (Poll.closed.is_(false())),
                "active",
            ),
            else_="closed",
        )

        # Check if user has voted subquery
        user_voted_exists = exists(
            select(1).where(PollVote.poll_id == Poll.id).where(PollVote.angler_id == user["id"])
        )

        # Count active polls for each tab (for tab labels)
        active_club_polls = (
            session.query(func.count(Poll.id))
            .filter(
                Poll.poll_type != "tournament_location",
                Poll.starts_at <= now,
                Poll.closes_at >= now,
                Poll.closed.is_(false()),
            )
            .scalar()
            or 0
        )

        active_tournament_polls = (
            session.query(func.count(Poll.id))
            .filter(
                Poll.poll_type == "tournament_location",
                Poll.starts_at <= now,
                Poll.closes_at >= now,
                Poll.closed.is_(false()),
            )
            .scalar()
            or 0
        )

        # Auto-select tab based on most active polls if no explicit tab provided
        if tab is None:
            if active_club_polls > active_tournament_polls:
                tab = "club"
            else:
                tab = "tournament"  # Default when tied or tournament has more

        # Count upcoming polls for each tab (for tab labels)
        upcoming_club_polls = (
            session.query(func.count(Poll.id))
            .filter(
                Poll.poll_type != "tournament_location",
                Poll.starts_at > now,
            )
            .scalar()
            or 0
        )

        upcoming_tournament_polls = (
            session.query(func.count(Poll.id))
            .filter(
                Poll.poll_type == "tournament_location",
                Poll.starts_at > now,
            )
            .scalar()
            or 0
        )

        # Base query for polls with status and voted flag
        base_query = select(
            Poll.id,
            Poll.title,
            Poll.description,
            Poll.closes_at,
            Poll.closed,
            Poll.poll_type,
            Poll.starts_at,
            Poll.event_id,
            status_case.label("status"),
            user_voted_exists.label("user_has_voted"),
        )

        # Filter by tab type
        if tab == "tournament":
            base_query = base_query.where(Poll.poll_type == "tournament_location")
        else:
            # Club polls - everything except tournament_location
            base_query = base_query.where(Poll.poll_type != "tournament_location")

        # Get total count for pagination
        count_query = select(func.count()).select_from(base_query.subquery())
        total_polls = session.execute(count_query).scalar() or 0

        # Calculate total pages and validate page number
        total_pages = (total_polls + items_per_page - 1) // items_per_page if total_polls > 0 else 1

        # Validate page is within bounds - redirect to last page if too high
        if page > total_pages and total_pages > 0:
            return RedirectResponse(f"/polls?tab={tab}&p={total_pages}", status_code=303)

        offset = (page - 1) * items_per_page

        # Apply ordering: active first, then upcoming, then closed.
        # Active: closing soonest first. Upcoming: opening soonest first, so
        # a season of tournament polls reads Jan..Dec. Closed: newest first.
        status_order = case(
            (status_case == "active", 1),
            (status_case == "upcoming", 2),
            (status_case == "closed", 3),
        )
        active_closes = case((status_case == "active", Poll.closes_at))
        upcoming_starts = case((status_case == "upcoming", Poll.starts_at))
        polls_query = (
            base_query.order_by(
                status_order,
                active_closes.asc(),
                upcoming_starts.asc(),
                Poll.starts_at.desc(),
                Poll.id.desc(),
            )
            .limit(items_per_page)
            .offset(offset)
        )
        polls_data = session.execute(polls_query).all()

        # Fetch all vote counts in a single query to avoid N+1
        poll_ids = [poll_row.id for poll_row in polls_data]
        vote_counts_query = (
            select(PollVote.poll_id, func.count(func.distinct(PollVote.angler_id)).label("count"))
            .where(PollVote.poll_id.in_(poll_ids))
            .group_by(PollVote.poll_id)
        )
        vote_counts_data = session.execute(vote_counts_query).all()
        vote_counts = {row[0]: row[1] for row in vote_counts_data}

        # Batch-fetch discussion comment counts for the visible polls so the
        # discussion badge renders without a per-poll query.
        comment_counts_data = session.execute(
            select(PollComment.poll_id, func.count(PollComment.id).label("count"))
            .where(PollComment.poll_id.in_(poll_ids))
            .group_by(PollComment.poll_id)
        ).all()
        comment_counts = {row[0]: row[1] for row in comment_counts_data}

        # Batch-fetch the Events referenced by these polls so we don't issue a
        # per-poll Event lookup inside the loop. Poll metadata is already in
        # poll_row, so the redundant per-poll `session.query(Poll)...first()`
        # is dropped entirely.
        event_ids = [poll_row.event_id for poll_row in polls_data if poll_row.event_id is not None]
        events_by_id: Dict[int, Event] = {}
        if event_ids:
            events_by_id = {
                e.id: e for e in session.query(Event).filter(Event.id.in_(event_ids)).all()
            }

        # Build a minimal Poll-shaped object for the seasonal helper. The
        # helper only uses .event_id, so reusing a real Poll fetch would be
        # wasteful. We pass through the already-loaded `events_by_id` so the
        # helper doesn't re-query Event either. To do that without changing
        # the helper signature, we feed the helper a Poll instance with
        # event_id pre-set and rely on its existing event lookup — but since
        # we already have the Event, we just call get_seasonal_tournament_history
        # once per unique (event.date.month, event.date.year) tuple and cache
        # the result.
        seasonal_cache: Dict[int, List[Dict[str, Any]]] = {}

        # Build polls list with vote counts
        polls: List[Dict[str, Any]] = []
        is_admin_flag = bool(user.get("is_admin"))
        for poll_row in polls_data:
            # Get vote count from pre-fetched data
            unique_voters = vote_counts.get(poll_row.id, 0)

            # Get seasonal history + day-of info (sunrise/weather) for tournament polls
            seasonal_history: List[Dict[str, Any]] = []
            day_info: Optional[Dict[str, Any]] = None
            if poll_row.poll_type == "tournament_location" and poll_row.event_id is not None:
                event_obj = events_by_id.get(poll_row.event_id)
                if event_obj is not None:
                    # Cache seasonal history per-event so multiple polls
                    # against the same event (rare, but possible) don't
                    # re-query.
                    cached = seasonal_cache.get(poll_row.event_id)
                    if cached is None:
                        # Construct a thin Poll object so the helper signature
                        # remains stable. The helper only reads .event_id.
                        thin_poll = Poll(id=poll_row.id, event_id=poll_row.event_id)
                        cached = get_seasonal_tournament_history(session, thin_poll)
                        seasonal_cache[poll_row.event_id] = cached
                    seasonal_history = cached

                    if event_obj.date:
                        try:
                            day_info = get_poll_day_info(event_obj.date)
                        except Exception as e:
                            # Never let sunrise/weather lookup break the poll page.
                            logger.warning(f"poll_day_info failed for poll {poll_row.id}: {e}")

            polls.append(
                {
                    "id": poll_row.id,
                    "title": poll_row.title,
                    "description": poll_row.description if poll_row.description else "",
                    "closes_at": poll_row.closes_at,
                    "starts_at": poll_row.starts_at,
                    "closed": bool(poll_row.closed),
                    "poll_type": poll_row.poll_type,
                    "event_id": poll_row.event_id,
                    "status": poll_row.status,
                    "user_has_voted": bool(poll_row.user_has_voted),
                    "options": get_poll_options(poll_row.id, is_admin_flag, session=session),
                    "member_count": member_count,
                    "unique_voters": unique_voters,
                    "comment_count": comment_counts.get(poll_row.id, 0),
                    "participation_percent": round(
                        (unique_voters / member_count * 100) if member_count > 0 else 0, 1
                    ),
                    "seasonal_history": seasonal_history,
                    "day_info": day_info,
                }
            )

    # Calculate pagination metadata (total_pages already calculated above)
    start_index = offset + 1 if total_polls > 0 else 0
    end_index = min(offset + items_per_page, total_polls)

    # Calculate page range for pagination (show up to 5 page numbers)
    max_pages_shown = 5
    half_range = max_pages_shown // 2

    if total_pages <= max_pages_shown:
        page_range = range(1, total_pages + 1)
    else:
        start_page = max(1, page - half_range)
        end_page = min(total_pages, page + half_range)

        # Adjust if we're near the start or end
        if end_page - start_page + 1 < max_pages_shown:
            if start_page == 1:
                end_page = min(total_pages, start_page + max_pages_shown - 1)
            else:
                start_page = max(1, end_page - max_pages_shown + 1)

        page_range = range(start_page, end_page + 1)

    # Get all members for admin proxy voting dropdown (no PII beyond name)
    with get_session() as session:
        all_members = (
            session.query(Angler.id, Angler.name)
            .filter(Angler.member.is_(true()))
            .order_by(Angler.name)
            .all()
        )
        members_list = [{"id": m.id, "name": m.name} for m in all_members]

    # Single LEFT JOIN query — was 1 + N_lakes connections per request.
    lakes_data = [
        {
            "id": lake["id"],
            "name": lake["display_name"],
            "ramps": [{"id": r["id"], "name": r["name"].title()} for r in lake["ramps"]],
        }
        for lake in get_lakes_list(with_ramps=True)
    ]
    return templates.TemplateResponse(
        request,
        "polls.html",
        {
            "user": user,
            "polls": polls,
            "members": members_list,
            "lakes_data": lakes_data,
            "current_tab": tab,
            "current_page": page,
            "total_pages": total_pages,
            "page_range": page_range,
            "start_index": start_index,
            "end_index": end_index,
            "total_polls": total_polls,
            "active_club_polls": active_club_polls,
            "active_tournament_polls": active_tournament_polls,
            "upcoming_club_polls": upcoming_club_polls,
            "upcoming_tournament_polls": upcoming_tournament_polls,
            "show_dues_banner": show_dues_banner,
        },
    )
