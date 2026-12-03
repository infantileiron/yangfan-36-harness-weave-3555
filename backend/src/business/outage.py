"""量具断讯下的缺项读数处理。

规则（本单业务口径）：

1. 量具断讯时，待复穿样片缺失的读数在 CSV 中留空（解析为 ``None``），
   已实测到的读数照录，不做填补或改写。
2. 每种缺项组合按 ``(织台, 缺项组合)`` 分组，用**同台独立留出样**遮掉对应读数
   后走与缺项样片完全相同的打分路径；同台留出样必须两类真值（fault=0/1）齐全。
3. 以本单概率线（运行参数 ``risk``）统计漏判（真错综但概率低于线）：
   遮项漏判数不多于同批齐测漏判数时，该组验证通过，才为组内缺项样片计算风险；
   否则整组样片派去复测，复测样片不占当班复穿席。
4. 验证结论以 ``(数据版本校验和, 概率线, 规则版本)`` 为条件键留痕，
   中断续跑复用已验完的组；同批同条件重跑不重复派复测（持久化层负责去重）。
"""

import hashlib
import math

import numpy as np

from .handoff import DECISION_RETEST, plan_scored

MEASURE_KEYS = ("tension", "opening", "repeat")
FIELD_LABELS = {"tension": "张力", "opening": "开口", "repeat": "纹样周期"}

RULE_VERSION = "outage-mask-v1"

# 复测动作的规范文案（与 handoff.DECISION_RETEST 保持同一取值）。
RETEST_DECISION = DECISION_RETEST
RETEST_DESTINATION = "量具复测台"
RETEST_STATUS_DISPATCHED = "dispatched"

GROUP_PASSED = "passed"
GROUP_FAILED = "failed"

REASON_TRUTH_INCOMPLETE = "同台独立留出样两类真值不齐，无法按本单概率线比对漏判。"
REASON_MASK_WORSE = "遮项后本单概率线漏判多于同批齐测，缺项风险不予计算，整组派复测。"
REASON_MASK_OK = "遮项后本单概率线漏判不多于同批齐测，缺项组验证通过。"


def missing_combo(row):
    """返回样片缺失的测量字段，顺序固定为张力、开口、纹样周期。"""
    return tuple(key for key in MEASURE_KEYS if row.get(key) is None)


def combo_token(combo):
    return "+".join(combo)


def group_key(loom, combo):
    return f"{loom}::{combo_token(tuple(combo))}"


def condition_key(checksum, threshold):
    """同批（数据内容校验和）同条件（概率线 + 规则版本）的稳定键。"""
    payload = f"{RULE_VERSION}\n{checksum}\n{float(threshold):.6f}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def mask_rows(rows, combo):
    """复制样片并把指定读数遮成空值，模拟断讯缺项。"""
    masked = []
    for row in rows:
        copied = dict(row)
        for key in combo:
            copied[key] = None
        masked.append(copied)
    return masked


def score_probabilities(bundle, rows):
    """生产打分路径：含交叉校准逻辑回归，缺读按训练均值补位。"""
    return bundle.crossed_probability(rows)


def _label_counts(labels):
    return {0: int(labels.count(0)), 1: int(labels.count(1))}


def validate_group(bundle, loom, combo, threshold):
    """对一个 ``(织台, 缺项组合)`` 组做同台留出遮项验证，返回可序列化结论。"""
    combo = tuple(combo)
    key = group_key(loom, combo)
    hold = [row for row in bundle.holdout if row["loom"] == loom]
    labels = [int(row["fault"]) for row in hold]
    counts = _label_counts(labels)
    verdict = {
        "group_key": key,
        "loom": loom,
        "combo": list(combo),
        "combo_token": combo_token(combo),
        "combo_label": "、".join(FIELD_LABELS[key] for key in combo),
        "threshold": float(threshold),
        "rule_version": RULE_VERSION,
        "holdout_count": len(hold),
        "label_counts": counts,
        "status": GROUP_FAILED,
        "reason": None,
        "complete_positives": counts[1],
        "masked_positives": counts[1],
        "complete_misses": None,
        "masked_misses": None,
        "complete_miss_ids": [],
        "masked_miss_ids": [],
        "reused": False,
    }
    # 两类真值齐全是比对漏判的前提：缺任一类都无法证明遮项不增加漏判。
    if not hold or counts[0] < 1 or counts[1] < 1:
        verdict["reason"] = REASON_TRUTH_INCOMPLETE
        return verdict

    y = np.asarray(labels, dtype=int)
    positive = y == 1

    full_prob = score_probabilities(bundle, hold)
    masked_prob = score_probabilities(bundle, mask_rows(hold, combo))

    full_miss_mask = positive & (full_prob < float(threshold))
    masked_miss_mask = positive & (masked_prob < float(threshold))
    full_miss_ids = [hold[i]["sample_id"] for i in np.where(full_miss_mask)[0]]
    masked_miss_ids = [hold[i]["sample_id"] for i in np.where(masked_miss_mask)[0]]
    full_misses = int(full_miss_mask.sum())
    masked_misses = int(masked_miss_mask.sum())

    verdict.update(
        complete_misses=full_misses,
        masked_misses=masked_misses,
        complete_miss_ids=full_miss_ids,
        masked_miss_ids=masked_miss_ids,
    )
    if masked_misses <= full_misses:
        verdict["status"] = GROUP_PASSED
        verdict["reason"] = REASON_MASK_OK + (
            f"（齐测漏判 {full_misses} 条，遮项漏判 {masked_misses} 条）。"
        )
    else:
        verdict["reason"] = REASON_MASK_WORSE + (
            f"（齐测漏判 {full_misses} 条，遮项漏判 {masked_misses} 条）。"
        )
    return verdict


