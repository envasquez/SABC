"""Ordering of the full season standings table on the awards page."""

from decimal import Decimal
from typing import Any, Dict, List

from routes.pages.awards_boards import build_boards


def _row(angler_id: int, firsts: int, top3: int, weight: float) -> Dict[str, Any]:
    return {
        "angler_id": angler_id,
        "name": f"Angler {angler_id}",
        "events": 5,
        "firsts": firsts,
        "seconds": 0,
        "thirds": top3 - firsts,
        "top3": top3,
        "total_fish": 10,
        "total_weight": weight,
        "best_stringer": 0,
        "best_bass": 0,
    }


def _standings_ids(rows: List[Dict[str, Any]]) -> List[int]:
    earnings: Dict[Any, Decimal] = {}
    built = build_boards(rows, earnings, "angler_id")
    return [row["angler_id"] for row in built["standings"]]


def test_wins_outrank_top3_finishes() -> None:
    rows = [
        _row(1, firsts=0, top3=4, weight=90.0),  # consistent, never won
        _row(2, firsts=2, top3=2, weight=40.0),  # two wins
    ]
    assert _standings_ids(rows) == [2, 1]


def test_top3_breaks_a_tie_on_wins() -> None:
    rows = [
        _row(1, firsts=1, top3=1, weight=90.0),
        _row(2, firsts=1, top3=3, weight=40.0),
    ]
    assert _standings_ids(rows) == [2, 1]


def test_weight_breaks_a_tie_on_wins_and_top3() -> None:
    rows = [
        _row(1, firsts=1, top3=2, weight=40.0),
        _row(2, firsts=1, top3=2, weight=55.5),
    ]
    assert _standings_ids(rows) == [2, 1]
