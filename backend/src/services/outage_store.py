from sqlalchemy import select

from src.business.outage import RETEST_STATUS_DISPATCHED
from src.config.settings import Session
from src.models.outage import OutageGroupCheck, RetestTask
from src.services.audit import record


def verdict_from_model(group: OutageGroupCheck) -> dict:
    metrics = group.metrics or {}
    return {
        "group_key": group.group_key,
        "loom": group.loom,
        "combo": group.combo or [],
        "combo_token": metrics.get("combo_token"),
        "combo_label": group.combo_label,
        "threshold": group.threshold,
        "rule_version": group.rule_version,
        "holdout_count": metrics.get("holdout_count"),
        "label_counts": metrics.get("label_counts", {}),
        "status": group.status,
        "reason": group.reason,
        "complete_positives": metrics.get("complete_positives"),
        "masked_positives": metrics.get("masked_positives"),
        "complete_misses": metrics.get("complete_misses"),
        "masked_misses": metrics.get("masked_misses"),
        "complete_miss_ids": metrics.get("complete_miss_ids", []),
        "masked_miss_ids": metrics.get("masked_miss_ids", []),
    }


class OutageStore:
    """缺项验证留痕与复测分派的持久化边界。"""

    def __init__(self, condition_key: str, dataset_id: str | None, run_id: str | None):
        self.condition_key = condition_key
        self.dataset_id = dataset_id
        self.run_id = run_id

    def load_verdicts(self) -> dict[str, dict]:
        with Session() as db:
            groups = db.scalars(
                select(OutageGroupCheck).where(
                    OutageGroupCheck.condition_key == self.condition_key
                )
            ).all()
            return {group.group_key: verdict_from_model(group) for group in groups}

    def save_verdict(self, verdict: dict) -> None:
        metrics = {
            key: verdict.get(key)
            for key in (
                "combo_token",
                "holdout_count",
                "label_counts",
                "complete_positives",
                "masked_positives",
                "complete_misses",
                "masked_misses",
                "complete_miss_ids",
                "masked_miss_ids",
            )
        }
        with Session.begin() as db:
            existing = db.scalar(
                select(OutageGroupCheck).where(
                    OutageGroupCheck.condition_key == self.condition_key,
                    OutageGroupCheck.group_key == verdict["group_key"],
                )
            )
            if existing is not None:
                existing.loom = verdict["loom"]
                existing.combo = verdict.get("combo", [])
                existing.combo_label = verdict.get("combo_label")
                existing.status = verdict["status"]
                existing.reason = verdict.get("reason")
                existing.threshold = verdict["threshold"]
                existing.rule_version = verdict.get("rule_version")
                existing.metrics = metrics
                return
            db.add(
                OutageGroupCheck(
                    condition_key=self.condition_key,
                    dataset_id=self.dataset_id,
                    group_key=verdict["group_key"],
                    loom=verdict["loom"],
                    combo=verdict.get("combo", []),
                    combo_label=verdict.get("combo_label"),
                    status=verdict["status"],
                    reason=verdict.get("reason"),
                    threshold=verdict["threshold"],
                    rule_version=verdict.get("rule_version"),
                    metrics=metrics,
                )
            )

    def ensure_retests(self, retests: list[dict]) -> dict:
        """按条件键与样本编号幂等登记复测去向，返回新增/复用计数。"""
        created_samples = []
        reused = 0
        with Session.begin() as db:
            for assignment in retests:
                existing = db.scalar(
                    select(RetestTask).where(
                        RetestTask.condition_key == self.condition_key,
                        RetestTask.sample_id == assignment["sample_id"],
                    )
                )
                if existing is not None:
                    reused += 1
                    continue
                db.add(
                    RetestTask(
                        condition_key=self.condition_key,
                        dataset_id=self.dataset_id,
                        run_id=self.run_id,
                        sample_id=assignment["sample_id"],
                        loom=assignment["loom"],
                        combo=assignment.get("combo", []),
                        group_key=assignment["group_key"],
                        destination=assignment["destination"],
                        status=RETEST_STATUS_DISPATCHED,
                    )
                )
                db.flush()
                record(db, "worker", "retest_dispatched", assignment["sample_id"])
                created_samples.append(assignment["sample_id"])
        return {
            "created": len(created_samples),
            "reused": reused,
            "created_samples": created_samples,
        }

    def list_retests(self) -> list[dict]:
        with Session() as db:
            tasks = db.scalars(
                select(RetestTask)
                .where(RetestTask.condition_key == self.condition_key)
                .order_by(RetestTask.loom, RetestTask.sample_id)
            ).all()
            return [
                {
                    "sample_id": task.sample_id,
                    "loom": task.loom,
                    "combo": task.combo or [],
                    "group_key": task.group_key,
                    "destination": task.destination,
                    "status": task.status,
                    "run_id": task.run_id,
                    "created_at": task.created_at.isoformat() if task.created_at else None,
                }
                for task in tasks
            ]
