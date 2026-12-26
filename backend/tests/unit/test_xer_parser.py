# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Pure unit tests for the stdlib-only P6 XER parser core."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.schedule.xer_parser import (
    XerImportOptions,
    build_wbs_tree,
    detect_decimal_separator,
    parse_xer_calendars,
    parse_xer_content,
    parse_xer_decimal,
    parse_xer_document,
    parse_xer_tables,
    sanitize_inflated_unit_prices,
    select_primary_project,
)


def _xer_table(name: str, fields: list[str], rows: list[list[str]]) -> str:
    lines = [f"%T\t{name}", "%F\t" + "\t".join(fields)]
    for row in rows:
        lines.append("%R\t" + "\t".join(row))
    return "\n".join(lines)


def _build_synthetic_xer(
    *,
    decimal_sep: str = ".",
    include_secondary_project: bool = True,
    secondary_internal_link: bool = False,
    include_inflated_price: bool = False,
    include_corrupted_calendar: bool = False,
    include_bad_dates: bool = False,
) -> str:
    def num(value: str) -> str:
        return value.replace(".", decimal_sep)

    # Excel serial 46023 = 2026-01-01 (1899-12-30 + 46023 days)
    cal_7d_sexp = (
        "(0||CalendarData()("
        "(0||DaysOfWeek()("
        "(0||1()((0||0(s|00:00|f|08:00)())))(0||2()((0||0(s|08:00|f|16:00)())))"
        "(0||3()((0||0(s|08:00|f|16:00)())))(0||4()((0||0(s|08:00|f|16:00)())))"
        "(0||5()((0||0(s|08:00|f|16:00)())))(0||6()((0||0(s|08:00|f|16:00)())))"
        "(0||7()((0||0(s|08:00|f|16:00)())))))"
        "(0||Exceptions()("
        "(0||0(d|46023)())"
        "(0||1(d|46024)((0||0(s|08:00|f|12:00)())))"
        "))))"
    ).replace(")(", ")\x7f(")

    cal_5d_night_sexp = (
        "(0||CalendarData()("
        "(0||DaysOfWeek()("
        "(0||1()())"
        "(0||2()((0||0(s|16:00|f|00:00)())))"
        "(0||3()((0||0(s|16:00|f|00:00)())))"
        "(0||4()((0||0(s|16:00|f|00:00)())))"
        "(0||5()((0||0(s|16:00|f|00:00)())))"
        "(0||6()((0||0(s|16:00|f|00:00)())))"
        "(0||7()())))))"
    )
    cal_5d_exc_sexp = cal_5d_night_sexp[:-2] + "(0||Exceptions()((0||1(d|46024)((0||0(s|08:00|f|12:00)())))))" + "))"
    cal_5d_exc_diff_sexp = (
        cal_5d_night_sexp[:-2] + "(0||Exceptions()((0||1(d|46024)((0||0(s|09:00|f|13:00)())))))" + "))"
    )

    cal_rows = [
        ["1", "Main 7d Shift", "100", "Y", num("8"), num("40"), cal_7d_sexp],
        ["2", "Site Café - 5d", "100", "N", num("8"), num("40"), cal_5d_exc_sexp],
    ]
    if include_corrupted_calendar:
        cal_rows.append(["3", "Site Caf?- 5d", "100", "N", num("8"), num("40"), cal_5d_exc_sexp])
        cal_rows.append(["4", "Site Caf?- 5d", "100", "N", num("8"), num("40"), cal_5d_exc_diff_sexp])

    proj_rows = [["100", "PRJ-MAIN", "2026-06-01 08:00", "2026-01-05 08:00", "1"]]
    if include_secondary_project:
        proj_rows.append(["200", "PRJ-EXT", "2026-06-01 08:00", "2026-01-05 08:00", "1"])

    wbs_rows = [
        ["10", "100", "", "Y", "MAIN", "Main Project Root", "1"],
        ["11", "100", "10", "N", "CIV", "Civil Works", "1"],
        ["12", "100", "11", "N", "EXC", "Excavation", "1"],
        ["13", "100", "10", "N", "EMPTY", "Unused Branch", "2"],
    ]
    if include_secondary_project:
        wbs_rows.extend(
            [
                ["20", "200", "", "Y", "EXT", "External Root", "1"],
                ["21", "200", "20", "N", "ENG", "Engineering", "1"],
            ]
        )

    task_rows = [
        # Completed task with constraint (flagged by diagnostics)
        [
            "1001",
            "100",
            "12",
            "1",
            "A100",
            "Site prep",
            "TT_Task",
            "TK_Complete",
            "CP_Phys",
            num("40.5"),
            num("0"),
            num("100"),
            "2026-01-05 08:00",
            "2026-05-10 16:00" if include_bad_dates else "2026-01-10 16:00",
            "2026-01-05 08:00",
            "2026-01-10 16:00",
            "2026-01-05 08:00",
            "2026-01-10 16:00",
            "2026-01-05 08:00",
            "2026-01-10 16:00",
            "",
            "",
            "",
            "",
            "CS_MSO",
            "2026-01-05 08:00",
            "",
            "",
            "N",
        ],
        # Active task with 100% physical, future actual date, suspend/resume order issue if enabled
        [
            "1002",
            "100",
            "12",
            "3" if include_corrupted_calendar else "2",
            "A200",
            "Bulk excavation",
            "TT_Task",
            "TK_Active",
            "CP_Phys",
            num("400"),
            num("80"),
            num("100"),
            "2026-05-01 08:00",
            "2026-07-01 08:00" if include_bad_dates else "",
            "2026-05-01 08:00",
            "2026-07-15 16:00",
            "2026-05-01 08:00",
            "2026-07-15 16:00",
            "2026-05-01 08:00",
            "2026-07-15 16:00",
            "2026-07-15 16:00",
            num("-16"),
            num("0"),
            "2026-05-10 08:00",
            "2026-05-09 08:00" if include_bad_dates else "2026-05-12 08:00",
            "CS_MSO",
            "2026-05-01 08:00",
            "",
            "",
            "Y",
        ],
        # Not-started milestone with units pct type and high float
        [
            "1003",
            "100",
            "12",
            "1",
            "M100",
            "Ready for slab",
            "TT_FinMile",
            "TK_NotStart",
            "CP_Units",
            num("0"),
            num("0"),
            num("0"),
            "",
            "",
            "2026-07-20 16:00",
            "2026-07-20 16:00",
            "2026-09-20 16:00",
            "2026-09-20 16:00",
            "2026-07-20 16:00",
            "2026-07-20 16:00",
            "",
            num("480"),
            num("160"),
            "",
            "",
            "",
            "",
            "N",
        ],
    ]
    if include_secondary_project:
        task_rows.extend(
            [
                [
                    "2001",
                    "200",
                    "21",
                    "1",
                    "E100",
                    "Issue IFC drawing",
                    "TT_Task",
                    "TK_NotStart",
                    "CP_Drtn",
                    num("80"),
                    num("40"),
                    num("0"),
                    "",
                    "",
                    "2026-06-10 08:00",
                    "2026-06-20 16:00",
                    "2026-06-10 08:00",
                    "2026-06-20 16:00",
                    "2026-06-10 08:00",
                    "2026-06-20 16:00",
                    "",
                    num("0"),
                    num("0"),
                    "",
                    "",
                    "",
                    "",
                    "N",
                ],
                [
                    "2002",
                    "200",
                    "21",
                    "1",
                    "E200",
                    "Approve vendor sub",
                    "TT_Task",
                    "TK_NotStart",
                    "CP_Drtn",
                    num("40"),
                    num("40"),
                    num("0"),
                    "",
                    "",
                    "2026-06-21 08:00",
                    "2026-06-26 16:00",
                    "2026-06-21 08:00",
                    "2026-06-26 16:00",
                    "2026-06-21 08:00",
                    "2026-06-26 16:00",
                    "",
                    num("0"),
                    num("0"),
                    "",
                    "",
                    "",
                    "",
                    "N",
                ],
            ]
        )

    pred_rows = [
        # Out-of-sequence FS link (1002 started before 1001 finish) + negative lead
        ["1002", "1001", "PR_FS", num("-8"), "100"],
        # Parallel links on (1002, 1003): PR_SS and PR_FF -> PR_SS wins deterministically
        ["1003", "1002", "PR_FF", num("8"), "100"],
        ["1003", "1002", "PR_SS", num("16"), "100"],
    ]
    if include_secondary_project:
        # Cross-project link from external task 2001 -> main task 1002
        pred_rows.append(["1002", "2001", "PR_FS", num("0"), "100"])
        if secondary_internal_link:
            pred_rows.append(["2002", "2001", "PR_FS", num("0"), "200"])

    rsrc_rows = [
        ["501", "LAB-01", "Excavation Crew", "RT_Labor"],
        ["502", "QTY-01", "Earthwork Volume", "RT_Mat"],
    ]
    curv_rows = [["701", "Bell Shape"]]
    price_val = num("2500000") if include_inflated_price else num("250")
    taskrsrc_rows = [
        # Costed resource on 1001 (cost_per_qty=250 normally, or 10,000x inflated)
        [
            "901",
            "1001",
            "501",
            "701",
            num("10"),
            num("10"),
            num("0"),
            num("0"),
            num("2500"),
            num("2500"),
            num("0"),
            num("0"),
            price_val,
        ],
        # Non-cost quantity resource on 1002 (act == target -> active 100% units diagnostic)
        [
            "902",
            "1002",
            "502",
            "",
            num("100"),
            num("100"),
            num("0"),
            num("0"),
            num("0"),
            num("0"),
            num("0"),
            num("0"),
            num("0"),
        ],
        # Costed resource on 1003 (percent_complete_type=CP_Units keeps units)
        [
            "903",
            "1003",
            "501",
            "",
            num("20"),
            num("5"),
            num("0"),
            num("15"),
            num("1000"),
            num("250"),
            num("0"),
            num("750"),
            num("50"),
        ],
    ]
    fin_dates_rows = [["1", "2026-05-01 00:00", "2026-05-31 23:59"]]
    trsrcfin_rows = [["902", "1", num("60")]]

    memotype_rows = [["1", "Constructability"]]
    taskmemo_rows = [["1002", "1", "Excavate in two lifts."]]

    # 7-level activity code hierarchy + excluded prefix dict + unused dict
    actvtype_rows = [
        ["1", "WORK_PACK", "AS_Project", "1"],
        ["2", "OLD_TAG", "AS_Global", "2"],
        ["3", "UNUSED_DICT", "AS_Global", "3"],
    ]
    actvcode_rows = [
        ["10", "1", "", "L0", "Root", "#112233", "1"],
        ["11", "1", "10", "L1", "Level 1", "", "1"],
        ["12", "1", "11", "L2", "Level 2", "", "1"],
        ["13", "1", "12", "L3", "Level 3", "", "1"],
        ["14", "1", "13", "L4", "Level 4", "", "1"],
        ["15", "1", "14", "L5", "Level 5", "", "1"],
        ["16", "1", "15", "L6", "Level 6", "", "1"],
        # Sibling collision under 15 to verify disambiguation
        ["17", "1", "15", "L6", "Level 6 Dup", "", "2"],
        ["20", "2", "", "OLD", "Legacy Tag", "", "1"],
    ]
    taskactv_rows = [
        ["1001", "1", "16"],
        ["1002", "1", "17"],
        ["1002", "2", "20"],
    ]

    udftype_rows = [
        ["1", "TASK", "CBS Code", "FT_TEXT"],
        ["2", "TASK", "Weight Score", "FT_FLOAT"],
        ["3", "TASK", "Target Handover", "FT_START_DATE"],
        ["4", "TASK", "TMP_Scratch", "FT_TEXT"],
        ["5", "TASK", "MSP Base Line Finish", "FT_END_DATE"],
        ["6", "PROJWBS", "Non-Task UDF", "FT_TEXT"],
        ["7", "TASK", "Huge Number", "FT_FLOAT"],
    ]
    udfvalue_rows = [
        ["1", "1001", "CBS-10", "", "", ""],
        ["2", "1002", "", num("12.5"), "", ""],
        ["3", "1003", "", "", "2026-08-15 00:00", ""],
        ["4", "1001", "skip-me", "", "", ""],
        ["5", "1001", "", "", "2026-09-01 00:00", ""],
        ["6", "10", "ignored-wbs-udf", "", "", ""],
        # Exceeds Numeric(18,4) -> falls back to text
        ["7", "1001", "", num("9999999999999999"), "", ""],
    ]

    sections = [
        "ERMHDR\t20.12\t2026-06-01\tProject",
        _xer_table(
            "CALENDAR",
            ["clndr_id", "clndr_name", "proj_id", "default_flag", "day_hr_cnt", "week_hr_cnt", "clndr_data"],
            cal_rows,
        ),
        _xer_table(
            "PROJECT", ["proj_id", "proj_short_name", "last_recalc_date", "plan_start_date", "clndr_id"], proj_rows
        ),
        _xer_table("SCHEDOPTIONS", ["proj_id", "sched_use_project_end_date_for_float"], [["100", "Y"]]),
        _xer_table(
            "PROJWBS",
            ["wbs_id", "proj_id", "parent_wbs_id", "proj_node_flag", "wbs_short_name", "wbs_name", "seq_num"],
            wbs_rows,
        ),
        _xer_table(
            "TASK",
            [
                "task_id",
                "proj_id",
                "wbs_id",
                "clndr_id",
                "task_code",
                "task_name",
                "task_type",
                "status_code",
                "complete_pct_type",
                "target_drtn_hr_cnt",
                "remain_drtn_hr_cnt",
                "phys_complete_pct",
                "act_start_date",
                "act_end_date",
                "early_start_date",
                "early_end_date",
                "late_start_date",
                "late_end_date",
                "target_start_date",
                "target_end_date",
                "reend_date",
                "total_float_hr_cnt",
                "free_float_hr_cnt",
                "suspend_date",
                "resume_date",
                "cstr_type",
                "cstr_date",
                "driving_path_flag",
                "unused_pad",
            ],
            task_rows,
        ),
        _xer_table("TASKPRED", ["task_id", "pred_task_id", "pred_type", "lag_hr_cnt", "proj_id"], pred_rows),
        _xer_table("RSRC", ["rsrc_id", "rsrc_short_name", "rsrc_name", "rsrc_type"], rsrc_rows),
        _xer_table("RSRCCURVDATA", ["curv_id", "curv_name"], curv_rows),
        _xer_table(
            "TASKRSRC",
            [
                "taskrsrc_id",
                "task_id",
                "rsrc_id",
                "curv_id",
                "target_qty",
                "act_reg_qty",
                "act_ot_qty",
                "remain_qty",
                "target_cost",
                "act_reg_cost",
                "act_ot_cost",
                "remain_cost",
                "cost_per_qty",
            ],
            taskrsrc_rows,
        ),
        _xer_table("FINDATES", ["fin_dates_id", "start_date", "end_date"], fin_dates_rows),
        _xer_table("TRSRCFIN", ["taskrsrc_id", "fin_dates_id", "act_qty"], trsrcfin_rows),
        _xer_table("MEMOTYPE", ["memo_type_id", "memo_type"], memotype_rows),
        _xer_table("TASKMEMO", ["task_id", "memo_type_id", "task_memo"], taskmemo_rows),
        _xer_table(
            "ACTVTYPE", ["actv_code_type_id", "actv_code_type", "actv_code_type_scope", "seq_num"], actvtype_rows
        ),
        _xer_table(
            "ACTVCODE",
            [
                "actv_code_id",
                "actv_code_type_id",
                "parent_actv_code_id",
                "short_name",
                "actv_code_name",
                "color",
                "seq_num",
            ],
            actvcode_rows,
        ),
        _xer_table("TASKACTV", ["task_id", "actv_code_type_id", "actv_code_id"], taskactv_rows),
        _xer_table("UDFTYPE", ["udf_type_id", "table_name", "udf_type_label", "logical_data_type"], udftype_rows),
        _xer_table(
            "UDFVALUE", ["udf_type_id", "fk_id", "udf_text", "udf_number", "udf_date", "udf_code_id"], udfvalue_rows
        ),
        "%E",
    ]
    return "\n".join(sections) + "\n"


