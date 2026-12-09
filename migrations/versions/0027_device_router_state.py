"""What the router itself reports about its state, for the fleet list

The fleet saw a router as "online" and its subscription as "active" while
the client had no internet, the VPN servers did not answer or the router
held a link that it considered unpaid. Newer firmware reports these in
/cgi-bin/stats ("titan"); the last report is kept at the router.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("devices", sa.Column("router_state", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("devices", "router_state")
