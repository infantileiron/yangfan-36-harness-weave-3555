from collections import defaultdict

SEATS_PER_LOOM = 2

DECISION_NOW = "当班复穿"
DECISION_OVERFLOW = "候补复穿"
DECISION_KEEP = "保留织样"
DECISION_RETEST = "缺项复测"

RETEST_BUCKET = "retest"


def plan_rows(pending, probabilities, threshold):
    items = [{"row": row, "risk": float(score)} for row, score in zip(pending, probabilities)]
    return plan_scored(items, threshold)


def plan_scored(items, threshold, seats=SEATS_PER_LOOM):
    """按校准风险降序、同风险按编号排序，每台织台最多签入 seats 个过线工位。"""
    occupied = defaultdict(int)
    rows = []
    ordered = sorted(items, key=lambda item: (-item["risk"], item["row"]["sample_id"]))
    for item in ordered:
        row = item["row"]
        score = item["risk"]
        extra = item.get("extra") or {}
        loom = row["loom"]
        if score < threshold:
            decision = DECISION_KEEP
        elif occupied[loom] >= seats:
            decision = DECISION_OVERFLOW
        else:
            occupied[loom] += 1
            decision = DECISION_NOW
        rows.append(
            {
                "sample_id": row["sample_id"],
                "loom": loom,
                "risk": round(float(score), 5),
                "decision": decision,
                **extra,
            }
        )
    return rows


def project_handoff(result, approved):
    groups = defaultdict(
        lambda: {"rethread": [], "overflow": [], RETEST_BUCKET: [], "approved": []}
    )
    for row in result["rows"]:
        group = groups[row["loom"]]
        if row["decision"] == DECISION_NOW:
            group["rethread"].append(row["sample_id"])
            if row["sample_id"] in approved:
                group["approved"].append(row["sample_id"])
        elif row["decision"] == DECISION_OVERFLOW:
            group["overflow"].append(row["sample_id"])
        elif row["decision"] == DECISION_RETEST:
            # 复测样片走独立复测轨道，不占当班复穿席。
            group[RETEST_BUCKET].append(row["sample_id"])
    retests = result.get("retests")
    if retests is None:
        retests = result.get("outage", {}).get("retests", [])
    return {"rows": result["rows"], "looms": dict(groups), "retests": retests}