@pytest.mark.unit
def test_decimal_detection_and_parsing():
    comma_tables = parse_xer_tables(_build_synthetic_xer(decimal_sep=","))
    dot_tables = parse_xer_tables(_build_synthetic_xer(decimal_sep="."))
    assert detect_decimal_separator(comma_tables) == ","
    assert detect_decimal_separator(dot_tables) == "."
    assert parse_xer_decimal("12,50") == Decimal("12.50")
    assert parse_xer_decimal("1.234,56") == Decimal("1234.56")
    assert parse_xer_decimal("1,234.56") == Decimal("1234.56")
    assert parse_xer_decimal("") is None
    assert parse_xer_decimal("NaN") is None


@pytest.mark.unit
def test_sanitize_inflated_unit_prices():
    rows = [
        {"task_id": "1", "rsrc_id": "R1", "target_qty": "10", "target_cost": "2500", "cost_per_qty": "2500000"},
        {"task_id": "2", "rsrc_id": "R2", "target_qty": "2", "target_cost": "100", "cost_per_qty": "5000000000"},
        {"task_id": "3", "rsrc_id": "R3", "target_qty": "5", "target_cost": "250", "cost_per_qty": "50"},
    ]
    fixes = sanitize_inflated_unit_prices(rows, {"1": "A1", "2": "A2", "3": "A3"})
    assert len(fixes) == 2
    assert fixes[0]["power"] == "1" and rows[0]["cost_per_qty"] == "250"
    assert fixes[1]["power"] == "2" and rows[1]["cost_per_qty"] == "50"
    assert rows[2]["cost_per_qty"] == "50"


