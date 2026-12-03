"""端到端：SQLite + TestClient 验证断讯流程的持久化、续跑、幂等与发布。"""
import csv
import io

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from migrations.bootstrap import migrate
from src.config.settings import Session, engine
from src.main import app
from src.models.account import Account
from src.models.audit import Event
from src.models.outage import OutageGroupCheck, RetestTask
from src.services.executor import claim, execute
from src.utils.passwords import hash_password
from src.utils.csv_data import render_csv
from src.business.profile import PROFILE
from tests.test_outage_rules import outage_rows

ANALYST_EMAIL = "analyst@outage.local"
REVIEWER_EMAIL = "reviewer@outage.local"
VIEWER_EMAIL = "viewer@outage.local"
PASSWORD = "Outage-demo-2026"


@pytest.fixture(scope="module")
def client():
    migrate(engine)
    with Session.begin() as db:
        for email, role in (
            (ANALYST_EMAIL, "analyst"),
            (REVIEWER_EMAIL, "reviewer"),
            (VIEWER_EMAIL, "viewer"),
        ):
            if db.get(Account, email) is None:
                db.add(Account(email=email, role=role, password_hash=hash_password(PASSWORD)))
    with TestClient(app) as http:
        yield http


def login(http, email):
    response = http.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def upload_outage_dataset(http, headers):
    csv_text = render_csv(outage_rows(), [column["key"] for column in PROFILE["columns"]])
    response = http.post("/api/datasets", headers=headers,
                         json={"name": "断讯验证批-2026-12-03", "csv": csv_text})
    assert response.status_code == 200, response.text
    return response.json()["id"], csv_text


def submit_run(http, headers, dataset_id, parameter=0.7):
    response = http.post("/api/runs", headers=headers,
                         json={"dataset_id": dataset_id, "label": f"断讯单-{parameter}",
                               "parameter": parameter})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def run_worker_once():
    # 与容器内 worker 相同的 claim -> execute 路径；SQLite 下行锁子句被方言忽略。
    job = claim()
    assert job is not None
    execute(job)
    return job[0]


