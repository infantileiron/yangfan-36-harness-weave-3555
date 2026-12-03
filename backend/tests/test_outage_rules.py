"""量具断讯缺项处理的纯业务规则测试。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.business.algorithm import analyze
from src.business.demo import demo_rows
from src.business.handoff import project_handoff
from src.business.outage import (
    GROUP_FAILED,
    GROUP_PASSED,
    RETEST_DESTINATION,
    condition_key,
    evaluate_outage,
    missing_combo,
    validate_group,
)
from src.business.calibration import fit_bundle
from src.business.profile import PROFILE
from src.utils.csv_data import parse_csv, render_csv


def outage_rows():
    """固定种子演示批 + 若干断讯待处理样片，覆盖通过/未过/真值不齐场景。"""
    rows = demo_rows()
    rows.extend(
        [
            # 仅缺纹样周期：实验数据下各台遮 repeat 的漏判与齐测相同 -> 验证通过。
            dict(sample_id="ZS-T-R1", split="待处理", loom="ZS-1",
                 tension=10.5, opening=4.0, repeat=None, fault=None),
            dict(sample_id="ZS-T-R2", split="待处理", loom="ZS-3",
                 tension=9.5, opening=5.0, repeat=None, fault=None),
            # 缺开口：高张力窄开口的关键交叉项被遮，同台漏判增加 -> 未过。
            dict(sample_id="ZS-T-O1", split="待处理", loom="ZS-1",
                 tension=10.2, opening=None, repeat=13.0, fault=None),
            # 缺张力：ZS-2 同台遮张力后漏判增加 -> 未过。
            dict(sample_id="ZS-T-T1", split="待处理", loom="ZS-2",
                 tension=None, opening=4.5, repeat=15.0, fault=None),
            # 三项全缺 -> 未过。
            dict(sample_id="ZS-T-A1", split="待处理", loom="ZS-1",
                 tension=None, opening=None, repeat=None, fault=None),
        ]
    )
    return rows


def row_by_id(result, sample_id):
    return next(row for row in result["rows"] if row["sample_id"] == sample_id)


def test_blank_readings_parse_as_none_but_measured_values_kept():
    columns = PROFILE["columns"]
    header = ",".join(field["key"] for field in columns)
    csv_text = (
        header
        + "\n"
        # 训练/校准/留出各需满足数量门槛，这里只验证解析口径，用一条待处理样片即可。
        + "ZS-B01,待处理,ZS-1,10.5,,14,\n"
        + "ZS-B02,待处理,ZS-2,,21.0,,\n"
        + "ZS-B03,待处理,ZS-3,3.0,8.0,8.0,1\n"
    )
    rows = parse_csv(csv_text, columns)
    by_id = {row["sample_id"]: row for row in rows}
    assert by_id["ZS-B01"]["tension"] == 10.5
    assert by_id["ZS-B01"]["opening"] is None  # 缺的读数留空
    assert by_id["ZS-B01"]["repeat"] == 14.0
    assert by_id["ZS-B02"]["tension"] is None
    assert by_id["ZS-B02"]["opening"] == 21.0  # 实测值照录
    assert by_id["ZS-B03"]["fault"] == 1


def test_demo_without_outage_matches_original_decisions():
    result = analyze(demo_rows(), 0.7)
    assert result["outage"]["has_outage"] is False
    expected = {
        "ZS-P01": (0.99517, "当班复穿"),
        "ZS-P02": (0.00388, "保留织样"),
        "ZS-P03": (0.99089, "当班复穿"),
        "ZS-P04": (0.97464, "候补复穿"),
        "ZS-P05": (0.99611, "当班复穿"),
        "ZS-P06": (0.82999, "当班复穿"),
        "ZS-P07": (0.05517, "保留织样"),
    }
    for sample_id, (risk, decision) in expected.items():
        row = row_by_id(result, sample_id)
        assert row["risk"] == risk
        assert row["decision"] == decision
        assert row["missing_readings"] == ""
        assert row["retest_destination"] is None


def test_repeat_only_combo_passes_and_gets_risk():
    result = analyze(outage_rows(), 0.7)
    groups = {g["group_key"]: g for g in result["outage"]["groups"]}
    repeat_z1 = groups["ZS-1::repeat"]
    assert repeat_z1["status"] == GROUP_PASSED
    assert repeat_z1["masked_misses"] == repeat_z1["complete_misses"]
    assert repeat_z1["label_counts"] == {0: 26, 1: 14}

    row = row_by_id(result, "ZS-T-R1")
    assert row["decision"] in {"当班复穿", "候补复穿", "保留织样"}
    assert isinstance(row["risk"], float)
    assert row["retest"] is False
    assert row["retest_destination"] is None
    assert row["validation_status"] == GROUP_PASSED


def test_key_field_combo_fails_and_is_routed_to_retest_without_seat():
    result = analyze(outage_rows(), 0.7)
    groups = {g["group_key"]: g for g in result["outage"]["groups"]}
    opening_z1 = groups["ZS-1::opening"]
    assert opening_z1["status"] == GROUP_FAILED
    assert opening_z1["masked_misses"] > opening_z1["complete_misses"]

    for sample_id, group_key in (
        ("ZS-T-O1", "ZS-1::opening"),
        ("ZS-T-T1", "ZS-2::tension"),
        ("ZS-T-A1", "ZS-1::tension+opening+repeat"),
    ):
        row = row_by_id(result, sample_id)
        assert row["decision"] == "缺项复测"
        assert row["risk"] is None  # 验不过的组不算风险
        assert row["retest"] is True
        assert row["retest_destination"] == RETEST_DESTINATION
        assert row["group_key"] == group_key

    retest_ids = {item["sample_id"] for item in result["retests"]}
    assert {"ZS-T-O1", "ZS-T-T1", "ZS-T-A1"} <= retest_ids
    assert all(item["destination"] == RETEST_DESTINATION for item in result["retests"])

    board = project_handoff(result, approved=set())
    assert "ZS-T-O1" in board["looms"]["ZS-1"]["retest"]
    assert "ZS-T-T1" in board["looms"]["ZS-2"]["retest"]
    # 复测样片不进入当班复穿/候补队列
    assert "ZS-T-O1" not in board["looms"]["ZS-1"]["rethread"]
    assert "ZS-T-O1" not in board["looms"]["ZS-1"]["overflow"]
    assert result["publish_ready"] is True


def test_truth_incomplete_same_loom_holdout_fails_group():
    rows = demo_rows()
    # 把全部留出样放到 ZS-1，使 ZS-2/ZS-3 同台留出为空（两类真值不齐）。
    for row in rows:
        if row["split"] == "留出":
            row["loom"] = "ZS-1"
    rows.append(
        dict(sample_id="ZS-T-EMPTY", split="待处理", loom="ZS-2",
             tension=10.0, opening=None, repeat=12.0, fault=None)
    )
    bundle = fit_bundle(rows)
    verdict = validate_group(bundle, "ZS-2", ("opening",), 0.7)
    assert verdict["status"] == GROUP_FAILED
    assert verdict["holdout_count"] == 0
    assert "两类真值" in verdict["reason"]

    result = analyze(rows, 0.7)
    row = row_by_id(result, "ZS-T-EMPTY")
    assert row["decision"] == "缺项复测"
    assert row["retest_destination"] == RETEST_DESTINATION


def test_cached_groups_are_reused_and_results_identical():
    rows = outage_rows()
    calls = []

    def spy(verdict):
        calls.append(verdict["group_key"])

    first = analyze(rows, 0.7, on_verdict=spy)
    assert len(calls) == first["outage"]["counts"]["missing_groups"]
    cached = {group["group_key"]: group for group in first["outage"]["groups"]}

    second_calls = []
    second = analyze(
        rows, 0.7, cached=cached, on_verdict=lambda v: second_calls.append(v["group_key"])
    )
    assert second_calls == []  # 已验完的组不再验证/回调
    assert second["outage"]["counts"]["reused_groups"] == len(cached)
    assert [
        (r["sample_id"], r["risk"], r["decision"], r["retest_destination"])
        for r in second["rows"]
    ] == [
        (r["sample_id"], r["risk"], r["decision"], r["retest_destination"])
        for r in first["rows"]
    ]


def test_condition_key_changes_with_threshold_but_stable():
    checksum = "a" * 64
    key_07 = condition_key(checksum, 0.7)
    key_08 = condition_key(checksum, 0.8)
    assert key_07 != key_08
    assert condition_key(checksum, 0.7) == key_07
    assert condition_key("b" * 64, 0.7) != key_07


def test_csv_roundtrip_preserves_blank_and_measured_values():
    rows = outage_rows()
    text = render_csv(rows, [column["key"] for column in PROFILE["columns"]])
    reparsed = parse_csv(text, PROFILE["columns"])
    original = {row["sample_id"]: row for row in rows}
    for row in reparsed:
        src = original[row["sample_id"]]
        assert missing_combo(row) == missing_combo(src)
        for key in ("tension", "opening", "repeat"):
            assert row[key] == src[key] or (row[key] is None and src[key] is None)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