@pytest.mark.unit
def test_calendar_sexp_mismatch_and_corrupted_dedup():
    _, tables = parse_xer_content(_build_synthetic_xer(include_corrupted_calendar=True))
    cals, alias_map, warnings = parse_xer_calendars(tables)
    assert len(cals) == 3
    cal_by_id = {c.xer_clndr_id: c for c in cals}

    c1 = cal_by_id["1"]
    assert c1.work_days == [0, 1, 2, 3, 4, 5, 6]
    assert c1.computed_week_hr_cnt == Decimal("56.00")
    assert c1.holidays == ["2026-01-01"]
    assert c1.special_shifts == {"2026-01-02": [{"start": "08:00", "finish": "12:00"}]}
    assert any("week_hr_cnt=40" in w and "total=56" in w for w in warnings)

    c2 = cal_by_id["2"]
    assert c2.work_days == [0, 1, 2, 3, 4]
    assert c2.work_hours_per_day == Decimal("8.00")  # 16:00 -> 00:00 (1440 min) = 8h
    assert c2.special_shifts == {"2026-01-02": [{"start": "08:00", "finish": "12:00"}]}
    assert alias_map["3"] == "2"
    assert alias_map["4"] == "4"
    assert any("merged into identical calendar 2" in w for w in warnings)


