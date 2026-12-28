"""world events"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('world_events',
    sa.Column('subject', sa.Text(), nullable=False),
    sa.Column('sites', sa.Integer(), nullable=False),
    sa.Column('evidence_ids', postgresql.ARRAY(sa.BigInteger()), nullable=False),
    sa.Column('found_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('run_id', sa.BigInteger(), nullable=True),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('dropped', sa.Text(), nullable=True),
    sa.Column('importance', sa.Integer(), nullable=True),
    sa.Column('headline', sa.Text(), nullable=True),
    sa.Column('claims', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('effects', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('confirmed_by', sa.Text(), nullable=True),
    sa.Column('told_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("confirmed_by in ('official', 'outlets')", name=op.f('ck_world_events_confirmed_by')),
    sa.CheckConstraint('(confirmed_at is null) = (confirmed_by is null)', name=op.f('ck_world_events_confirmed')),
    sa.CheckConstraint('importance between 0 and 3', name=op.f('ck_world_events_importance')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_world_events_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_world_events'))
    )
    op.create_index(op.f('ix_world_events_found_at'), 'world_events', ['found_at'], unique=False)


def downgrade():
    op.drop_index(op.f('ix_world_events_found_at'), table_name='world_events')
    op.drop_table('world_events')
