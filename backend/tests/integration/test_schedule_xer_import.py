# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Integration tests for full P6 XER schedule import over HTTP."""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

IMPORT_XER_URL = "/api/v1/schedule/schedule/import/xer/"


def _xer_table(name: str, fields: list[str], rows: list[list[str]]) -> str:
    lines = [f"%T\t{name}", "%F\t" + "\t".join(fields)]
    for row in rows:
        lines.append("%R\t" + "\t".join(row))
    return "\n".join(lines)


def _synthetic_multi_project_xer() -> bytes:
    cal_sexp = (
        "(0||CalendarData()("
        "(0||DaysOfWeek()("
        "(0||1()())"
        "(0||2()((0||0(s|08:00|f|16:00)())))"
        "(0||3()((0||0(s|08:00|f|16:00)())))"
        "(0||4()((0||0(s|08:00|f|16:00)())))"
        "(0||5()((0||0(s|08:00|f|16:00)())))"
        "(0||6()((0||0(s|08:00|f|16:00)())))"
        "(0||7()())))))"
    )
    sections = [
        "ERMHDR\t20.12\t2026-06-01\tProject",
        _xer_table(
            "CALENDAR",
            ["clndr_id", "clndr_name", "proj_id", "default_flag", "day_hr_cnt", "week_hr_cnt", "clndr_data"],
            [["1", "Standard 5d", "100", "Y", "8", "40", cal_sexp]],
        ),
        _xer_table(
            "PROJECT",
            ["proj_id", "proj_short_name", "last_recalc_date", "plan_start_date", "clndr_id"],
            [
                ["100", "SYN-MAIN", "2026-06-01 08:00", "2026-05-01 08:00", "1"],
                ["200", "SYN-EXT", "2026-06-01 08:00", "2026-05-01 08:00", "1"],
            ],
        ),
        _xer_table(
            "PROJWBS",
            ["wbs_id", "proj_id", "parent_wbs_id", "proj_node_flag", "wbs_short_name", "wbs_name", "seq_num"],
            [
                ["10", "100", "", "Y", "MAIN", "Main Root", "1"],
                ["11", "100", "10", "N", "CIV", "Civil", "1"],
                ["20", "200", "", "Y", "EXT", "External Root", "1"],
            ],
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
                "early_start_date",
                "early_end_date",
                "target_start_date",
                "target_end_date",
            ],
            [
                [
                    "1001",
                    "100",
                    "11",
                    "1",
                    "M10",
                    "Excavation",
                    "TT_Task",
                    "TK_NotStart",
                    "CP_Phys",
                    "40",
                    "40",
                    "0",
                    "2026-06-02 08:00",
                    "2026-06-08 16:00",
                    "2026-06-02 08:00",
                    "2026-06-08 16:00",
                ],
                [
                    "1002",
                    "100",
                    "11",
                    "1",
                    "M20",
                    "Foundation",
                    "TT_Task",
                    "TK_NotStart",
                    "CP_Phys",
                    "80",
                    "80",
                    "0",
                    "2026-06-09 08:00",
                    "2026-06-22 16:00",
                    "2026-06-09 08:00",
                    "2026-06-22 16:00",
                ],
                [
                    "2001",
                    "200",
                    "20",
                    "1",
                    "E10",
                    "IFC Drawing",
                    "TT_Task",
                    "TK_NotStart",
                    "CP_Drtn",
                    "16",
                    "16",
                    "0",
                    "2026-06-01 08:00",
                    "2026-06-02 16:00",
                    "2026-06-01 08:00",
                    "2026-06-02 16:00",
                ],
            ],
        ),
        _xer_table(
            "TASKPRED",
            ["task_id", "pred_task_id", "pred_type", "lag_hr_cnt", "proj_id"],
            [
                ["1002", "1001", "PR_FS", "0", "100"],
                ["1002", "1001", "PR_SS", "8", "100"],
                ["1001", "2001", "PR_FS", "0", "100"],
            ],
        ),
        _xer_table(
            "ACTVTYPE",
            ["actv_code_type_id", "actv_code_type", "actv_code_type_scope", "seq_num"],
            [["1", "DISCIPLINE", "AS_Project", "1"]],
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
            [
                ["10", "1", "", "CIV", "Civil", "#0071e3", "1"],
                ["11", "1", "10", "FND", "Foundations", "", "1"],
            ],
        ),
        _xer_table("TASKACTV", ["task_id", "actv_code_type_id", "actv_code_id"], [["1002", "1", "11"]]),
        _xer_table(
            "UDFTYPE",
            ["udf_type_id", "table_name", "udf_type_label", "logical_data_type"],
            [
                ["1", "TASK", "CBS Code", "FT_TEXT"],
                ["2", "TASK", "LEGACY_Note", "FT_TEXT"],
            ],
        ),
        _xer_table(
            "UDFVALUE",
            ["udf_type_id", "fk_id", "udf_text", "udf_number", "udf_date", "udf_code_id"],
            [
                ["1", "1001", "CBS-01", "", "", ""],
                ["2", "1001", "skip", "", "", ""],
            ],
        ),
        "%E",
    ]
    return ("\n".join(sections) + "\n").encode("utf-8")