@pytest.mark.unit
def test_unified_primary_only_and_split_modes():
    xer = _build_synthetic_xer(include_secondary_project=True, secondary_internal_link=False)

    # Unified mode keeps cross-project link and anchors external project with 0 internal links.
    unified = parse_xer_document(xer, XerImportOptions(multi_project_mode="unified"))
    assert len(unified.bundles) == 1
    ub = unified.bundles[0]
    assert ub.primary_proj_id == "100"
    assert {a.xer_task_id for a in ub.activities} == {"1001", "1002", "1003", "2001", "2002"}
    assert any(r.pred_xer_task_id == "2001" and r.succ_xer_task_id == "1002" for r in ub.relationships)
    ext_task = next(a for a in ub.activities if a.xer_task_id == "2001")
    assert ext_task.constraint_type == "start_no_earlier"
    assert ext_task.constraint_date == "2026-06-10"
    assert ext_task.metadata.get("xer_external_anchor") is True

    # If secondary project has its own internal links, it must NOT be auto-anchored.
    xer_internal = _build_synthetic_xer(include_secondary_project=True, secondary_internal_link=True)
    unanchored = parse_xer_document(xer_internal, XerImportOptions(multi_project_mode="unified"))
    ext_un = next(a for a in unanchored.bundles[0].activities if a.xer_task_id == "2001")
    assert ext_un.constraint_type is None

    # Primary-only drops secondary tasks and stores the boundary link as external.
    prim = parse_xer_document(xer, XerImportOptions(multi_project_mode="primary_only"))
    assert len(prim.bundles) == 1
    pb = prim.bundles[0]
    assert {a.xer_task_id for a in pb.activities} == {"1001", "1002", "1003"}
    assert len(pb.external_relationships) == 1
    assert pb.external_relationships[0]["pred_xer_task_id"] == "2001"

    # Split emits one bundle per project with cross-project edges retained as external.
    split = parse_xer_document(xer, XerImportOptions(multi_project_mode="split"))
    assert len(split.bundles) == 2
    assert [b.primary_proj_id for b in split.bundles] == ["100", "200"]
    assert len(split.bundles[0].external_relationships) == 1
    assert len(split.bundles[1].external_relationships) == 1


