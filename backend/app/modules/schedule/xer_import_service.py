# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Async batch ORM persistence service for full P6 XER schedule imports.

Delegates all XER parsing, calendar reconciliation, WBS rollups, relationship
folding, code/UDF filtering, and diagnostics to :mod:`app.modules.schedule.xer_parser`,
then writes everything to PostgreSQL in memory-linked batches of 1,000 rows so
large multi-project schedules import cleanly without N+1 queries.

Cross-module note: ``oe_schedule`` only declares a dependency on ``oe_projects``
in its manifest, so :class:`app.modules.schedule_advanced.models.Calendar` is
imported lazily inside a helper with graceful degradation when absent.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import t
from app.modules.projects.models import ProjectWBS
from app.modules.schedule.autolink import offer_autolink
from app.modules.schedule.codes_models import (
    CodeAssignment,
    CodeDictionary,
    CodeValue,
    ScheduleUdf,
    ScheduleUdfValue,
)
from app.modules.schedule.codes_valuecoerce import coerce_udf_value
from app.modules.schedule.import_source import ImportSourceService
from app.modules.schedule.models import (
    Activity,
    EacScheduleLink,
    Schedule,
    ScheduleProgressEntry,
    ScheduleRelationship,
    WorkOrder,
)
from app.modules.schedule.progress_models import ProgressStep
from app.modules.schedule.schemas import ImportResult
from app.modules.schedule.service import ScheduleService, compute_duration, end_from_working_days
from app.modules.schedule.xer_encoding import decode_xer
from app.modules.schedule.xer_parser import (
    ParsedXerCalendar,
    ParsedXerCodeDictionary,
    ParsedXerScheduleBundle,
    ParsedXerUdf,
    ParsedXerWbsNode,
    XerImportOptions,
    parse_xer_document,
)

logger = logging.getLogger(__name__)

_BATCH_SIZE = 1000


def _to_uuid(raw: str | None) -> uuid.UUID | None:
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError, AttributeError):
        return None


async def _flush_batches(session: AsyncSession, rows: list[Any], batch_size: int = _BATCH_SIZE) -> None:
    for start in range(0, len(rows), batch_size):
        chunk = rows[start : start + batch_size]
        if chunk:
            session.add_all(chunk)
            await session.flush()


