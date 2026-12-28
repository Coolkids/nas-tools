"""独立保存识别用量，导入仍可读取的历史统计。"""
import json

import sqlalchemy as sa
from alembic import op

revision = "a1607e8f9012"
down_revision = "ff5c6d7e8f90"
branch_labels = depends_on = None


def upgrade():
    from app.db.models import RECOGNITIONTRACE, RECOGNITIONUSAGE

    connection = op.get_bind()
    usage = RECOGNITIONUSAGE.__table__
    trace = RECOGNITIONTRACE.__table__.c
    usage.create(connection, checkfirst=True)
    if not sa.inspect(connection).has_table(RECOGNITIONTRACE.__tablename__):
        return
    # 按主键分批导入，升级中断后可跳过已写入的历史请求。
    cursor = ""
    while True:
        rows = connection.execute(sa.select(trace.REQUEST_ID, trace.STARTED_AT, trace.INPUT, trace.OUTCOME)
            .where(trace.REQUEST_ID > cursor, trace.OUTCOME.is_not(None))
            .order_by(trace.REQUEST_ID).limit(100)).all()
        if not rows:
            break
        cursor = rows[-1][0]
        batch = []
        for request_id, started, payload, outcome in rows:
            data = (json.loads(outcome) or {}).get("llm_usage")
            if not data or data.get("api_calls") == 0:
                continue
            actor = (json.loads(payload or "{}") or {}).get("actor_id", "0")
            batch.append({"CALL_ID": "legacy-" + request_id, "ACTOR_ID": str(actor),
                          "RECORDED_AT": started, "USAGE_DATA": json.dumps(data)})
        if batch:
            existing = set(connection.execute(sa.select(usage.c.CALL_ID).where(
                usage.c.CALL_ID.in_([item["CALL_ID"] for item in batch]))).scalars())
            pending = [item for item in batch if item["CALL_ID"] not in existing]
            if pending:
                connection.execute(usage.insert(), pending)


def downgrade():
    raise RuntimeError("降级会丢失独立保存的 Token 用量，请恢复升级前的备份")