@pytest.mark.unit
def test_parallel_relationships_fold_deterministically():
    doc = parse_xer_document(_build_synthetic_xer(include_secondary_project=False))
    bundle = doc.bundles[0]
    edge = next(r for r in bundle.relationships if r.pred_xer_task_id == "1002" and r.succ_xer_task_id == "1003")
    assert edge.relationship_type == "SS"
    assert edge.lag_days == 2
    assert edge.parallel_links == [{"type": "FF", "lag_days": 1, "lag_hr_cnt": "8"}]
    assert bundle.diagnostics["parallel_links_merged"] == 1


@pytest.mark.unit
def test_wbs_tree_rollups_and_cycle_guard():
    doc = parse_xer_document(_build_synthetic_xer(include_secondary_project=False))
    wbs_by_id = {n.xer_wbs_id: n for n in doc.bundles[0].wbs_nodes}
    assert wbs_by_id["10"].has_tasks is True
    assert wbs_by_id["12"].has_tasks is True
    assert wbs_by_id["13"].has_tasks is False
    assert wbs_by_id["12"].cost_planned == Decimal("3500.0000")
    assert wbs_by_id["10"].start_date == "2026-01-05"
    assert wbs_by_id["10"].end_date == "2026-07-20"

    # Cyclic WBS rows terminate safely without recursion errors.
    cyclic_tables = {
        "PROJWBS": [
            {"wbs_id": "A", "proj_id": "1", "parent_wbs_id": "B", "wbs_short_name": "A", "wbs_name": "Node A"},
            {"wbs_id": "B", "proj_id": "1", "parent_wbs_id": "A", "wbs_short_name": "B", "wbs_name": "Node B"},
        ]
    }
    nodes = build_wbs_tree(cyclic_tables, ["1"], [])
    assert len(nodes) == 2