@pytest_asyncio.fixture(scope="module")
async def app_instance():
    from app.config import get_settings

    get_settings.cache_clear()

    from app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        from app.database import Base, engine
        from app.modules.schedule import models as _schedule_models  # noqa: F401

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield app


@pytest_asyncio.fixture(scope="module")
async def http_client(app_instance):
    transport = ASGITransport(app=app_instance)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _editor(client: AsyncClient, tag: str) -> dict[str, str]:
    from sqlalchemy import update

    from app.database import async_session_factory
    from app.modules.users.models import User

    email = f"{tag}-{uuid.uuid4().hex[:8]}@schedule-xer.io"
    password = f"ScheduleXer{uuid.uuid4().hex[:6]}9"
    reg = await client.post(
        "/api/v1/users/auth/register",
        json={"email": email, "password": password, "full_name": f"Tenant {tag}"},
    )
    assert reg.status_code in (200, 201), reg.text
    async with async_session_factory() as s:
        await s.execute(update(User).where(User.email == email.lower()).values(role="editor", is_active=True))
        await s.commit()
    login = await client.post("/api/v1/users/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _create_project_and_schedule(client: AsyncClient, headers: dict[str, str]) -> tuple[str, str]:
    proj = await client.post(
        "/api/v1/projects/",
        json={"name": f"XER Project {uuid.uuid4().hex[:6]}", "currency": "USD"},
        headers=headers,
    )
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["id"]
    sched = await client.post(
        "/api/v1/schedule/schedules/",
        json={"project_id": project_id, "name": "Master Schedule", "schedule_type": "master"},
        headers=headers,
    )
    assert sched.status_code == 201, sched.text
    return project_id, sched.json()["id"]


@pytest.mark.asyncio
async def test_import_xer_unified_replace_and_split(http_client):
    from sqlalchemy import func, select

    from app.database import async_session_factory
    from app.modules.projects.models import ProjectWBS
    from app.modules.schedule.codes_models import CodeAssignment, CodeDictionary, ScheduleUdf, ScheduleUdfValue
    from app.modules.schedule.models import Activity, Schedule, ScheduleRelationship

    headers = await _editor(http_client, "xer-owner")
    project_id, schedule_id = await _create_project_and_schedule(http_client, headers)
    xer_bytes = _synthetic_multi_project_xer()

    # Unified import persists WBS, summary activities, tasks, folded links, codes, and filtered UDFs.
    resp = await http_client.post(
        IMPORT_XER_URL,
        params={"schedule_id": schedule_id, "multi_project_mode": "unified", "exclude_udf_prefixes": "LEGACY_"},
        files={"file": ("synthetic.xer", xer_bytes, "application/octet-stream")},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["activities_imported"] == 6  # 3 WBS summaries + 3 leaf tasks
    assert body["summary_activities_imported"] == 3
    assert body["source_document_id"] is not None
    assert body["wbs_nodes_imported"] == 3
    assert body["relationships_imported"] == 2
    assert body["parallel_relationships_merged"] == 1
    assert body["code_dictionaries_imported"] == 1
    assert body["code_values_imported"] == 2
    assert body["code_assignments_imported"] == 1
    assert body["udfs_imported"] == 1
    assert body["udf_values_imported"] == 1
    assert body["filtered_items_count"] == 1
    assert body["data_date"] == "2026-06-01"
    assert body["secondary_schedule_ids"] == []

    # Idempotent re-import with replace_existing keeps counts exact without duplicating rows.
    rep = await http_client.post(
        IMPORT_XER_URL,
        params={
            "schedule_id": schedule_id,
            "multi_project_mode": "unified",
            "exclude_udf_prefixes": "LEGACY_",
            "replace_existing": "true",
        },
        files={"file": ("synthetic.xer", xer_bytes, "application/octet-stream")},
        headers=headers,
    )
    assert rep.status_code == 201, rep.text

    pid = uuid.UUID(project_id)
    sid = uuid.UUID(schedule_id)
    async with async_session_factory() as s:
        act_count = (
            await s.execute(select(func.count()).select_from(Activity).where(Activity.schedule_id == sid))
        ).scalar_one()
        rel_count = (
            await s.execute(
                select(func.count()).select_from(ScheduleRelationship).where(ScheduleRelationship.schedule_id == sid)
            )
        ).scalar_one()
        wbs_count = (
            await s.execute(select(func.count()).select_from(ProjectWBS).where(ProjectWBS.project_id == pid))
        ).scalar_one()
        dict_count = (
            await s.execute(select(func.count()).select_from(CodeDictionary).where(CodeDictionary.project_id == pid))
        ).scalar_one()
        udf_count = (
            await s.execute(select(func.count()).select_from(ScheduleUdf).where(ScheduleUdf.project_id == pid))
        ).scalar_one()
        act_ids = select(Activity.id).where(Activity.schedule_id == sid).scalar_subquery()
        ca_count = (
            await s.execute(
                select(func.count()).select_from(CodeAssignment).where(CodeAssignment.activity_id.in_(act_ids))
            )
        ).scalar_one()
        uv_count = (
            await s.execute(
                select(func.count()).select_from(ScheduleUdfValue).where(ScheduleUdfValue.activity_id.in_(act_ids))
            )
        ).scalar_one()
        sched = (await s.execute(select(Schedule).where(Schedule.id == sid))).scalar_one()

    assert act_count == 6  # 3 WBS summaries + 3 leaf tasks
    assert rel_count == 2
    assert wbs_count == 3
    assert dict_count == 1
    assert udf_count == 1
    assert ca_count == 1
    assert uv_count == 1
    assert sched.data_date == "2026-06-01"

    # Split mode creates a secondary sibling Schedule and retains cross-project link metadata.
    _, split_sched_id = await _create_project_and_schedule(http_client, headers)
    split_resp = await http_client.post(
        IMPORT_XER_URL,
        params={"schedule_id": split_sched_id, "multi_project_mode": "split", "exclude_udf_prefixes": "LEGACY_"},
        files={"file": ("synthetic.xer", xer_bytes, "application/octet-stream")},
        headers=headers,
    )
    assert split_resp.status_code == 201, split_resp.text
    split_body = split_resp.json()
    assert len(split_body["secondary_schedule_ids"]) == 1
    async with async_session_factory() as s:
        primary_sched = (await s.execute(select(Schedule).where(Schedule.id == uuid.UUID(split_sched_id)))).scalar_one()
    assert len((primary_sched.metadata_ or {}).get("external_xer_relationships", [])) == 1


@pytest.mark.asyncio
@pytest.mark.tenant_isolation
async def test_import_xer_rejects_cross_tenant_schedule(http_client):
    owner = await _editor(http_client, "xer-a")
    other = await _editor(http_client, "xer-b")
    _, schedule_id = await _create_project_and_schedule(http_client, owner)

    resp = await http_client.post(
        IMPORT_XER_URL,
        params={"schedule_id": schedule_id},
        files={"file": ("synthetic.xer", _synthetic_multi_project_xer(), "application/octet-stream")},
        headers=other,
    )
    assert resp.status_code == 404, resp.text
