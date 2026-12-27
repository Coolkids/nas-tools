"""保存订阅完成时的自定义搜索词。"""
import sqlalchemy as sa
from alembic import op

revision = "ff5c6d7e8f90"
down_revision = "fe4b5c6d7e8f"
branch_labels = depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("RSS_HISTORY")
    if not any(column["name"].upper() == "KEYWORD" for column in columns):
        op.add_column("RSS_HISTORY", sa.Column("KEYWORD", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("RSS_HISTORY", "KEYWORD")