@pytest.mark.unit
def test_codes_udfs_filters_and_resources():
    opts = XerImportOptions(
        exclude_code_prefixes=("OLD_",),
        exclude_udf_prefixes=("TMP_",),
        exclude_msp_baseline_udfs=True,
    )
    doc = parse_xer_document(
        _build_synthetic_xer(decimal_sep=",", include_inflated_price=True, include_corrupted_calendar=True),
        opts,
    )
    # Only WORK_PACK survives (OLD_TAG excluded by prefix, UNUSED_DICT unused).
    assert [d.name for d in doc.code_dictionaries] == ["WORK_PACK"]
    wp = doc.code_dictionaries[0]
    assert len(wp.nodes) == 8  # L0..L6 plus disambiguated sibling L6~1
    assert max(n.depth for n in wp.nodes) == 6
    assert {n.code for n in wp.nodes if n.depth == 6} == {"L6", "L6~1"}
    assert len(wp.assignments) == 2

    # UDFs: CBS Code (text), Weight Score (number), Target Handover (date), Huge Number (fallback text).
    udf_by_key = {u.key: u for u in doc.udfs}
    assert set(udf_by_key) == {"cbs_code", "weight_score", "target_handover", "huge_number"}
    assert udf_by_key["cbs_code"].value_type == "text"
    assert udf_by_key["weight_score"].value_type == "number"
    assert udf_by_key["weight_score"].values == [("1002", Decimal("12.5000"))]
    assert udf_by_key["target_handover"].value_type == "date"
    assert udf_by_key["target_handover"].values == [("1003", "2026-08-15")]
    assert udf_by_key["huge_number"].value_type == "text"
    assert doc.filtered_items_count == 3  # OLD_TAG + TMP_Scratch + MSP Base Line Finish

    # Resources, curves, memos, financial period actuals, and inflated price warning.
    acts = {a.xer_task_id: a for a in doc.bundles[0].activities}
    assert acts["1001"].cost_planned == Decimal("2500.0000")
    assert acts["1001"].resources[0]["curve_name"] == "Bell Shape"
    assert acts["1002"].cost_planned is None
    assert acts["1002"].budgeted_units == Decimal("100.0000")
    assert acts["1002"].installed_units == Decimal("100.0000")
    assert acts["1002"].metadata["xer_memos"] == [{"type": "Constructability", "text": "Excavate in two lifts."}]
    assert acts["1002"].metadata["xer_financial_periods"] == {"2026-05-01": "60.0000"}
    assert acts["1003"].percent_complete_type == "units"
    assert acts["1003"].cost_planned == Decimal("1000.0000")
    assert acts["1003"].budgeted_units == Decimal("20.0000")
    assert acts["1003"].installed_units == Decimal("5.0000")
    assert acts["1002"].xer_clndr_id == "2"  # Corrupted calendar 3 remapped to 2
    assert any("inflated by powers of 10,000" in w for w in doc.warnings)