def _eligible_extra(row, combo, verdict):
    return {
        "missing_readings": ",".join(combo),
        "retest_destination": None,
        "group_key": group_key(row["loom"], combo) if combo else None,
        "missing_combo": list(combo),
        "validation_status": verdict["status"] if verdict is not None else None,
        "retest": False,
    }


def _retest_row(row, verdict):
    combo = tuple(verdict["combo"])
    return {
        "sample_id": row["sample_id"],
        "loom": row["loom"],
        "risk": None,
        "decision": DECISION_RETEST,
        "missing_readings": ",".join(combo),
        "retest_destination": RETEST_DESTINATION,
        "group_key": verdict["group_key"],
        "missing_combo": list(combo),
        "validation_status": verdict["status"],
        "retest": True,
        "retest_reason": verdict.get("reason"),
    }


def _retest_assignment(row, verdict):
    return {
        "sample_id": row["sample_id"],
        "loom": row["loom"],
        "combo": list(verdict["combo"]),
        "combo_label": verdict.get("combo_label"),
        "group_key": verdict["group_key"],
        "decision": DECISION_RETEST,
        "destination": RETEST_DESTINATION,
        "status": RETEST_STATUS_DISPATCHED,
        "reason": verdict.get("reason"),
    }


def evaluate_outage(rows, parameter, bundle, cached=None, on_verdict=None, condition_key_value=None):
    """执行缺项分组验证并产出最终结果行与复测分派清单。

    ``cached`` 为条件键下已持久化的 ``group_key -> 结论`` 映射，命中的组直接复用，
    不再重新遮项验证（中断续跑/同条件重跑）。``on_verdict`` 在每个新结论产生时
    立即回调，供持久化层逐条留痕。
    """
    cached = cached or {}
    pending = bundle.pending

    complete_rows = []
    groups = {}
    for row in pending:
        combo = missing_combo(row)
        if combo:
            groups.setdefault((row["loom"], combo), []).append(row)
        else:
            complete_rows.append(row)

    verdicts = []
    verdict_by_key = {}
    for loom, combo in sorted(groups, key=lambda item: (item[0], combo_token(item[1]))):
        key = group_key(loom, combo)
        if key in cached:
            verdict = dict(cached[key])
            verdict["group_key"] = key
            verdict["loom"] = loom
            verdict["combo"] = list(combo)
            verdict.setdefault("combo_token", combo_token(combo))
            verdict["reused"] = True
        else:
            verdict = validate_group(bundle, loom, combo, parameter)
            verdict["reused"] = False
            if on_verdict is not None:
                on_verdict(verdict)
        verdicts.append(verdict)
        verdict_by_key[key] = verdict

    scored_items = []
    if complete_rows:
        complete_probabilities = score_probabilities(bundle, complete_rows)
        for row, risk in zip(complete_rows, complete_probabilities):
            scored_items.append(
                {"row": row, "risk": float(risk), "extra": _eligible_extra(row, (), None)}
            )

    retest_rows = []
    retests = []
    missing_sample_count = 0
    for (loom, combo), group_rows in groups.items():
        key = group_key(loom, combo)
        verdict = verdict_by_key[key]
        missing_sample_count += len(group_rows)
        if verdict["status"] == GROUP_PASSED:
            probabilities = score_probabilities(bundle, group_rows)
            for row, risk in zip(group_rows, probabilities):
                scored_items.append(
                    {
                        "row": row,
                        "risk": float(risk),
                        "extra": _eligible_extra(row, combo, verdict),
                    }
                )
        else:
            for row in group_rows:
                retest_rows.append(_retest_row(row, verdict))
                retests.append(_retest_assignment(row, verdict))

    planned_rows = plan_scored(scored_items, float(parameter))
    retest_rows.sort(key=lambda item: (item["loom"], item["group_key"], item["sample_id"]))
    result_rows = planned_rows + retest_rows

    passed_groups = sum(1 for verdict in verdicts if verdict["status"] == GROUP_PASSED)
    failed_groups = len(verdicts) - passed_groups
    reused_groups = sum(1 for verdict in verdicts if verdict.get("reused"))
    # 发布闸门：每条待复穿样片要么已有校准风险（含验证通过的缺项组），
    # 要么已有明确复测去向（验证未过的缺项组），二者缺一不可。
    publish_ready = all(
        (isinstance(row["risk"], (int, float)) and math.isfinite(row["risk"]))
        or (row["decision"] == DECISION_RETEST and bool(row["retest_destination"]))
        for row in result_rows
    )

    report = {
        "rule_version": RULE_VERSION,
        "threshold": float(parameter),
        "condition_key": condition_key_value,
        "has_outage": bool(groups),
        "groups": verdicts,
        "retests": retests,
        "counts": {
            "missing_groups": len(verdicts),
            "passed_groups": passed_groups,
            "failed_groups": failed_groups,
            "reused_groups": reused_groups,
            "missing_samples": missing_sample_count,
            "risk_scored_samples": len(scored_items),
            "retest_samples": len(retests),
            "complete_pending_samples": len(complete_rows),
        },
        "publish_ready": publish_ready,
        "rule": (
            "缺项组合按同台独立留出样遮项验证；本单概率线漏判不多于同批齐测才计风险；"
            "未过组样片派量具复测台，不占当班复穿席；已验组留痕续用，同批同条件重跑不重复派复测。"
        ),
    }
    return {"rows": result_rows, "outage": report}
