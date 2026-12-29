"""搜索结果保留索引器提供的 v1 InfoHash。"""
import sqlalchemy as sa
from alembic import op

revision = "a2718f901234"
down_revision = "a1607e8f9012"
branch_labels = depends_on = None


def upgrade():
    # 新安装时模型可能已创建该列，旧记录无需回填。
    inspector = sa.inspect(op.get_bind())
    table = "SEARCH_RESULT_INFO"
    if inspector.has_table(table) and not any(
            col["name"].upper() == "INFOHASH" for col in inspector.get_columns(table)):
        op.add_column(table, sa.Column("INFOHASH", sa.String(40), nullable=True))


def downgrade():
    op.drop_column("SEARCH_RESULT_INFO", "INFOHASH")
