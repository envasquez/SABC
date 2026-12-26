"""Fix Memorial Day holiday dates for 2026 and 2027

The holiday rows were entered on the Sunday instead of the Monday: Memorial
Day is the last Monday in May, which is 2026-05-25 and 2027-05-31, but the
calendar showed 2026-05-31 and 2027-05-30. Data-only fix; each row is matched
by type, name and its current wrong date, so a corrected or missing row is
left alone.

Revision ID: p3q4r5s6t7u8
Revises: o2p3q4r5s6t7
Create Date: 2026-12-26 00:00:00.000000

"""

from typing import Sequence, Tuple, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "p3q4r5s6t7u8"
down_revision: Union[str, None] = "o2p3q4r5s6t7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (wrong date, correct date)
FIXES: Tuple[Tuple[str, str], ...] = (
    ("2026-05-31", "2026-05-25"),
    ("2027-05-30", "2027-05-31"),
)

_UPDATE = sa.text(
    """
    UPDATE events SET date = CAST(:to_date AS DATE)
    WHERE event_type = 'holiday'
      AND name ILIKE '%Memorial Day%'
      AND date = CAST(:from_date AS DATE)
      AND NOT EXISTS (SELECT 1 FROM events WHERE date = CAST(:to_date AS DATE))
    """
)


def upgrade() -> None:
    conn = op.get_bind()
    for wrong, right in FIXES:
        conn.execute(_UPDATE, {"from_date": wrong, "to_date": right})


def downgrade() -> None:
    conn = op.get_bind()
    for wrong, right in FIXES:
        conn.execute(_UPDATE, {"from_date": right, "to_date": wrong})
