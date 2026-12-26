"""保存 MCP 订阅写入回执。"""
from alembic import op

revision = "fe4b5c6d7e8f"
down_revision = "fd3a4b5c6d7e"
branch_labels = depends_on = None


def upgrade():
    from app.db.models import McpSubscriptionReceipt
    McpSubscriptionReceipt.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    raise RuntimeError("删除回执会丢失请求去重依据，请使用升级前的备份")
