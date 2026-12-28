"""holdings and notes"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('company_codes',
    sa.Column('ticker', sa.Text(), nullable=False),
    sa.Column('code', sa.Integer(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_company_codes')),
    sa.UniqueConstraint('ticker', name=op.f('uq_company_codes_ticker'))
    )
    op.create_table('holdings_imports',
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('imported_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('rows', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_holdings_imports'))
    )
    op.create_index(op.f('ix_holdings_imports_name_id'), 'holdings_imports', ['name', 'id'], unique=False)
    op.create_table('notes',
    sa.Column('ticker', sa.Text(), nullable=True),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('written_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_notes'))
    )
    op.create_index(op.f('ix_notes_ticker'), 'notes', ['ticker'], unique=False)


def downgrade():
    op.drop_index(op.f('ix_notes_ticker'), table_name='notes')
    op.drop_table('notes')
    op.drop_index(op.f('ix_holdings_imports_name_id'), table_name='holdings_imports')
    op.drop_table('holdings_imports')
    op.drop_table('company_codes')