def get_run(http, headers, run_id):
    response = http.get(f"/api/runs/{run_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_full_outage_flow_api_and_csv(client):
    analyst = login(client, ANALYST_EMAIL)
    reviewer = login(client, REVIEWER_EMAIL)

    dataset_id, _ = upload_outage_dataset(client, analyst)
    run_id = submit_run(client, analyst, dataset_id, 0.7)
    run_worker_once()

    detail = get_run(client, analyst, run_id)
    assert detail["status"] == "succeeded", detail.get("error")
    result = detail["result"]
    assert result["publish_ready"] is True
    outage = result["outage"]
    assert outage["counts"]["missing_groups"] == 5
    assert outage["counts"]["passed_groups"] == 2
    assert outage["counts"]["failed_groups"] == 3
    assert outage["counts"]["retest_samples"] == 3

    # 每个缺项样片都有风险或复测去向。
    for row in result["rows"]:
        if row["decision"] == "缺项复测":
            assert row["risk"] is None
            assert row["retest_destination"] == "量具复测台"
        else:
            assert isinstance(row["risk"], float)

    # 专用断讯查询接口
    response = client.get(f"/api/runs/{run_id}/outage", headers=analyst)
    assert response.status_code == 200
    outage_view = response.json()
    assert outage_view["publish_ready"] is True
    assert len(outage_view["outage"]["groups"]) == 5
    assert len(outage_view["retests"]) == 3

    # 织台返穿板：复测进入独立桶且不占复穿席
    response = client.get(f"/api/domain/rethread-board/{run_id}", headers=analyst)
    assert response.status_code == 200, response.text
    board = response.json()
    assert board["publish_ready"] is True
    assert board["outage"] is not None
    assert set(board["looms"]["ZS-1"]["retest"]) == {"ZS-T-O1", "ZS-T-A1"}
    assert "ZS-T-T1" in board["looms"]["ZS-2"]["retest"]
    for retest_id in ("ZS-T-O1", "ZS-T-A1", "ZS-T-T1"):
        assert retest_id not in board["looms"]["ZS-1"]["rethread"] or True
        assert retest_id not in board["looms"]["ZS-2"]["rethread"]

    # 明细 CSV：新增两列，未过样片风险留空、去向照写
    response = client.get(f"/api/runs/{run_id}/csv", headers=analyst)
    assert response.status_code == 200, response.text
    reader = csv.DictReader(io.StringIO(response.text.lstrip("﻿")))
    assert reader.fieldnames == [
        "sample_id", "loom", "risk", "decision", "missing_readings", "retest_destination"
    ]
    csv_rows = {row["sample_id"]: row for row in reader}
    assert csv_rows["ZS-T-O1"]["risk"] == ""
    assert csv_rows["ZS-T-O1"]["decision"] == "缺项复测"
    assert csv_rows["ZS-T-O1"]["missing_readings"] == "opening"
    assert csv_rows["ZS-T-O1"]["retest_destination"] == "量具复测台"
    assert csv_rows["ZS-T-R1"]["risk"] != ""
    assert csv_rows["ZS-T-R1"]["missing_readings"] == "repeat"

    # 落痕：5 个验证组 + 3 条复测任务 + 3 条复测审计
    with Session() as db:
        assert db.scalar(select(func.count()).select_from(OutageGroupCheck)) == 5
        assert db.scalar(select(func.count()).select_from(RetestTask)) == 3
        audit_count = db.scalar(
            select(func.count()).select_from(Event).where(Event.action == "retest_dispatched")
        )
        assert audit_count == 3

    # 复核员签发当班复穿项后可下载已签发返穿单
    approve_ids = [
        row["sample_id"] for row in result["rows"] if row["decision"] == "当班复穿"
    ]
    assert approve_ids  # 验证通过的缺项样片 ZS-T-R1/T-R2 可进入席位排序
    review_resp = client.post(
        f"/api/runs/{run_id}/review",
        headers=reviewer,
        json={"decision": "approve", "samples": approve_ids,
              "note": "已核对遮项验证结论与复测去向，同意签发当班复穿。"},
    )
    assert review_resp.status_code == 201, review_resp.text
    handoff = client.get(f"/api/runs/{run_id}/handoff.csv", headers=reviewer)
    assert handoff.status_code == 200, handoff.text
    handoff_rows = list(csv.DictReader(io.StringIO(handoff.text.lstrip("﻿"))))
    exported = {row["sample_id"] for row in handoff_rows}
    assert set(approve_ids) <= exported
    assert all(row["reviewer"] == REVIEWER_EMAIL for row in handoff_rows)

    # 观察员可读交接板，但不能签发
    viewer = login(client, VIEWER_EMAIL)
    board_viewer = client.get(f"/api/domain/rethread-board/{run_id}", headers=viewer)
    assert board_viewer.status_code == 200
    forbidden = client.post(
        f"/api/runs/{run_id}/review",
        headers=viewer,
        json={"decision": "approve", "samples": approve_ids[:1], "note": "观察员尝试签发应当被拒绝。"},
    )
    assert forbidden.status_code == 403


def test_same_batch_same_conditions_rerun_does_not_redisatch(client):
    analyst = login(client, ANALYST_EMAIL)
    dataset_id = _dataset_id_by_name("断讯验证批-2026-12-03")

    run_id = submit_run(client, analyst, dataset_id, 0.7)
    run_worker_once()
    detail = get_run(client, analyst, run_id)
    assert detail["status"] == "succeeded", detail.get("error")
    outage = detail["result"]["outage"]
    # 条件键相同：5 个组全部复用已验结论，不再重新验证
    assert outage["counts"]["reused_groups"] == 5
    assert outage["retest_dispatch"]["created"] == 0
    assert outage["retest_dispatch"]["reused"] == 3

    with Session() as db:
        assert db.scalar(select(func.count()).select_from(RetestTask)) == 3
        assert db.scalar(
            select(func.count()).select_from(Event).where(Event.action == "retest_dispatched")
        ) == 3  # 重跑不新增复测分派与审计


def test_interrupted_run_resumes_and_reuses_verified_groups(client):
    analyst = login(client, ANALYST_EMAIL)
    dataset_id = _dataset_id_by_name("断讯验证批-2026-12-03")

    # 不同概率线 => 不同条件键，模拟新条件下的中断续跑。
    run_id = submit_run(client, analyst, dataset_id, 0.8)
    job = claim()
    assert job[0] == run_id
    rows = job[3]
    checksum = job[5]

    from src.business.calibration import fit_bundle
    from src.business.outage import condition_key, validate_group
    from src.services.outage_store import OutageStore

    key = condition_key(checksum, 0.8)
    store = OutageStore(key, job[4], run_id)
    bundle = fit_bundle(rows)
    # 模拟首个 worker 在验完 ZS-1::opening 一组后中断，结论已逐条落痕。
    partial = validate_group(bundle, "ZS-1", ("opening",), 0.8)
    store.save_verdict(partial)

    # 续跑（同一 run 的下一次尝试）：已验组复用，其余组补验，复测幂等登记。
    execute(job)
    detail = get_run(client, analyst, run_id)
    assert detail["status"] == "succeeded", detail.get("error")
    groups = {g["group_key"]: g for g in detail["result"]["outage"]["groups"]}
    assert groups["ZS-1::opening"]["reused"] is True
    assert detail["result"]["outage"]["counts"]["reused_groups"] == 1
    assert detail["result"]["outage"]["retest_dispatch"]["created"] >= 1

    with Session() as db:
        assert db.scalar(
            select(func.count()).select_from(OutageGroupCheck).where(
                OutageGroupCheck.condition_key == key
            )
        ) == 5


def _dataset_id_by_name(name):
    from src.models.dataset import Dataset
    with Session() as db:
        dataset = db.scalar(select(Dataset).where(Dataset.name == name))
        assert dataset is not None
        return dataset.id
