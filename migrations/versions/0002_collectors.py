"""collectors"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


TRIGGER = """
    drop trigger evidence_frozen on evidence;
    create trigger evidence_frozen before update on evidence
        for each row when (
            (old.id, old.source, old.url, old.author, old.kind, old.published_at,
             old.first_seen_at, old.backfilled, old.title, old.text, old.content_hash{old})
            is distinct from
            (new.id, new.source, new.url, new.author, new.kind, new.published_at,
             new.first_seen_at, new.backfilled, new.title, new.text, new.content_hash{new})
            {unless}
        ) execute function forbid_change();
"""
# Erasing a social post's text is the one change allowed, because X and Bluesky authors may delete.
ERASING = """and not (
                old.kind = 'social' and old.withdrawn_at is null and new.withdrawn_at is not null
                and new.title = '' and new.text = ''
                and (old.id, old.source, old.external_id, old.url, old.author, old.kind,
                     old.published_at, old.first_seen_at, old.backfilled, old.content_hash,
                     old.duplicate_of)
                is not distinct from
                    (new.id, new.source, new.external_id, new.url, new.author, new.kind,
                     new.published_at, new.first_seen_at, new.backfilled, new.content_hash,
                     new.duplicate_of))"""


def upgrade():
    op.create_table('bars',
    sa.Column('symbol', sa.Text(), nullable=False),
    sa.Column('timeframe', sa.Text(), nullable=False),
    sa.Column('feed', sa.Text(), nullable=False),
    sa.Column('start', sa.DateTime(timezone=True), nullable=False),
    sa.Column('open', sa.Double(), nullable=False),
    sa.Column('high', sa.Double(), nullable=False),
    sa.Column('low', sa.Double(), nullable=False),
    sa.Column('close', sa.Double(), nullable=False),
    sa.Column('volume', sa.Double(), nullable=False),
    sa.Column('trade_count', sa.Double(), nullable=True),
    sa.Column('vwap', sa.Double(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('backfilled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bars')),
    sa.UniqueConstraint('symbol', 'timeframe', 'feed', 'start', name=op.f('uq_bars_symbol_timeframe_feed_start'))
    )
    op.create_table('collector_runs',
    sa.Column('collector', sa.Text(), nullable=False),
    sa.Column('since', sa.DateTime(timezone=True), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('received', sa.Integer(), server_default='0', nullable=False),
    sa.Column('added', sa.Integer(), server_default='0', nullable=False),
    sa.Column('billed_items', sa.Integer(), server_default='0', nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("status in ('running', 'succeeded', 'failed')", name=op.f('ck_collector_runs_status')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_collector_runs'))
    )
    op.create_index(op.f('ix_collector_runs_collector_started_at'), 'collector_runs', ['collector', 'started_at'], unique=False)
    op.create_table('collector_states',
    sa.Column('collector', sa.Text(), nullable=False),
    sa.Column('state', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_collector_states')),
    sa.UniqueConstraint('collector', name=op.f('uq_collector_states_collector'))
    )
    op.create_table('observations',
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('series', sa.Text(), nullable=False),
    sa.Column('entity', sa.Text(), server_default='', nullable=False),
    sa.Column('period_start', sa.Date(), nullable=False),
    sa.Column('period_end', sa.Date(), nullable=False),
    sa.Column('version', sa.Text(), server_default='', nullable=False),
    sa.Column('value', sa.Numeric(), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('backfilled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_observations')),
    sa.UniqueConstraint('source', 'series', 'entity', 'period_start', 'period_end', 'version', name=op.f('uq_observations_source_series_entity_period_start_period_end_version'))
    )
    op.create_index(op.f('ix_observations_series_entity_first_seen_at'), 'observations', ['series', 'entity', 'first_seen_at'], unique=False)
    op.add_column('evidence', sa.Column('external_id', sa.Text(), nullable=True))
    op.add_column('evidence', sa.Column('duplicate_of', sa.BigInteger(), nullable=True))
    op.add_column('evidence', sa.Column('withdrawn_at', sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f('ix_evidence_source_external_id'), 'evidence', ['source', 'external_id'], unique=False)
    op.create_foreign_key(op.f('fk_evidence_duplicate_of'), 'evidence', 'evidence', ['duplicate_of'], ['id'])

    op.execute(TRIGGER.format(
        old=", old.external_id, old.duplicate_of, old.withdrawn_at",
        new=", new.external_id, new.duplicate_of, new.withdrawn_at", unless=ERASING))


def downgrade():
    op.execute(TRIGGER.format(old="", new="", unless=""))
    op.drop_constraint(op.f('fk_evidence_duplicate_of'), 'evidence', type_='foreignkey')
    op.drop_index(op.f('ix_evidence_source_external_id'), table_name='evidence')
    op.drop_column('evidence', 'withdrawn_at')
    op.drop_column('evidence', 'duplicate_of')
    op.drop_column('evidence', 'external_id')
    op.drop_index(op.f('ix_observations_series_entity_first_seen_at'), table_name='observations')
    op.drop_table('observations')
    op.drop_table('collector_states')
    op.drop_index(op.f('ix_collector_runs_collector_started_at'), table_name='collector_runs')
    op.drop_table('collector_runs')
    op.drop_table('bars')
