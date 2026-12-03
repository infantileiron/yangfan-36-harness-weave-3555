from .calibration import fit_bundle
from .outage import evaluate_outage


def analyze(rows, parameter, cached=None, on_verdict=None, condition_key_value=None):
    bundle = fit_bundle(rows)
    evaluated = evaluate_outage(
        rows,
        parameter,
        bundle,
        cached=cached,
        on_verdict=on_verdict,
        condition_key_value=condition_key_value,
    )
    result_rows = evaluated["rows"]
    outage = evaluated["outage"]
    counts = outage["counts"]
    summary = f"生成 {len(result_rows)} 条错综复穿建议。"
    if outage["has_outage"]:
        summary += (
            f"量具断讯缺项组 {counts['missing_groups']} 组"
            f"（验证通过 {counts['passed_groups']}、未过 {counts['failed_groups']}），"
            f"其中 {counts['retest_samples']} 条缺项样片派复测，"
            f"{counts['risk_scored_samples']} 条样片计入风险排序。"
        )
    return {
        "rows": result_rows,
        "summary": summary,
        "metrics": [dict(label=label, value=round(float(value), 5)) for label, value in bundle.scores.items()],
        "notes": [
            "训练、独立校准、独立留出使用分离样片。",
            "同织台超过两席的高概率样保留在候补队列。",
            "量具断讯缺读留空、实测值照录；每种缺项组合用同台独立留出样遮项验证。",
            "本单概率线遮项漏判不多于同批齐测才给该组算风险；验不过的缺项样片派量具复测台，不占当班复穿席。",
            "已验完的缺项组按批与概率线留痕，中断续跑直接复用；同批同条件重跑不重复派复测。",
            "风险与复测去向齐备后才发布返穿单结果。",
        ],
        "outage": outage,
        "retests": outage["retests"],
        "outage_groups": outage["groups"],
        "publish_ready": outage["publish_ready"],
    }
