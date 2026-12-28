"""The run event log, and the plan a plan decision is about (P3-05a).

- `run_events`: `RunEventRecord`, append-only, numbered per run.
- `run_controls.plan_digest`: `Plan.digest` of the plan that was decided on, set exactly with
  `plan_decision`. A decision recorded before this revision does not say which plan it covers,
  so it is dropped and the plan has to be decided again; nothing outside tests ever wrote one.

`Run.approval_required` needs no column: it is in `runs.doc`, and a run stored without it did
not ask for an approval.

SQLite cannot add a constraint to a table, so there Alembic copies `run_controls` into a new
one. `_controls` spells the old table out, so the copy does not depend on what Alembic can read
back from the database, and the SQL can also be printed without one.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

JSON_DOC = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_TOGETHER = "(plan_decision IS NULL) = (plan_digest IS NULL)"


def _controls(*extra: sa.schema.SchemaItem) -> sa.Table:
    return sa.Table(
        "run_controls",
        sa.MetaData(),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column("plan_decision", sa.String(), nullable=True),
        sa.Column("plan_reason", sa.Text(), nullable=True),
        sa.Column("plan_decided_at", sa.DateTime(timezone=True), nullable=True),
        *extra,
        sa.CheckConstraint(
            "(plan_decision IS NULL) = (plan_decided_at IS NULL)",
            name=op.f("ck_run_controls_plan_decided_together"),
        ),
        sa.CheckConstraint(
            "cancel_reason IS NULL OR cancel_requested_at IS NOT NULL",
            name=op.f("ck_run_controls_reason_needs_request"),
        ),
        sa.CheckConstraint(
            "plan_decision IS NULL OR plan_decision IN ('approve', 'reject')",
            name=op.f("ck_run_controls_plan_decision_known"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], name=op.f("fk_run_controls_run_id_runs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_run_controls")),
    )


def upgrade() -> None:
    op.create_table(
        "run_events",
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("seq", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("data", JSON_DOC, nullable=False),
        sa.CheckConstraint("seq > 0", name=op.f("ck_run_events_seq_positive")),
        sa.ForeignKeyConstraint(
            ["run_id"], ["runs.id"], name=op.f("fk_run_events_run_id_runs"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "seq", name=op.f("pk_run_events")),
    )
    op.execute(
        "UPDATE run_controls SET plan_decision = NULL, plan_reason = NULL, plan_decided_at = NULL"
    )
    with op.batch_alter_table("run_controls", copy_from=_controls()) as batch:
        batch.add_column(sa.Column("plan_digest", sa.String(), nullable=True))
        batch.create_check_constraint(op.f("ck_run_controls_plan_digest_together"), _TOGETHER)


def downgrade() -> None:
    after = _controls(
        sa.Column("plan_digest", sa.String(), nullable=True),
        sa.CheckConstraint(_TOGETHER, name=op.f("ck_run_controls_plan_digest_together")),
    )
    with op.batch_alter_table("run_controls", copy_from=after) as batch:
        batch.drop_constraint(op.f("ck_run_controls_plan_digest_together"), type_="check")
        batch.drop_column("plan_digest")
    op.drop_table("run_events")