class XerImportService:
    """Persist a parsed P6 XER document into existing ERP schedule tables."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.base = ScheduleService(session)

    async def import_xer_bytes(
        self,
        schedule_id: uuid.UUID,
        raw_bytes: bytes,
        user_id: str | None = None,
        options: XerImportOptions | None = None,
        *,
        filename: str = "",
        replace_existing: bool = False,
    ) -> ImportResult:
        """Decode, parse, and persist an uploaded XER file into ``schedule_id``.

        Caller must have already verified user access to ``schedule_id``.

        Args:
            schedule_id: Primary target schedule UUID.
            raw_bytes: Raw uploaded file bytes.
            user_id: Acting user UUID string for audit fields on new schedules.
            options: Parsing and filtering configuration.
            replace_existing: When True, remove existing activities and links
                from ``schedule_id`` before inserting the imported data.

        Returns:
            Enriched :class:`ImportResult` with per-entity counts, diagnostics,
            and any non-blocking warnings.
        """
        opts = options or XerImportOptions()
        content, code_page = decode_xer(raw_bytes)
        warnings: list[str] = []
        if code_page not in ("utf-8", "utf-8-sig"):
            warnings.append(
                f"File carries no encoding declaration; read as {code_page}. "
                "Check activity names if this differs from the exporting machine code page."
            )

        target_schedule = await self.base.get_schedule(schedule_id)
        project_id = target_schedule.project_id
        project_region = await self.base.resolve_project_region(project_id)

        def _duration_of(start_iso: str, end_iso: str) -> int:
            return compute_duration(start_iso, end_iso, project_region)

        def _end_date_fn(start_iso: str, duration_days: int) -> str:
            return end_from_working_days(start_iso, duration_days, _duration_of)

        doc = parse_xer_document(content, opts, end_date_fn=_end_date_fn)
        warnings.extend(doc.warnings)

        if not doc.bundles or not any(b.activities for b in doc.bundles):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No TASK table found in XER file")
        if any(b.metadata.get("no_dates_error") for b in doc.bundles):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=t("schedule.errors.xer_no_task_dates"))

        if replace_existing:
            await self._clear_schedule_contents(schedule_id)

        cal_id_map, calendars_imported, cal_summary = await self._upsert_calendars(
            project_id, doc.calendars, doc.calendar_alias_map
        )

        wbs_nodes_imported = 0
        if opts.sync_project_wbs:
            all_wbs = [n for b in doc.bundles for n in b.wbs_nodes if n.has_tasks]
            wbs_nodes_imported = await self._upsert_project_wbs(project_id, all_wbs)

        code_dicts_imported = 0
        code_values_imported = 0
        code_dict_uuid_map: dict[str, uuid.UUID] = {}
        code_val_uuid_map: dict[str, uuid.UUID] = {}
        if opts.import_codes and doc.code_dictionaries:
            (
                code_dicts_imported,
                code_values_imported,
                code_dict_uuid_map,
                code_val_uuid_map,
            ) = await self._upsert_code_dictionaries(project_id, doc.code_dictionaries)

        udfs_imported = 0
        udf_meta_map: dict[str, tuple[uuid.UUID, str]] = {}
        if opts.import_udfs and doc.udfs:
            udfs_imported, udf_meta_map = await self._upsert_udfs(project_id, doc.udfs)

        total_activities = 0
        total_summaries = 0
        total_rels = 0
        total_parallel = 0
        total_code_assigns = 0
        total_udf_values = 0
        secondary_schedule_ids: list[uuid.UUID] = []
        primary_created_ids: list[uuid.UUID] = []
        primary_data_date: str | None = None
        primary_diagnostics: dict[str, Any] = {}

        # Pre-index assignments by task id for O(1) lookup per bundle.
        code_assigns_by_task: dict[str, list[tuple[uuid.UUID, uuid.UUID]]] = defaultdict(list)
        for cdict in doc.code_dictionaries:
            did = code_dict_uuid_map.get(cdict.xer_type_id)
            if did is None:
                continue
            for xer_tid, xer_cid in cdict.assignments:
                vid = code_val_uuid_map.get(xer_cid)
                if vid is not None:
                    code_assigns_by_task[xer_tid].append((did, vid))

        udf_vals_by_task: dict[str, list[tuple[uuid.UUID, str, Any]]] = defaultdict(list)
        for udf in doc.udfs:
            entry = udf_meta_map.get(udf.xer_udf_type_id)
            if entry is None:
                continue
            uid, vtype = entry
            for xer_tid, raw_val in udf.values:
                udf_vals_by_task[xer_tid].append((uid, vtype, raw_val))

        for b_idx, bundle in enumerate(doc.bundles):
            if b_idx == 0:
                sched = target_schedule
                primary_data_date = bundle.data_date
                primary_diagnostics = bundle.diagnostics
            else:
                sched = Schedule(
                    id=uuid.uuid4(),
                    project_id=project_id,
                    name=bundle.name,
                    schedule_type="master",
                    description=f"Imported secondary XER subproject ({bundle.primary_proj_id})",
                    start_date=bundle.start_date,
                    end_date=bundle.end_date,
                    status="draft",
                    data_date=bundle.data_date,
                    created_by=_to_uuid(user_id),
                    metadata_={},
                )
                self.session.add(sched)
                await self.session.flush()
                secondary_schedule_ids.append(sched.id)

            act_cnt, sum_cnt, rel_cnt, ca_cnt, uv_cnt, created_ids = await self._persist_bundle(
                schedule=sched,
                bundle=bundle,
                cal_id_map=cal_id_map,
                cal_summary=cal_summary,
                raw_rsrc_rows=doc.raw_rsrc_rows,
                include_wbs_summaries=opts.include_wbs_summaries,
                code_assigns_by_task=code_assigns_by_task,
                udf_vals_by_task=udf_vals_by_task,
                replace_dates=(b_idx > 0 or replace_existing),
            )
            if b_idx == 0:
                primary_created_ids = created_ids
            total_activities += act_cnt
            total_summaries += sum_cnt
            total_rels += rel_cnt
            total_parallel += int(bundle.metadata.get("parallel_relationships_merged", 0))
            total_code_assigns += ca_cnt
            total_udf_values += uv_cnt

        source = await ImportSourceService(self.session).record_import(
            schedule_id,
            raw=raw_bytes,
            filename=filename,
            fmt="xer",
            user_id=user_id or "",
            activity_ids=primary_created_ids,
        )
        autolink = await offer_autolink(self.session, schedule_id, user_id or "")

        return ImportResult(
            activities_imported=total_activities + total_summaries,
            wbs_nodes_imported=wbs_nodes_imported,
            summary_activities_imported=total_summaries,
            relationships_imported=total_rels,
            parallel_relationships_merged=total_parallel,
            calendars_imported=calendars_imported,
            resources_imported=doc.resources_count,
            assignments_imported=doc.resource_assignments_count,
            code_dictionaries_imported=code_dicts_imported,
            code_values_imported=code_values_imported,
            code_assignments_imported=total_code_assigns,
            udfs_imported=udfs_imported,
            udf_values_imported=total_udf_values,
            resource_assignments_imported=doc.resource_assignments_count,
            filtered_items_count=doc.filtered_items_count,
            data_date=primary_data_date,
            secondary_schedule_ids=secondary_schedule_ids,
            diagnostics=primary_diagnostics,
            warnings=warnings,
            source_document_id=source["document_id"],
            autolink_offer=autolink,
        )

    async def _clear_schedule_contents(self, schedule_id: uuid.UUID) -> None:
        activity_ids = select(Activity.id).where(Activity.schedule_id == schedule_id).scalar_subquery()
        await self.session.execute(delete(ScheduleRelationship).where(ScheduleRelationship.schedule_id == schedule_id))
        for model, column in (
            (CodeAssignment, CodeAssignment.activity_id),
            (ScheduleUdfValue, ScheduleUdfValue.activity_id),
            (ProgressStep, ProgressStep.activity_id),
            (EacScheduleLink, EacScheduleLink.task_id),
            (ScheduleProgressEntry, ScheduleProgressEntry.task_id),
            (WorkOrder, WorkOrder.activity_id),
        ):
            await self.session.execute(delete(model).where(column.in_(activity_ids)))
        await self.session.execute(update(Activity).where(Activity.schedule_id == schedule_id).values(parent_id=None))
        await self.session.execute(delete(Activity).where(Activity.schedule_id == schedule_id))
        await self.session.flush()

    async def _upsert_calendars(
        self,
        project_id: uuid.UUID,
        calendars: list[ParsedXerCalendar],
        alias_map: dict[str, str],
    ) -> tuple[dict[str, uuid.UUID], int, list[dict[str, Any]]]:
        summary = [
            {
                "xer_clndr_id": c.xer_clndr_id,
                "name": c.name,
                "work_days": c.work_days,
                "work_hours_per_day": str(c.work_hours_per_day),
                "holiday_count": len(c.holidays),
            }
            for c in calendars
        ]
        if not calendars:
            return {}, 0, summary

        try:
            from app.modules.schedule_advanced.models import Calendar
        except ImportError:
            logger.debug("schedule_advanced module unavailable; skipping Calendar table persistence")
            return {}, len(calendars), summary

        existing_rows = (
            (await self.session.execute(select(Calendar).where(Calendar.project_id == project_id))).scalars().all()
        )
        by_name = {c.name: c for c in existing_rows}
        has_default = any(c.is_default for c in existing_rows)

        canon_uuid: dict[str, uuid.UUID] = {}
        new_rows: list[Any] = []
        for cal in calendars:
            existing = by_name.get(cal.name)
            if existing is not None:
                existing.work_days = list(cal.work_days)
                existing.work_hours_per_day = cal.work_hours_per_day
                existing.holidays = list(cal.holidays)
                existing.special_shifts = dict(cal.special_shifts)
                canon_uuid[cal.xer_clndr_id] = existing.id
            else:
                cal_id = uuid.uuid4()
                mark_default = bool(cal.is_default and not has_default)
                if mark_default:
                    has_default = True
                row = Calendar(
                    id=cal_id,
                    project_id=project_id,
                    name=cal.name,
                    work_days=list(cal.work_days),
                    work_hours_per_day=cal.work_hours_per_day,
                    holidays=list(cal.holidays),
                    special_shifts=dict(cal.special_shifts),
                    is_default=mark_default,
                )
                new_rows.append(row)
                by_name[cal.name] = row
                canon_uuid[cal.xer_clndr_id] = cal_id

        await _flush_batches(self.session, new_rows)
        resolved: dict[str, uuid.UUID] = {}
        for raw_id, canon_id in alias_map.items():
            if canon_id in canon_uuid:
                resolved[raw_id] = canon_uuid[canon_id]
        for cid, uid in canon_uuid.items():
            resolved[cid] = uid
        return resolved, len(calendars), summary

    async def _upsert_project_wbs(self, project_id: uuid.UUID, wbs_nodes: list[ParsedXerWbsNode]) -> int:
        if not wbs_nodes:
            return 0

        existing_rows = (
            (await self.session.execute(select(ProjectWBS).where(ProjectWBS.project_id == project_id))).scalars().all()
        )
        by_key: dict[str, ProjectWBS] = {}
        by_parent_code: dict[tuple[uuid.UUID | None, str], ProjectWBS] = {}
        for row in existing_rows:
            meta = row.metadata_ if isinstance(row.metadata_, dict) else {}
            wkey = meta.get("xer_wbs_key")
            if isinstance(wkey, str) and wkey:
                by_key[wkey] = row
            by_parent_code[(row.parent_id, row.code)] = row

        # Deduplicate input nodes by (proj_id, xer_wbs_id) and process top-down by level.
        ordered = sorted(wbs_nodes, key=lambda n: (n.level, n.proj_id, n.sort_order, n.full_code))
        wbs_uuid_map: dict[str, uuid.UUID] = {}
        to_insert: list[ProjectWBS] = []
        seen_keys: set[str] = set()

        for node in ordered:
            wkey = f"{node.proj_id}:{node.xer_wbs_id}"
            if wkey in seen_keys:
                continue
            seen_keys.add(wkey)
            parent_uuid = wbs_uuid_map.get(node.parent_xer_wbs_id) if node.parent_xer_wbs_id else None
            existing = by_key.get(wkey) or by_parent_code.get((parent_uuid, node.code))
            if existing is not None:
                existing.name = node.name
                existing.level = node.level
                existing.sort_order = node.sort_order
                existing.wbs_type = "schedule"
                existing.planned_cost = str(node.cost_planned) if node.cost_planned is not None else None
                meta = dict(existing.metadata_ or {})
                meta.update(node.metadata)
                meta["xer_wbs_key"] = wkey
                existing.metadata_ = meta
                wbs_uuid_map[node.xer_wbs_id] = existing.id
            else:
                new_id = uuid.uuid4()
                meta = dict(node.metadata)
                meta["xer_wbs_key"] = wkey
                row = ProjectWBS(
                    id=new_id,
                    project_id=project_id,
                    parent_id=parent_uuid,
                    code=node.code,
                    name=node.name,
                    level=node.level,
                    sort_order=node.sort_order,
                    wbs_type="schedule",
                    planned_cost=str(node.cost_planned) if node.cost_planned is not None else None,
                    metadata_=meta,
                )
                to_insert.append(row)
                by_key[wkey] = row
                by_parent_code[(parent_uuid, node.code)] = row
                wbs_uuid_map[node.xer_wbs_id] = new_id

        await _flush_batches(self.session, to_insert)
        return len(seen_keys)

    async def _upsert_code_dictionaries(
        self,
        project_id: uuid.UUID,
        dictionaries: list[ParsedXerCodeDictionary],
    ) -> tuple[int, int, dict[str, uuid.UUID], dict[str, uuid.UUID]]:
        existing_dicts = (
            (await self.session.execute(select(CodeDictionary).where(CodeDictionary.project_id == project_id)))
            .scalars()
            .all()
        )
        dict_by_name = {d.name: d for d in existing_dicts}
        dict_uuid_map: dict[str, uuid.UUID] = {}
        new_dicts: list[CodeDictionary] = []

        for cdict in dictionaries:
            existing = dict_by_name.get(cdict.name)
            if existing is not None:
                dict_uuid_map[cdict.xer_type_id] = existing.id
            else:
                did = uuid.uuid4()
                row = CodeDictionary(
                    id=did,
                    project_id=project_id,
                    is_library=False,
                    name=cdict.name,
                    description="",
                    color_band=True,
                    sort_order=cdict.sort_order,
                    metadata_={"source": "xer_import", "xer_type_id": cdict.xer_type_id, "xer_scope": cdict.scope},
                )
                new_dicts.append(row)
                dict_by_name[cdict.name] = row
                dict_uuid_map[cdict.xer_type_id] = did

        await _flush_batches(self.session, new_dicts)

        target_dict_ids = list(dict_uuid_map.values())
        existing_vals = (
            (await self.session.execute(select(CodeValue).where(CodeValue.dictionary_id.in_(target_dict_ids))))
            .scalars()
            .all()
            if target_dict_ids
            else []
        )
        val_by_key: dict[tuple[uuid.UUID, uuid.UUID | None, str], uuid.UUID] = {
            (v.dictionary_id, v.parent_id, v.code): v.id for v in existing_vals
        }

        val_uuid_map: dict[str, uuid.UUID] = {}
        new_vals: list[CodeValue] = []
        total_values = 0

        for cdict in dictionaries:
            did = dict_uuid_map[cdict.xer_type_id]
            for node in cdict.nodes:
                total_values += 1
                parent_uuid = val_uuid_map.get(node.parent_xer_code_id) if node.parent_xer_code_id else None
                key = (did, parent_uuid, node.code)
                existing_id = val_by_key.get(key)
                if existing_id is not None:
                    val_uuid_map[node.xer_code_id] = existing_id
                else:
                    vid = uuid.uuid4()
                    new_vals.append(
                        CodeValue(
                            id=vid,
                            dictionary_id=did,
                            parent_id=parent_uuid,
                            code=node.code,
                            label=node.label,
                            color=node.color,
                            depth=node.depth,
                            sort_order=node.sort_order,
                        )
                    )
                    val_by_key[key] = vid
                    val_uuid_map[node.xer_code_id] = vid

        await _flush_batches(self.session, new_vals)
        return len(dictionaries), total_values, dict_uuid_map, val_uuid_map

    async def _upsert_udfs(
        self,
        project_id: uuid.UUID,
        udfs: list[ParsedXerUdf],
    ) -> tuple[int, dict[str, tuple[uuid.UUID, str]]]:
        existing = (
            (await self.session.execute(select(ScheduleUdf).where(ScheduleUdf.project_id == project_id)))
            .scalars()
            .all()
        )
        by_key = {u.key: u for u in existing}
        udf_map: dict[str, tuple[uuid.UUID, str]] = {}
        new_rows: list[ScheduleUdf] = []

        for udf in udfs:
            row = by_key.get(udf.key)
            if row is not None:
                udf_map[udf.xer_udf_type_id] = (row.id, row.value_type)
            else:
                uid = uuid.uuid4()
                new_row = ScheduleUdf(
                    id=uid,
                    project_id=project_id,
                    key=udf.key,
                    label=udf.label,
                    value_type=udf.value_type,
                    enum_values=[],
                    sort_order=udf.sort_order,
                    metadata_={"source": "xer_import", "xer_udf_type_id": udf.xer_udf_type_id},
                )
                new_rows.append(new_row)
                by_key[udf.key] = new_row
                udf_map[udf.xer_udf_type_id] = (uid, udf.value_type)

        await _flush_batches(self.session, new_rows)
        return len(udfs), udf_map

    async def _persist_bundle(
        self,
        schedule: Schedule,
        bundle: ParsedXerScheduleBundle,
        cal_id_map: dict[str, uuid.UUID],
        cal_summary: list[dict[str, Any]],
        raw_rsrc_rows: list[dict[str, str]],
        include_wbs_summaries: bool,
        code_assigns_by_task: dict[str, list[tuple[uuid.UUID, uuid.UUID]]],
        udf_vals_by_task: dict[str, list[tuple[uuid.UUID, str, Any]]],
        replace_dates: bool,
    ) -> tuple[int, int, int, int, int, list[uuid.UUID]]:
        schedule_id = schedule.id

        # 1. Pre-allocate UUIDs for active WBS summary nodes (ordered by level).
        wbs_summary_rows: list[Activity] = []
        wbs_summary_id_map: dict[str, uuid.UUID] = {}
        if include_wbs_summaries:
            single_project = len(bundle.proj_ids) == 1
            active_wbs = sorted(
                (
                    n
                    for n in bundle.wbs_nodes
                    if n.has_tasks and not (single_project and bool(n.metadata.get("is_proj_node")))
                ),
                key=lambda n: (n.level, n.proj_id, n.sort_order, n.full_code),
            )
            for idx, node in enumerate(active_wbs):
                sid = uuid.uuid4()
                wbs_summary_id_map[node.xer_wbs_id] = sid
                parent_id = wbs_summary_id_map.get(node.parent_xer_wbs_id) if node.parent_xer_wbs_id else None
                start_d = node.start_date or bundle.start_date or bundle.data_date or "2026-01-01"
                end_d = node.end_date or start_d
                wbs_summary_rows.append(
                    Activity(
                        id=sid,
                        schedule_id=schedule_id,
                        parent_id=parent_id,
                        name=node.name,
                        description=node.full_code,
                        wbs_code=node.code,
                        start_date=start_d,
                        end_date=end_d,
                        duration_days=node.duration_days,
                        progress_pct=node.progress_pct,
                        status=(
                            "completed"
                            if node.progress_pct == "100"
                            else ("in_progress" if node.progress_pct != "0" else "not_started")
                        ),
                        activity_type="summary",
                        dependencies=[],
                        resources=[],
                        boq_position_ids=[],
                        color="#64748b",
                        sort_order=idx + 1,
                        activity_code=node.code,
                        cost_planned=node.cost_planned,
                        cost_actual=node.cost_actual,
                        percent_complete_type="physical",
                        metadata_={
                            "source": "xer_import",
                            "xer_wbs_summary": True,
                            **node.metadata,
                        },
                    )
                )

        # 2. Pre-allocate task UUIDs and build canonical dependencies mirror in memory.
        task_uuid_map: dict[str, uuid.UUID] = {act.xer_task_id: uuid.uuid4() for act in bundle.activities}
        deps_by_succ: dict[uuid.UUID, list[dict[str, Any]]] = defaultdict(list)
        rel_rows: list[ScheduleRelationship] = []
        seen_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()

        for rel in bundle.relationships:
            pred_uuid = task_uuid_map.get(rel.pred_xer_task_id)
            succ_uuid = task_uuid_map.get(rel.succ_xer_task_id)
            if pred_uuid is None or succ_uuid is None or pred_uuid == succ_uuid:
                continue
            pair = (pred_uuid, succ_uuid)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            rel_rows.append(
                ScheduleRelationship(
                    id=uuid.uuid4(),
                    schedule_id=schedule_id,
                    predecessor_id=pred_uuid,
                    successor_id=succ_uuid,
                    relationship_type=rel.relationship_type,
                    lag_days=rel.lag_days,
                    metadata_=dict(rel.metadata),
                )
            )
            deps_by_succ[succ_uuid].append(
                {
                    "activity_id": str(pred_uuid),
                    "type": rel.relationship_type,
                    "lag_days": rel.lag_days,
                }
            )

        # 3. Build leaf Activity rows (with parent_id pointing at WBS summary UUID).
        sort_offset = len(wbs_summary_rows)
        task_rows: list[Activity] = []
        for idx, act in enumerate(bundle.activities):
            aid = task_uuid_map[act.xer_task_id]
            parent_id = wbs_summary_id_map.get(act.xer_wbs_id) if include_wbs_summaries else None
            cal_uuid = cal_id_map.get(act.xer_clndr_id) if act.xer_clndr_id else None
            task_rows.append(
                Activity(
                    id=aid,
                    schedule_id=schedule_id,
                    parent_id=parent_id,
                    name=act.name,
                    description=act.description,
                    wbs_code=act.wbs_code,
                    start_date=act.start_date,
                    end_date=act.end_date,
                    duration_days=act.duration_days,
                    progress_pct=act.progress_pct,
                    actual_start=act.actual_start,
                    actual_end=act.actual_end,
                    status=act.status,
                    activity_type=act.activity_type,
                    dependencies=deps_by_succ.get(aid, []),
                    resources=act.resources,
                    boq_position_ids=[],
                    color=act.color,
                    sort_order=sort_offset + idx + 1,
                    early_start=act.early_start,
                    early_finish=act.early_finish,
                    late_start=act.late_start,
                    late_finish=act.late_finish,
                    total_float=act.total_float,
                    free_float=act.free_float,
                    is_critical=act.is_critical,
                    constraint_type=act.constraint_type,
                    constraint_date=act.constraint_date,
                    activity_code=act.activity_code,
                    metadata_=dict(act.metadata),
                    cost_planned=act.cost_planned,
                    cost_actual=act.cost_actual,
                    percent_complete_type=act.percent_complete_type,
                    remaining_duration=act.remaining_duration,
                    budgeted_units=act.budgeted_units,
                    installed_units=act.installed_units,
                    calendar_id=cal_uuid,
                    suspended_at=act.suspended_at,
                    resumed_at=act.resumed_at,
                )
            )

        # Insert summaries level-by-level first so self-referential parent_id FKs resolve.
        await _flush_batches(self.session, wbs_summary_rows)
        await _flush_batches(self.session, task_rows)
        await _flush_batches(self.session, rel_rows)

        # 4. Build and batch-insert CodeAssignment rows.
        code_assign_rows: list[CodeAssignment] = []
        seen_ca: set[tuple[uuid.UUID, uuid.UUID]] = set()
        for act in bundle.activities:
            aid = task_uuid_map[act.xer_task_id]
            for did, vid in code_assigns_by_task.get(act.xer_task_id, []):
                key = (aid, did)
                if key in seen_ca:
                    continue
                seen_ca.add(key)
                code_assign_rows.append(
                    CodeAssignment(id=uuid.uuid4(), activity_id=aid, dictionary_id=did, value_id=vid)
                )
        await _flush_batches(self.session, code_assign_rows)

        # 5. Build and batch-insert ScheduleUdfValue rows.
        udf_val_rows: list[ScheduleUdfValue] = []
        seen_uv: set[tuple[uuid.UUID, uuid.UUID]] = set()
        for act in bundle.activities:
            aid = task_uuid_map[act.xer_task_id]
            for uid, vtype, raw_val in udf_vals_by_task.get(act.xer_task_id, []):
                key = (aid, uid)
                if key in seen_uv:
                    continue
                try:
                    cols = coerce_udf_value(vtype, None, raw_val)
                except ValueError:
                    continue
                seen_uv.add(key)
                udf_val_rows.append(
                    ScheduleUdfValue(
                        id=uuid.uuid4(),
                        activity_id=aid,
                        udf_id=uid,
                        value_text=cols["value_text"],
                        value_number=cols["value_number"],
                        value_date=cols["value_date"],
                        value_bool=cols["value_bool"],
                    )
                )
        await _flush_batches(self.session, udf_val_rows)

        # 6. Persist schedule header dates and rich XER metadata (including round-trip fields).
        meta = dict(schedule.metadata_ or {})
        meta["xer_calendars"] = cal_summary[:25]
        raw_project_row = bundle.metadata.get("raw_project_row") or {}
        if raw_project_row:
            meta["xer_project"] = raw_project_row
        if raw_rsrc_rows:
            meta["xer_resources"] = raw_rsrc_rows
        meta["xer_import"] = {
            **{k: v for k, v in bundle.metadata.items() if k != "raw_project_row"},
            "diagnostics": bundle.diagnostics,
        }
        if bundle.external_relationships:
            meta["external_xer_relationships"] = bundle.external_relationships
        schedule.metadata_ = meta
        if bundle.data_date:
            schedule.data_date = bundle.data_date
        if bundle.start_date and (replace_dates or not schedule.start_date):
            schedule.start_date = bundle.start_date
        if bundle.end_date and (replace_dates or not schedule.end_date):
            schedule.end_date = bundle.end_date
        await self.session.flush()

        created_ids = [r.id for r in wbs_summary_rows] + [r.id for r in task_rows]
        return (
            len(task_rows),
            len(wbs_summary_rows),
            len(rel_rows),
            len(code_assign_rows),
            len(udf_val_rows),
            created_ids,
        )