@pytest.mark.unit
def test_diagnostics_and_edge_cases():
    doc = parse_xer_document(
        _build_synthetic_xer(include_secondary_project=False, include_bad_dates=True),
        XerImportOptions(),
    )
    diag = doc.bundles[0].diagnostics
    assert diag["total_tasks"] == 3
    assert diag["incomplete_tasks"] == 2
    assert diag["completed_tasks"] == 1
    assert diag["parallel_links_merged"] == 1
    assert diag["leads_count"] == 1
    assert diag["positive_lags_count"] == 1
    assert diag["hard_constraints_count"] == 1
    assert diag["constraints_on_completed_count"] == 1
    assert diag["active_100_physical_count"] == 1
    assert diag["active_100_units_count"] == 1
    assert diag["out_of_sequence_links"] == 1
    assert diag["high_float_count"] == 1
    assert diag["negative_float_count"] == 1
    assert diag["high_duration_count"] == 1
    assert diag["date_order_issues_count"] >= 1
    assert diag["future_actuals_count"] == 1

    # Explicit primary project override & empty file handling.
    _, tables = parse_xer_content(_build_synthetic_xer(include_secondary_project=True))
    assert select_primary_project(tables, "200") == "200"
    empty_doc = parse_xer_document("ERMHDR\t20.12\n%E\n")
    assert empty_doc.bundles == []
    assert empty_doc.primary_proj_id == ""


@pytest.mark.unit
def test_minimal_xer_without_project_and_root_skipping():
    minimal = "\n".join(
        [
            "ERMHDR\t19.12",
            "%T\tPROJWBS",
            "%F\twbs_id\tproj_node_flag\tparent_wbs_id\twbs_short_name\twbs_name\tseq_num",
            "%R\t100\tY\t\tTWR\tTower\t0",
            "%R\t101\tN\t100\tSTR\tStructure\t1",
            "%R\t102\tN\t101\tFND\tFoundations\t1",
            "%T\tTASK",
            "%F\ttask_id\ttask_code\twbs_id\ttask_name\ttarget_start_date\ttarget_end_date\ttarget_drtn_hr_cnt\ttask_type",
            "%R\t501\tA1000\t102\tExcavation\t2026-05-04 08:00\t2026-05-08 17:00\t40\tTT_Task",
            "%E",
        ]
    )
    doc = parse_xer_document(minimal, XerImportOptions(multi_project_mode="primary_only"))
    assert len(doc.bundles) == 1
    assert doc.warnings == []
    bundle = doc.bundles[0]
    wbs_by_id = {n.xer_wbs_id: n for n in bundle.wbs_nodes}
    assert wbs_by_id["100"].metadata["is_proj_node"] is True
    assert wbs_by_id["101"].code == "STR"
    assert wbs_by_id["102"].code == "STR.FND"
    assert bundle.activities[0].wbs_code == "STR.FND"


