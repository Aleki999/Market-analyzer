"""initial tables"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('agent_runs',
    sa.Column('agent', sa.Text(), nullable=False),
    sa.Column('prompt_version', sa.Text(), nullable=False),
    sa.Column('model', sa.Text(), nullable=False),
    sa.Column('as_of', sa.DateTime(timezone=True), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('clock_timestamp()'), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('inputs', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('input_evidence_ids', postgresql.ARRAY(sa.BigInteger()), nullable=False),
    sa.Column('output', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('dropped_claims', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('tokens', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('cost_usd', sa.Numeric(precision=12, scale=6), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("status in ('running', 'succeeded', 'failed', 'blocked')", name=op.f('ck_agent_runs_status')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_agent_runs'))
    )
    op.create_index(op.f('ix_agent_runs_started_at'), 'agent_runs', ['started_at'], unique=False)
    op.create_table('evidence',
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('url', sa.Text(), nullable=True),
    sa.Column('author', sa.Text(), nullable=True),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('backfilled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('content_hash', sa.String(length=64), nullable=False),
    sa.Column('tickers', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('topics', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("kind in ('news', 'filing', 'macro', 'social', 'web', 'test')", name=op.f('ck_evidence_kind')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_evidence')),
    sa.UniqueConstraint('source', 'content_hash', name=op.f('uq_evidence_source_content_hash'))
    )
    op.create_index(op.f('ix_evidence_first_seen_at'), 'evidence', ['first_seen_at'], unique=False)
    op.create_index('ix_evidence_tickers', 'evidence', ['tickers'], unique=False, postgresql_using='gin')
    op.create_index('ix_evidence_topics', 'evidence', ['topics'], unique=False, postgresql_using='gin')
    op.create_table('themes',
    sa.Column('run_id', sa.BigInteger(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('summary', sa.Text(), nullable=False),
    sa.Column('stage', sa.Text(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('horizon_days', sa.Integer(), nullable=False),
    sa.Column('confidence', sa.Double(), nullable=False),
    sa.Column('claims', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("direction in ('bullish', 'bearish', 'mixed')", name=op.f('ck_themes_direction')),
    sa.CheckConstraint("stage in ('emerging', 'building', 'crowded', 'fading')", name=op.f('ck_themes_stage')),
    sa.CheckConstraint('confidence between 0 and 1', name=op.f('ck_themes_confidence')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_themes_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_themes'))
    )
    op.create_table('chain_links',
    sa.Column('run_id', sa.BigInteger(), nullable=False),
    sa.Column('theme_id', sa.BigInteger(), nullable=False),
    sa.Column('parent_link_id', sa.BigInteger(), nullable=True),
    sa.Column('hop', sa.Integer(), nullable=False),
    sa.Column('need', sa.Text(), nullable=False),
    sa.Column('product', sa.Text(), nullable=False),
    sa.Column('company', sa.Text(), nullable=False),
    sa.Column('ticker', sa.Text(), nullable=True),
    sa.Column('mechanism', sa.Text(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('revenue_exposure_pct', sa.Double(), nullable=True),
    sa.Column('confidence', sa.Double(), nullable=False),
    sa.Column('claims', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("direction in ('bullish', 'bearish')", name=op.f('ck_chain_links_direction')),
    sa.CheckConstraint('confidence between 0 and 1', name=op.f('ck_chain_links_confidence')),
    sa.CheckConstraint('hop between 1 and 4', name=op.f('ck_chain_links_hop')),
    sa.CheckConstraint('revenue_exposure_pct between 0 and 100', name=op.f('ck_chain_links_revenue_exposure_pct')),
    sa.ForeignKeyConstraint(['parent_link_id'], ['chain_links.id'], name=op.f('fk_chain_links_parent_link_id')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_chain_links_run_id')),
    sa.ForeignKeyConstraint(['theme_id'], ['themes.id'], name=op.f('fk_chain_links_theme_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_chain_links'))
    )
    op.create_index(op.f('ix_chain_links_theme_id'), 'chain_links', ['theme_id'], unique=False)
    op.create_index(op.f('ix_chain_links_ticker'), 'chain_links', ['ticker'], unique=False)
    op.create_table('theses',
    sa.Column('run_id', sa.BigInteger(), nullable=False),
    sa.Column('supersedes_id', sa.BigInteger(), nullable=True),
    sa.Column('theme_id', sa.BigInteger(), nullable=False),
    sa.Column('ticker', sa.Text(), nullable=False),
    sa.Column('stance', sa.Text(), nullable=False),
    sa.Column('trade_type', sa.Text(), nullable=False),
    sa.Column('probability', sa.Double(), nullable=False),
    sa.Column('benchmark', sa.Text(), nullable=False),
    sa.Column('horizon_days', sa.Integer(), nullable=False),
    sa.Column('catalysts', postgresql.ARRAY(sa.Text()), nullable=False),
    sa.Column('counterargument', sa.Text(), nullable=False),
    sa.Column('invalidation', sa.Text(), nullable=False),
    sa.Column('crowding_risk', sa.Text(), nullable=False),
    sa.Column('claims', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("crowding_risk in ('low', 'medium', 'high', 'unknown')", name=op.f('ck_theses_crowding_risk')),
    sa.CheckConstraint("stance in ('bullish', 'bearish', 'no_view')", name=op.f('ck_theses_stance')),
    sa.CheckConstraint("trade_type in ('fundamental', 'sentiment', 'event')", name=op.f('ck_theses_trade_type')),
    sa.CheckConstraint('horizon_days > 0', name=op.f('ck_theses_horizon_days')),
    sa.CheckConstraint('probability between 0 and 1', name=op.f('ck_theses_probability')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_theses_run_id')),
    sa.ForeignKeyConstraint(['supersedes_id'], ['theses.id'], name=op.f('fk_theses_supersedes_id')),
    sa.ForeignKeyConstraint(['theme_id'], ['themes.id'], name=op.f('fk_theses_theme_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_theses')),
    sa.UniqueConstraint('supersedes_id', name=op.f('uq_theses_supersedes_id'))
    )
    op.create_index(op.f('ix_theses_theme_id'), 'theses', ['theme_id'], unique=False)
    op.create_index(op.f('ix_theses_ticker'), 'theses', ['ticker'], unique=False)
    op.create_table('proposals',
    sa.Column('run_id', sa.BigInteger(), nullable=False),
    sa.Column('thesis_id', sa.BigInteger(), nullable=False),
    sa.Column('ticker', sa.Text(), nullable=False),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('priority', sa.Integer(), nullable=False),
    sa.Column('rationale', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("action in ('buy', 'sell', 'hold')", name=op.f('ck_proposals_action')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_proposals_run_id')),
    sa.ForeignKeyConstraint(['thesis_id'], ['theses.id'], name=op.f('fk_proposals_thesis_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_proposals'))
    )
    op.create_index(op.f('ix_proposals_thesis_id'), 'proposals', ['thesis_id'], unique=False)
    op.create_table('verdicts',
    sa.Column('run_id', sa.BigInteger(), nullable=False),
    sa.Column('thesis_id', sa.BigInteger(), nullable=False),
    sa.Column('verdict', sa.Text(), nullable=False),
    sa.Column('adjusted_probability', sa.Double(), nullable=False),
    sa.Column('reasons', postgresql.ARRAY(sa.Text()), nullable=False),
    sa.Column('failed_claims', postgresql.ARRAY(sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("verdict in ('pass', 'weaken', 'reject')", name=op.f('ck_verdicts_verdict')),
    sa.CheckConstraint('adjusted_probability between 0 and 1', name=op.f('ck_verdicts_adjusted_probability')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_verdicts_run_id')),
    sa.ForeignKeyConstraint(['thesis_id'], ['theses.id'], name=op.f('fk_verdicts_thesis_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_verdicts'))
    )
    op.create_index(op.f('ix_verdicts_thesis_id'), 'verdicts', ['thesis_id'], unique=False)

    # Forecasts and the content of evidence must stay as first written, or scores mean nothing.
    # Triage may still add tickers and topics to evidence.
    op.execute("""
        create function forbid_change() returns trigger language plpgsql as $$
        begin
            raise exception '% rows cannot be changed or deleted', tg_table_name;
        end $$;
        create trigger theses_frozen before update or delete on theses
            for each row execute function forbid_change();
        create trigger evidence_kept before delete on evidence
            for each row execute function forbid_change();
        create trigger evidence_frozen before update on evidence
            for each row when (
                (old.id, old.source, old.url, old.author, old.kind, old.published_at,
                 old.first_seen_at, old.backfilled, old.title, old.text, old.content_hash)
                is distinct from
                (new.id, new.source, new.url, new.author, new.kind, new.published_at,
                 new.first_seen_at, new.backfilled, new.title, new.text, new.content_hash)
            ) execute function forbid_change();
    """)


def downgrade():
    op.drop_index(op.f('ix_verdicts_thesis_id'), table_name='verdicts')
    op.drop_table('verdicts')
    op.drop_index(op.f('ix_proposals_thesis_id'), table_name='proposals')
    op.drop_table('proposals')
    op.drop_index(op.f('ix_theses_ticker'), table_name='theses')
    op.drop_index(op.f('ix_theses_theme_id'), table_name='theses')
    op.drop_table('theses')
    op.drop_index(op.f('ix_chain_links_ticker'), table_name='chain_links')
    op.drop_index(op.f('ix_chain_links_theme_id'), table_name='chain_links')
    op.drop_table('chain_links')
    op.drop_table('themes')
    op.drop_index('ix_evidence_topics', table_name='evidence', postgresql_using='gin')
    op.drop_index('ix_evidence_tickers', table_name='evidence', postgresql_using='gin')
    op.drop_index(op.f('ix_evidence_first_seen_at'), table_name='evidence')
    op.drop_table('evidence')
    op.drop_index(op.f('ix_agent_runs_started_at'), table_name='agent_runs')
    op.drop_table('agent_runs')
    op.execute("drop function forbid_change()")
