from datetime import datetime

from sqlalchemy import JSON, Float, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, new_id, utcnow


class OutageGroupCheck(Base):
    """缺项组合验证结论留痕。

    条件键 = 规则版本 + 数据版本校验和 + 本单概率线；同一条件下每个
    ``(织台, 缺项组合)`` 只保留一条结论，中断续跑与同条件重跑直接复用。
    """

    __tablename__ = "outage_group_checks"
    __table_args__ = (
        UniqueConstraint("condition_key", "group_key", name="uq_outage_group_condition"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    condition_key: Mapped[str] = mapped_column(String(64), index=True)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("datasets.id"), index=True)
    group_key: Mapped[str] = mapped_column(String(160))
    loom: Mapped[str] = mapped_column(String(20), index=True)
    combo: Mapped[list] = mapped_column(JSON)
    combo_label: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    threshold: Mapped[float] = mapped_column(Float)
    rule_version: Mapped[str] = mapped_column(String(40))
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class RetestTask(Base):
    """缺项验证未过样片的复测分派登记。

    同一条件键下同一产样编号只派一次；重跑命中既有登记即复用复测去向，
    不再新增复测任务或审计记录（同批同条件重跑不重复派复测）。
    """

    __tablename__ = "retest_tasks"
    __table_args__ = (
        UniqueConstraint("condition_key", "sample_id", name="uq_retest_condition_sample"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    condition_key: Mapped[str] = mapped_column(String(64), index=True)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("datasets.id"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    sample_id: Mapped[str] = mapped_column(String(120), index=True)
    loom: Mapped[str] = mapped_column(String(20))
    combo: Mapped[list] = mapped_column(JSON)
    group_key: Mapped[str] = mapped_column(String(160))
    destination: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20), default="dispatched")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
