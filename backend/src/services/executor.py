import json
import logging
import math
from datetime import timedelta

from sqlalchemy import and_, or_, select, update

from src.business import outage
from src.business.algorithm import analyze
from src.business.outage import RETEST_DECISION
from src.business.profile import PROFILE
from src.config.settings import ARTIFACTS, Session
from src.constants.workflow import Stage
from src.models.base import new_id, utcnow
from src.models.dataset import Dataset
from src.models.run import Run
from src.services.audit import record
from src.services.exports import result_keys
from src.services.outage_store import OutageStore
from src.utils.csv_data import digest, render_csv

log = logging.getLogger(__name__)
LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3


def claim():
    expired = utcnow() - LEASE
    stale = and_(Run.status == Stage.RUNNING.value, Run.started_at < expired)
    available = or_(Run.status == Stage.QUEUED.value, stale)
    with Session.begin() as db:
        exhausted = db.scalars(select(Run).where(stale, Run.attempts >= MAX_ATTEMPTS).with_for_update(skip_locked=True))
        for run in exhausted:
            run.status = Stage.FAILED.value
            run.error = "后台任务多次中断。请提交新的计算单。"
            run.finished_at = utcnow()
            record(db, "worker", "run_failed", run.id)
        run = db.scalar(
            select(Run).where(available, Run.attempts < MAX_ATTEMPTS)
            .order_by(Run.created_at, Run.id).limit(1).with_for_update(skip_locked=True)
        )
        if run is None:
            return None
        run.status = Stage.RUNNING.value
        run.lease = new_id()
        run.started_at = utcnow()
        run.attempts += 1
        dataset = db.get(Dataset, run.dataset_id)
        # 末尾两个字段为断讯续跑/幂等留痕提供数据版本与条件键；直接调用 execute 的旧测试可只传前四项。
        return run.id, run.lease, run.parameter, dataset.rows, dataset.id, dataset.checksum


def verify_result(result):
    if not result["rows"]:
        raise ValueError("当前参数没有得到可交接的结果。请检查数据并调整参数。")
    samples = set()
    chart = PROFILE["chart"]["key"]
    keys = set(result_keys())
    for row in result["rows"]:
        if not keys.issubset(row) or row["sample_id"] in samples:
            raise ValueError("算法结果包含重复样本或缺少导出列。")
        risk = row.get(chart)
        if risk is None:
            # 验证未过的缺项样片按规则不计算风险，改走复测去向。
            if row.get("decision") != RETEST_DECISION or not row.get("retest_destination"):
                raise ValueError("算法结果包含缺少风险且无复测去向的样片。")
        elif not isinstance(risk, (float, int)) or not math.isfinite(risk):
            raise ValueError("算法结果包含无效的图表数值。")
        samples.add(row["sample_id"])
    if not result.get("publish_ready", True):
        raise ValueError("缺项样片的风险与复测去向未齐备，不能发布返穿单结果。")
    json.dumps(result, ensure_ascii=False, allow_nan=False)
    return result


def execute(job):
    run_id, lease, parameter, rows = job[0], job[1], job[2], job[3]
    dataset_id = job[4] if len(job) > 4 else None
    checksum = job[5] if len(job) > 5 else None
    artifact = None
    result = None
    error = None
    try:
        batch_checksum = checksum or digest(rows)
        condition_key_value = outage.condition_key(batch_checksum, parameter)
        store = OutageStore(condition_key_value, dataset_id, run_id) if dataset_id else None
        cached = store.load_verdicts() if store is not None else {}

        def persist_verdict(verdict):
            # 每个缺项组验完即落痕；进程中断后重试只需复用已验组。
            if store is not None:
                store.save_verdict(verdict)

        result = verify_result(
            analyze(
                rows,
                parameter,
                cached=cached,
                on_verdict=persist_verdict,
                condition_key_value=condition_key_value,
            )
        )
        if store is not None:
            # 复测去向按条件键+样本编号幂等登记，同批同条件重跑不重复派复测。
            dispatch = store.ensure_retests(result["outage"]["retests"])
            result["outage"]["retest_dispatch"] = dispatch
            result["retest_dispatch"] = dispatch
        artifact = f"{run_id}-{lease}.csv"
        path = ARTIFACTS / artifact
        temporary = path.with_suffix(".tmp")
        temporary.write_text("﻿" + render_csv(result["rows"], result_keys(), protect=True), encoding="utf-8")
        temporary.replace(path)
    except ValueError as exc:
        error = str(exc)
    except Exception:
        log.exception("Run %s failed", run_id)
        error = "计算或导出失败。请检查输入并重新提交。"
    if error:
        result = None
    stage = Stage.FAILED.value if error else Stage.SUCCEEDED.value
    with Session.begin() as db:
        change = db.execute(update(Run).where(Run.id == run_id, Run.lease == lease, Run.status == Stage.RUNNING.value).values(
            status=stage, result=result, artifact=artifact if not error else None, error=error, finished_at=utcnow(),
        ))
        if change.rowcount:
            record(db, "worker", f"run_{stage}", run_id)
    if artifact and (error or not change.rowcount):
        (ARTIFACTS / artifact).unlink(missing_ok=True)