@pytest.mark.unit
def test_export_flag_primary_skipped_warning_and_html_memo_resources():
    xer = "\n".join(
        [
            "ERMHDR\t19.12",
            "%T\tPROJECT",
            "%F\tproj_id\tproj_short_name\texport_flag\tplan_start_date",
            "%R\t7\tSITE-A\tN\t2026-03-02 08:00",
            "%R\t8\tSITE-B\tY\t2026-04-06 08:00",
            "%T\tTASK",
            "%F\ttask_id\tproj_id\ttask_code\ttask_name\ttarget_start_date\ttarget_drtn_hr_cnt",
            "%R\t1\t7\tA1\tOther site\t2026-03-02 08:00\t8",
            "%R\t2\t8\tB1\tPour\t2026-04-08 08:00\t24",
            "%R\t3\t8\tB2\tCure\t\t16",
            "%T\tTASKPRED",
            "%F\ttask_pred_id\ttask_id\tpred_task_id",
            "%R\t1\t3\t2",
            "%R\t2\t2\t1",
            "%T\tRSRC",
            "%F\trsrc_id\trsrc_name\trsrc_type",
            "%R\t40\tConcrete gang\tRT_Labor",
            "%R\t41\tPump\tRT_Equip",
            "%T\tTASKRSRC",
            "%F\ttaskrsrc_id\ttask_id\tproj_id\trsrc_id\ttarget_qty_per_hr\ttarget_qty\ttarget_cost",
            "%R\t1\t2\t8\t40\t2\t48\t1800",
            "%R\t2\t2\t8\t41\t1\t8\t950.5",
            "%R\t3\t3\t8\t99\t\t\t",
            "%T\tTASKMEMO",
            "%F\tmemo_id\ttask_id\tproj_id\ttask_memo",
            "%R\t1\t2\t8\t<html><body><p>Pour &amp; vibrate</p><br>night shift</body></html>",
            "%E",
        ]
    )
    doc = parse_xer_document(xer, XerImportOptions(multi_project_mode="primary_only"))
    assert doc.primary_proj_id == "8"
    assert doc.resources_count == 3
    assert doc.resource_assignments_count == 3
    joined = " ".join(doc.warnings)
    assert "SITE-A" in joined and "1 links" in joined and "missing from RSRC" in joined
    acts = {a.name: a for a in doc.bundles[0].activities}
    assert (acts["Pour"].start_date, acts["Pour"].end_date) == ("2026-04-08", "2026-04-10")
    assert (acts["Cure"].start_date, acts["Cure"].end_date) == ("2026-04-06", "2026-04-07")
    assert acts["Pour"].description == "Pour & vibrate\nnight shift"
    assert [(r["name"], r["type"], r["allocation_pct"]) for r in acts["Pour"].resources] == [
        ("Concrete gang", "labor", 200.0),
        ("Pump", "equipment", 100.0),
    ]
    assert acts["Pour"].cost_planned == Decimal("2750.5000")
    assert len(acts["Pour"].metadata["xer_assignments"]) == 2


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule", "lag_hours", "expected_days", "expected_elapsed"),
    [
        ("rcal_Predecessor", "40", 5, False),
        ("rcal_Successor", "40", 4, False),
        ("rcal_ProjDefault", "40", 4, False),
        ("rcal_24Hour", "72", 3, True),
    ],
)
def test_lag_calendar_rules_and_day_hr_cnt_precedence(
    rule: str, lag_hours: str, expected_days: int, expected_elapsed: bool
):
    clndr = (
        "(0||CalendarData()((0||DaysOfWeek()((0||1()())"
        + "".join(f"(0||{d}()((0||0(s|08:00|f|12:00)())(0||1(s|13:00|f|17:00)())))" for d in range(2, 7))
        + "(0||7()()))(0||Exceptions()())))"
    )
    xer = "\n".join(
        [
            "ERMHDR\t19.12",
            "%T\tPROJECT",
            "%F\tproj_id\tproj_short_name\texport_flag\tplan_start_date\tclndr_id\tsched_calendar_on_relationship_lag",
            f"%R\t40\tLAGS\tY\t2026-05-04 08:00\t6\t{rule}",
            "%T\tCALENDAR",
            "%F\tclndr_id\tdefault_flag\tclndr_name\tday_hr_cnt\tclndr_data",
            f"%R\t5\tN\tEight hour week\t8\t{clndr}",
            f"%R\t6\tY\tTen hour week\t10\t{clndr}",
            "%T\tTASK",
            "%F\ttask_id\tproj_id\tclndr_id\ttask_code\ttask_name\ttask_type\ttarget_drtn_hr_cnt\ttarget_start_date\ttarget_end_date",
            "%R\t800\t40\t5\tL100\tPour\tTT_Task\t8\t2026-05-04 08:00\t2026-05-04 17:00",
            "%R\t801\t40\t6\tL110\tStrip\tTT_Task\t10\t2026-05-11 08:00\t2026-05-11 18:00",
            "%T\tTASKPRED",
            "%F\ttask_pred_id\ttask_id\tpred_task_id\tproj_id\tpred_proj_id\tpred_type\tlag_hr_cnt",
            f"%R\t1\t801\t800\t40\t40\tPR_FS\t{lag_hours}",
            "%E",
        ]
    )
    doc = parse_xer_document(xer, XerImportOptions(multi_project_mode="primary_only"))
    rel = doc.bundles[0].relationships[0]
    assert rel.lag_days == expected_days
    assert (rel.metadata.get("lag_format") == "elapsed") is expected_elapsed


@pytest.mark.unit
def test_no_dates_anywhere_flags_error_metadata():
    xer = "\n".join(
        [
            "ERMHDR\t19.12",
            "%T\tTASK",
            "%F\ttask_id\ttask_code\ttask_name\ttarget_drtn_hr_cnt",
            "%R\t1\tA1\tUndated\t8",
            "%E",
        ]
    )
    doc = parse_xer_document(xer)
    assert doc.bundles[0].metadata["no_dates_error"] is True
