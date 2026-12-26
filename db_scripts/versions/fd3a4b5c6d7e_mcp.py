"""增加内置 MCP 和订阅观测表。"""
from alembic import op

revision = "fd3a4b5c6d7e"
down_revision = "fc2f3a4b5c6d"
branch_labels = depends_on = None


def upgrade():
    from app.db.models import McpService, McpToken, McpAudit, SubscriptionWatch
    for model in (McpService, McpToken, McpAudit, SubscriptionWatch):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    raise RuntimeError("降级会丢失令牌撤销记录和观测数据，请恢复升级前的备份")
