"""practice account at the broker"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('broker_checks',
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('account', sa.Text(), nullable=False),
    sa.Column('problems', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_broker_checks'))
    )
    op.create_table('broker_executions',
    sa.Column('exec_id', sa.Text(), nullable=False),
    sa.Column('revision', sa.Text(), nullable=False),
    sa.Column('order_id', sa.BigInteger(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('quantity', sa.Double(), nullable=False),
    sa.Column('price', sa.Double(), nullable=False),
    sa.Column('commission', sa.Double(), nullable=True),
    sa.Column('seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint('quantity > 0 and price > 0', name=op.f('ck_broker_executions_amounts')),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_broker_executions_order_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_broker_executions')),
    sa.UniqueConstraint('exec_id', name=op.f('uq_broker_executions_exec_id'))
    )
    op.create_index(op.f('ix_broker_executions_order_id'), 'broker_executions', ['order_id'], unique=False)
    op.add_column('orders', sa.Column('venue', sa.Text(), server_default='simulator', nullable=False))
    op.create_check_constraint(op.f('ck_orders_venue'), 'orders', "venue in ('simulator', 'ibkr')")
    op.add_column('orders', sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('orders', sa.Column('note', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('orders', 'note')
    op.drop_column('orders', 'sent_at')
    op.drop_column('orders', 'venue')
    op.drop_index(op.f('ix_broker_executions_order_id'), table_name='broker_executions')
    op.drop_table('broker_executions')
    op.drop_table('broker_checks')
