# DDC-CWICR-OE: DataDrivenConstruction - OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Pure, stdlib-only parser, normalizer, and diagnostics core for P6 XER files.

Extracts projects, calendars (including ``clndr_data`` working weeks, holiday
exceptions, and special shifts), hierarchical WBS trees, activities, milestones,
resource/cost/curve allocations, memos, financial period actuals, dependency
networks (with deterministic parallel-edge folding), hierarchical activity codes,
typed user-defined fields (UDFs), and non-blocking logic-hygiene diagnostics.

All functions are pure and database-free so they unit-test directly without the
ORM or PostgreSQL. No client-specific identifiers or brand names live here;
filtering prefixes are always supplied by the caller.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

MultiProjectMode = Literal["unified", "primary_only", "split"]

_EXCEL_EPOCH = date(1899, 12, 30)
_MAX_TREE_DEPTH = 40
_NUMERIC_18_4_LIMIT = Decimal("100000000000000")
_HIGH_THRESHOLD_DAYS = 44
_MSP_BASELINE_UDF_RE = re.compile(r"MSP.*BASE\s*LINE", re.IGNORECASE)

_REL_TYPE_MAP: dict[str, str] = {
    "PR_FS": "FS",
    "PR_FF": "FF",
    "PR_SS": "SS",
    "PR_SF": "SF",
}
_REL_PRIORITY: dict[str, int] = {"FS": 0, "SS": 1, "FF": 2, "SF": 3}

_CONSTRAINT_MAP: dict[str, str] = {
    "CS_MSO": "must_start_on",
    "CS_MANDSTART": "must_start_on",
    "CS_MEO": "must_finish_on",
    "CS_MANDFIN": "must_finish_on",
    "CS_MSOA": "start_no_earlier",
    "CS_SNLT": "start_no_later",
    "CS_MSOB": "start_no_later",
    "CS_MEOA": "finish_no_earlier",
    "CS_FNLT": "finish_no_later",
    "CS_MEOB": "finish_no_later",
    "CS_ALAP": "as_late_as_possible",
}
_HARD_CONSTRAINTS: frozenset[str] = frozenset({"CS_MSO", "CS_MEO", "CS_MANDSTART", "CS_MANDFIN"})

_PCT_TYPE_MAP: dict[str, str] = {
    "CP_Phys": "physical",
    "CP_Drtn": "duration",
    "CP_Units": "units",
}
_RESOURCE_TYPE_MAP: dict[str, str] = {
    "RT_Labor": "labor",
    "RT_Equip": "equipment",
    "RT_Mat": "material",
}
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DEFAULT_PROJ_ID = "__default__"

LAG_CALENDAR_FIELD = "sched_calendar_on_relationship_lag"
LAG_PREDECESSOR = "rcal_Predecessor"
LAG_SUCCESSOR = "rcal_Successor"
LAG_24_HOUR = "rcal_24Hour"
LAG_PROJECT = "rcal_ProjDefault"
LAG_RULES = (LAG_PREDECESSOR, LAG_SUCCESSOR, LAG_24_HOUR, LAG_PROJECT)
LAG_FORMAT_KEY = "lag_format"
LAG_ELAPSED = "elapsed"


# ── Public data structures ───────────────────────────────────────────────────


@dataclass(frozen=True)
class XerImportOptions:
    """Configuration options controlling how a P6 XER file is parsed."""

    multi_project_mode: MultiProjectMode = "unified"
    primary_proj_id: str | None = None
    include_wbs_summaries: bool = True
    sync_project_wbs: bool = True
    import_codes: bool = True
    import_udfs: bool = True
    anchor_external_subprojects: bool = True
    exclude_msp_baseline_udfs: bool = True
    exclude_code_prefixes: tuple[str, ...] = ()
    exclude_udf_prefixes: tuple[str, ...] = ()
    only_used_codes_and_udfs: bool = True
    default_hours_per_day: Decimal = Decimal("8")


@dataclass
class ParsedXerCalendar:
    """Normalized work calendar extracted from ``CALENDAR.clndr_data``."""

    xer_clndr_id: str
    canonical_xer_id: str
    name: str
    proj_id: str | None
    is_default: bool
    work_days: list[int]
    work_hours_per_day: Decimal
    holidays: list[str]
    special_shifts: dict[str, list[dict[str, str]]]
    raw_week_hr_cnt: Decimal | None
    computed_week_hr_cnt: Decimal


@dataclass
class ParsedXerWbsNode:
    """Single node in a project's WBS hierarchy (from ``PROJWBS``)."""

    xer_wbs_id: str
    proj_id: str
    parent_xer_wbs_id: str | None
    code: str
    full_code: str
    name: str
    level: int
    sort_order: int
    is_project_root: bool
    has_tasks: bool
    start_date: str = ""
    end_date: str = ""
    duration_days: int = 0
    cost_planned: Decimal | None = None
    cost_actual: Decimal | None = None
    progress_pct: str = "0"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedXerActivity:
    """Normalized activity or milestone extracted from ``TASK``."""

    xer_task_id: str
    proj_id: str
    xer_wbs_id: str
    wbs_code: str
    activity_code: str
    name: str
    description: str
    activity_type: str
    status: str
    start_date: str
    end_date: str
    duration_days: int
    remaining_duration: int | None
    progress_pct: str
    percent_complete_type: str
    early_start: str | None
    early_finish: str | None
    late_start: str | None
    late_finish: str | None
    total_float: int | None
    free_float: int | None
    is_critical: bool
    constraint_type: str | None
    constraint_date: str | None
    suspended_at: str | None
    resumed_at: str | None
    xer_clndr_id: str | None
    cost_planned: Decimal | None
    cost_actual: Decimal | None
    budgeted_units: Decimal | None
    installed_units: Decimal | None
    resources: list[dict[str, Any]]
    color: str
    sort_order: int
    actual_start: str | None = None
    actual_end: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedXerRelationship:
    """Deduplicated canonical dependency edge between two XER tasks."""

    pred_xer_task_id: str
    succ_xer_task_id: str
    relationship_type: str
    lag_days: int
    parallel_links: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedXerCodeNode:
    """Single value node inside a hierarchical activity code dictionary."""

    xer_code_id: str
    parent_xer_code_id: str | None
    code: str
    label: str
    color: str
    depth: int
    sort_order: int


@dataclass
class ParsedXerCodeDictionary:
    """Activity code dictionary and its task assignments."""

    xer_type_id: str
    name: str
    scope: str
    sort_order: int
    nodes: list[ParsedXerCodeNode] = field(default_factory=list)
    assignments: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class ParsedXerUdf:
    """Typed user-defined field definition and task values."""

    xer_udf_type_id: str
    key: str
    label: str
    value_type: str
    sort_order: int
    values: list[tuple[str, Any]] = field(default_factory=list)


@dataclass
class ParsedXerScheduleBundle:
    """One target schedule assembled from one or more XER projects."""

    proj_ids: list[str]
    primary_proj_id: str
    name: str
    data_date: str | None
    start_date: str | None
    end_date: str | None
    wbs_nodes: list[ParsedXerWbsNode]
    activities: list[ParsedXerActivity]
    relationships: list[ParsedXerRelationship]
    external_relationships: list[dict[str, Any]]
    diagnostics: dict[str, Any]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedXerDocument:
    """Complete parsed representation of an uploaded P6 XER file."""

    header: list[str]
    decimal_separator: str
    primary_proj_id: str
    calendars: list[ParsedXerCalendar]
    calendar_alias_map: dict[str, str]
    bundles: list[ParsedXerScheduleBundle]
    code_dictionaries: list[ParsedXerCodeDictionary]
    udfs: list[ParsedXerUdf]
    resource_assignments_count: int
    filtered_items_count: int
    resources_count: int = 0
    raw_rsrc_rows: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ── Low-level parsing and formatting helpers ─────────────────────────────────


def parse_xer_content(content: str) -> tuple[list[str], dict[str, list[dict[str, str]]]]:
    """Parse XER text into its ``ERMHDR`` row and table dictionary.

    Args:
        content: Decoded XER file text.

    Returns:
        Tuple ``(header_fields, tables)`` where ``tables`` maps each table
        name to a list of row dictionaries.
    """
    header: list[str] = []
    tables: dict[str, list[dict[str, str]]] = {}
    current_table: str | None = None
    current_fields: list[str] = []

    for raw_line in content.lstrip("\ufeff").splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            continue
        parts = line.split("\t")
        directive = parts[0]

        if directive == "ERMHDR" and not header:
            header = [p.strip() for p in parts]
        elif directive == "%T" and len(parts) >= 2:
            current_table = parts[1].strip()
            current_fields = []
            tables.setdefault(current_table, [])
        elif directive == "%F" and current_table is not None:
            current_fields = [p.strip() for p in parts[1:]]
        elif directive == "%R" and current_table is not None and current_fields:
            values = parts[1:]
            row: dict[str, str] = {}
            for idx, field_name in enumerate(current_fields):
                row[field_name] = values[idx].strip() if idx < len(values) else ""
            tables[current_table].append(row)

    return header, tables


def parse_xer_tables(content: str) -> dict[str, list[dict[str, str]]]:
    """Parse XER tab-delimited text into a dict of table row lists.

    Backward-compatible wrapper around :func:`parse_xer_content`.
    """
    _, tables = parse_xer_content(content)
    return tables


def detect_decimal_separator(tables: dict[str, list[dict[str, str]]]) -> str:
    """Detect whether numeric columns use ``","`` or ``"."`` as decimal mark."""
    probes: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("TASK", ("remain_drtn_hr_cnt", "target_drtn_hr_cnt", "total_float_hr_cnt")),
        ("TASKRSRC", ("target_qty", "remain_qty", "target_cost")),
        ("TASKPRED", ("lag_hr_cnt",)),
    )
    for table_name, columns in probes:
        for row in tables.get(table_name, [])[:5000]:
            for col in columns:
                val = row.get(col, "")
                if "," in val:
                    return ","
                if "." in val:
                    return "."
    return "."


def parse_xer_decimal(raw: str | None) -> Decimal | None:
    """Parse a numeric string supporting both dot and comma decimal separators.

    Returns ``None`` on blank or unparseable values.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value


def _quantize_18_4(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    if abs(value) >= _NUMERIC_18_4_LIMIT:
        return None
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _quantize_20_4(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    limit = Decimal("10000000000000000")
    if abs(value) >= limit:
        return None
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _round_hours_to_days(hours: Decimal | None, hours_per_day: Decimal) -> int:
    if hours is None:
        return 0
    denom = hours_per_day if hours_per_day > 0 else Decimal("8")
    return int((hours / denom).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_iso_date(raw: str | None) -> str | None:
    """Extract a validated ``YYYY-MM-DD`` date prefix from an XER timestamp."""
    if not raw:
        return None
    s = raw.strip()
    if len(s) < 10:
        return None
    candidate = s[:10]
    try:
        date.fromisoformat(candidate)
    except ValueError:
        return None
    return candidate


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    for fmt, length in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        if len(s) >= length:
            try:
                return datetime.strptime(s[:length], fmt)
            except ValueError:
                continue
    return None


def _fold_ascii(text: str) -> str:
    repaired = _repair_mojibake(text)
    normalized = unicodedata.normalize("NFKD", repaired)
    stripped = normalized.encode("ascii", "ignore").decode("ascii")
    return " ".join(stripped.split()).lower()


def _repair_mojibake(text: str) -> str:
    if not text:
        return ""
    try:
        return text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def _matches_excluded_prefix(value: str, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return False
    folded = _fold_ascii(value)
    return any(folded.startswith(_fold_ascii(p)) for p in prefixes if p.strip())


def _slugify_key(label: str, fallback: str, max_len: int = 64) -> str:
    folded = _fold_ascii(label)
    slug = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")
    if not slug:
        slug = re.sub(r"[^a-z0-9]+", "_", fallback.lower()).strip("_") or "udf"
    return slug[:max_len]


def _clamp_pct(value: Decimal) -> Decimal:
    if value < Decimal("0"):
        return Decimal("0")
    if value > Decimal("100"):
        return Decimal("100")
    return value


def _format_pct(value: Decimal) -> str:
    clamped = _clamp_pct(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    s = format(clamped, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return (s or "0")[:10]


def _safe_int(raw: str | None, default: int = 0) -> int:
    if raw is None or not str(raw).strip():
        return default
    dec = parse_xer_decimal(raw)
    if dec is None:
        return default
    try:
        return int(dec)
    except (ValueError, OverflowError):
        return default


def _trunc(text: str | None, limit: int) -> str:
    if not text:
        return ""
    return text[:limit]


# ── Price-inflation sanitizer ────────────────────────────────────────────────


def _inflation_power(ratio: Decimal) -> int:
    if ratio < Decimal("9999"):
        return 0
    r = ratio
    k = 0
    while r >= Decimal("9999") and k < 6:
        r /= Decimal("10000")
        k += 1
    if k > 0 and abs(r - Decimal("1")) < Decimal("0.001"):
        return k
    return 0


def sanitize_inflated_unit_prices(
    taskrsrc_rows: list[dict[str, str]],
    task_code_by_id: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Detect and normalize resource unit prices inflated by ``10,000^k``.

    Re-importing comma-decimal XER files can multiply ``cost_per_qty`` by
    powers of 10,000 while keeping ``target_cost`` and ``target_qty`` intact.
    This helper derives the implied unit price from cost divided by quantity
    and records every corrected assignment.

    Args:
        taskrsrc_rows: Mutable list of ``TASKRSRC`` row dictionaries.
        task_code_by_id: Optional map from ``task_id`` to human ``task_code``.

    Returns:
        List of correction records describing each sanitized row.
    """
    corrections: list[dict[str, str]] = []
    codes = task_code_by_id or {}

    for row in taskrsrc_rows:
        recorded = parse_xer_decimal(row.get("cost_per_qty"))
        if recorded is None or recorded <= 0:
            continue

        implied: Decimal | None = None
        tq = parse_xer_decimal(row.get("target_qty")) or Decimal("0")
        tc = parse_xer_decimal(row.get("target_cost")) or Decimal("0")
        if tq > 0 and tc > 0:
            implied = tc / tq
        else:
            aq = (
                (parse_xer_decimal(row.get("act_reg_qty")) or Decimal("0"))
                + (parse_xer_decimal(row.get("act_ot_qty")) or Decimal("0"))
                + (parse_xer_decimal(row.get("remain_qty")) or Decimal("0"))
            )
            ac = (
                (parse_xer_decimal(row.get("act_reg_cost")) or Decimal("0"))
                + (parse_xer_decimal(row.get("act_ot_cost")) or Decimal("0"))
                + (parse_xer_decimal(row.get("remain_cost")) or Decimal("0"))
            )
            if aq > 0 and ac > 0:
                implied = ac / aq

        if implied is None or implied <= 0:
            continue

        power = _inflation_power(recorded / implied)
        if power <= 0:
            continue

        fixed = recorded / (Decimal("10000") ** power)
        before = row.get("cost_per_qty", "")
        after = format(fixed.normalize(), "f")
        row["cost_per_qty"] = after
        tid = row.get("task_id", "")
        corrections.append(
            {
                "task_code": codes.get(tid, tid),
                "rsrc_id": row.get("rsrc_id", ""),
                "before": before,
                "after": after,
                "power": str(power),
            }
        )

    return corrections


# ── Calendar S-expression parser & reconciliation ────────────────────────────


def _parse_clndr_sexp(data: str) -> dict[str, Any]:
    """Parse XER ``clndr_data`` S-expression, ignoring ASCII DEL (``\\x7f``)."""
    cleaned = data.replace("\x7f", " ")
    length = len(cleaned)
    pos = 0

    def skip_ws() -> None:
        nonlocal pos
        while pos < length and cleaned[pos] in " \t\n\r":
            pos += 1

    def parse_group() -> str | list[dict[str, Any]]:
        nonlocal pos
        if pos >= length or cleaned[pos] != "(":
            raise ValueError(f"Expected '(' at position {pos}")
        pos += 1
        skip_ws()
        if pos < length and cleaned[pos] == ")":
            pos += 1
            return []
        if pos < length and cleaned[pos] != "(":
            end = cleaned.index(")", pos)
            text = cleaned[pos:end]
            pos = end + 1
            return text
        nodes: list[dict[str, Any]] = []
        while True:
            skip_ws()
            if pos >= length:
                raise ValueError("Unterminated group in clndr_data")
            if cleaned[pos] == ")":
                pos += 1
                return nodes
            nodes.append(parse_node())

    def parse_node() -> dict[str, Any]:
        nonlocal pos
        skip_ws()
        if pos >= length or cleaned[pos] != "(":
            raise ValueError(f"Expected node '(' at position {pos}")
        pos += 1
        head_end = cleaned.index("(", pos)
        head = cleaned[pos:head_end]
        pos = head_end
        attrs = parse_group()
        skip_ws()
        children = parse_group()
        skip_ws()
        if pos >= length or cleaned[pos] != ")":
            raise ValueError(f"Expected node ')' at position {pos}")
        pos += 1
        parts = head.split("|")
        name = parts[2] if len(parts) > 2 else head
        return {"name": name, "attrs": attrs, "children": children}

    return parse_node()


def _attr_pairs(raw: Any) -> dict[str, str]:
    if not isinstance(raw, str) or not raw:
        return {}
    parts = raw.split("|")
    return {parts[i]: parts[i + 1] for i in range(0, len(parts) - 1, 2)}


def _hhmm_to_minutes(hhmm: str) -> int:
    h_str, m_str = hhmm.strip().split(":")
    return int(h_str) * 60 + int(m_str)


def _extract_intervals(children: Any) -> tuple[int, list[dict[str, str]]]:
    if not isinstance(children, list):
        return 0, []
    total_minutes = 0
    shifts: list[dict[str, str]] = []
    for child in children:
        attrs = _attr_pairs(child.get("attrs"))
        start = attrs.get("s")
        finish = attrs.get("f")
        if not start or not finish:
            continue
        try:
            st_m = _hhmm_to_minutes(start)
            fi_m = _hhmm_to_minutes(finish)
        except ValueError:
            continue
        if fi_m == 0:
            fi_m = 1440
        if fi_m > st_m:
            total_minutes += fi_m - st_m
            shifts.append({"start": start.strip(), "finish": finish.strip()})
    return total_minutes, shifts


def _norm_punct_ws(s: str) -> str:
    return re.sub(r"\s*([-–—/])\s*", r" \1 ", s).strip()


def _corrupted_name_matches(corrupted: str, clean: str) -> bool:
    """Return True if a name containing ``?`` or ``\\ufffd`` matches ``clean``."""
    target = _norm_punct_ws(corrupted)
    cand = _norm_punct_ws(clean)
    if not target or not cand or target.lower() == cand.lower():
        return False
    marker = "\ufffd" if "\ufffd" in target else ("?" if "?" in target else None)
    if marker is None:
        return False

    token_pat = r"\ufffd+|\s+|[^\ufffd\s]+" if marker == "\ufffd" else r"\?+|\s+|[^?\s]+"
    tokens = re.findall(token_pat, target)
    repaired_cand = _norm_punct_ws(_repair_mojibake(clean))

    # First try matching replacement markers against non-ASCII characters (typical accent loss).
    parts_non_ascii: list[str] = []
    for tok in tokens:
        if tok[0] == marker:
            parts_non_ascii.append(r"[^\x00-\x7f]+")
        elif tok.isspace():
            parts_non_ascii.append(r"\s+")
        else:
            parts_non_ascii.append(re.escape(tok))
    rx_a = re.compile("^" + "".join(parts_non_ascii) + "$", re.IGNORECASE)
    if rx_a.match(cand) or (repaired_cand != cand and rx_a.match(repaired_cand)):
        return True

    # Fallback: allow replacement markers to cover short ASCII sequences too.
    parts_any: list[str] = []
    for tok in tokens:
        if tok[0] == marker:
            parts_any.append(rf".{{1,{len(tok)}}}")
        elif tok.isspace():
            parts_any.append(r"\s+")
        else:
            parts_any.append(re.escape(tok))
    rx_b = re.compile("^" + "".join(parts_any) + "$", re.IGNORECASE)
    return bool(rx_b.match(cand) or (repaired_cand != cand and rx_b.match(repaired_cand)))


_CalendarSignature = tuple[
    tuple[int, ...],
    Decimal,
    tuple[str, ...],
    tuple[tuple[str, tuple[tuple[str, str], ...]], ...],
]


def _calendar_signature(cal: ParsedXerCalendar) -> _CalendarSignature:
    shifts = tuple(
        (d, tuple((s.get("start", ""), s.get("finish", "")) for s in items))
        for d, items in sorted(cal.special_shifts.items())
    )
    return (tuple(sorted(cal.work_days)), cal.work_hours_per_day, tuple(cal.holidays), shifts)


def parse_xer_calendars(
    tables: dict[str, list[dict[str, str]]],
    default_hours_per_day: Decimal = Decimal("8"),
) -> tuple[list[ParsedXerCalendar], dict[str, str], list[str]]:
    """Parse ``CALENDAR`` rows, repair header mismatches, and dedupe aliases.

    Args:
        tables: Parsed XER table dictionary.
        default_hours_per_day: Fallback hours/day when ``clndr_data`` is absent.

    Returns:
        Tuple ``(canonical_calendars, alias_map, warnings)`` where ``alias_map``
        maps every raw ``clndr_id`` to its canonical ``clndr_id``.
    """
    warnings: list[str] = []
    parsed: list[ParsedXerCalendar] = []

    for row in tables.get("CALENDAR", []):
        cid = row.get("clndr_id", "").strip()
        if not cid:
            continue
        name = _trunc((row.get("clndr_name") or f"Calendar {cid}").strip(), 255)
        proj_id = row.get("proj_id", "").strip() or None
        is_default = row.get("default_flag", "").strip().upper() == "Y"
        raw_day_hr = parse_xer_decimal(row.get("day_hr_cnt"))
        explicit_day_hr = raw_day_hr if (raw_day_hr is not None and raw_day_hr > 0) else None
        day_hr = explicit_day_hr or default_hours_per_day
        raw_week_hr = parse_xer_decimal(row.get("week_hr_cnt"))

        work_days: list[int] = []
        daily_hours: list[Decimal] = []
        holidays: list[str] = []
        special_shifts: dict[str, list[dict[str, str]]] = {}
        clndr_data = row.get("clndr_data", "")

        if clndr_data:
            try:
                root = _parse_clndr_sexp(clndr_data)
                children = root.get("children")
                if isinstance(children, list):
                    for section in children:
                        sec_name = section.get("name")
                        sec_children = section.get("children")
                        if not isinstance(sec_children, list):
                            continue
                        if sec_name == "DaysOfWeek":
                            for day_node in sec_children:
                                try:
                                    p6_day = int(str(day_node.get("name", "")).strip())
                                except ValueError:
                                    continue
                                if not 1 <= p6_day <= 7:
                                    continue
                                minutes, _ = _extract_intervals(day_node.get("children"))
                                if minutes > 0:
                                    erp_day = (p6_day - 2) % 7
                                    work_days.append(erp_day)
                                    daily_hours.append(Decimal(minutes) / Decimal("60"))
                        elif sec_name == "Exceptions":
                            for exc_node in sec_children:
                                attrs = _attr_pairs(exc_node.get("attrs"))
                                serial_raw = attrs.get("d")
                                if not serial_raw:
                                    continue
                                try:
                                    exc_date = _EXCEL_EPOCH + timedelta(days=int(serial_raw))
                                except (ValueError, OverflowError):
                                    continue
                                iso = exc_date.isoformat()
                                exc_min, shifts = _extract_intervals(exc_node.get("children"))
                                if exc_min == 0:
                                    holidays.append(iso)
                                else:
                                    special_shifts[iso] = shifts
            except (ValueError, IndexError, KeyError) as exc:
                warnings.append(f"Calendar {cid} ({name}): could not parse clndr_data ({exc}); using Mon-Fri fallback.")
                work_days = [0, 1, 2, 3, 4]
                daily_hours = [day_hr] * 5
        else:
            work_days = [0, 1, 2, 3, 4]
            daily_hours = [day_hr] * 5

        work_days = sorted(set(work_days))
        holidays = sorted(set(holidays))
        if daily_hours:
            computed_week_hr = sum(daily_hours, Decimal("0"))
            computed_day_hr = (computed_week_hr / Decimal(len(daily_hours))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        else:
            computed_week_hr = Decimal("0")
            computed_day_hr = day_hr.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        work_hr_per_day = (
            explicit_day_hr.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if explicit_day_hr is not None
            else computed_day_hr
        )

        if raw_week_hr is not None and computed_week_hr > 0 and abs(raw_week_hr - computed_week_hr) > Decimal("0.5"):
            warnings.append(
                f"Calendar {cid} ({name}): header week_hr_cnt={raw_week_hr} disagrees with "
                f"clndr_data total={computed_week_hr}; using parsed clndr_data schedule."
            )

        parsed.append(
            ParsedXerCalendar(
                xer_clndr_id=cid,
                canonical_xer_id=cid,
                name=name,
                proj_id=proj_id,
                is_default=is_default,
                work_days=work_days or [0, 1, 2, 3, 4],
                work_hours_per_day=work_hr_per_day if work_hr_per_day > 0 else default_hours_per_day,
                holidays=holidays,
                special_shifts=special_shifts,
                raw_week_hr_cnt=raw_week_hr,
                computed_week_hr_cnt=computed_week_hr.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            )
        )

    # Deduplicate calendars whose name carries replacement characters ('?' / '\ufffd')
    # or mojibake when an unambiguous sibling shares the exact working-time signature.
    alias_map: dict[str, str] = {c.xer_clndr_id: c.xer_clndr_id for c in parsed}
    by_sig: dict[_CalendarSignature, list[ParsedXerCalendar]] = defaultdict(list)
    for cal in parsed:
        by_sig[_calendar_signature(cal)].append(cal)

    canonical_list: list[ParsedXerCalendar] = []
    merged_ids: set[str] = set()
    for cal in parsed:
        if "?" not in cal.name and "\ufffd" not in cal.name:
            continue
        siblings = [
            s
            for s in by_sig[_calendar_signature(cal)]
            if s.xer_clndr_id != cal.xer_clndr_id
            and "?" not in s.name
            and "\ufffd" not in s.name
            and _corrupted_name_matches(cal.name, s.name)
        ]
        # Accept only unambiguous reconciliation (all matched siblings share one name).
        distinct_names = {s.name.strip().lower() for s in siblings}
        if len(distinct_names) == 1:
            target = siblings[0]
            cal.canonical_xer_id = target.xer_clndr_id
            alias_map[cal.xer_clndr_id] = target.xer_clndr_id
            merged_ids.add(cal.xer_clndr_id)
            warnings.append(
                f"Calendar {cal.xer_clndr_id} ({cal.name!r}) merged into identical calendar "
                f"{target.xer_clndr_id} ({target.name!r})."
            )

    # Repair clean mojibake display names if any remain, and drop merged duplicates.
    for cal in parsed:
        if cal.xer_clndr_id in merged_ids:
            continue
        repaired = _repair_mojibake(cal.name)
        if repaired and repaired != cal.name and "?" not in repaired and "\ufffd" not in repaired:
            cal.name = repaired
        canonical_list.append(cal)

    return canonical_list, alias_map, warnings


# ── Project selection ────────────────────────────────────────────────────────


def _row_proj_id(row: dict[str, str]) -> str:
    return row.get("proj_id", "").strip() or _DEFAULT_PROJ_ID


def _default_end_from_working_days(start_iso: str, duration_days: int) -> str:
    """Pure Mon-Fri inclusive end date matching ``end_from_working_days``."""
    cur = date.fromisoformat(start_iso)
    if duration_days <= 0:
        return start_iso
    counted = 1 if cur.weekday() < 5 else 0
    for _ in range(duration_days * 7 + 400):
        if counted >= duration_days:
            return cur.isoformat()
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            counted += 1
    return cur.isoformat()


def _lag_rule(project_row: dict[str, str] | None) -> str:
    value = str((project_row or {}).get(LAG_CALENDAR_FIELD) or "").strip()
    return value if value in LAG_RULES else LAG_PREDECESSOR


def _lag_hours_per_day(rule: str, pred_hpd: Decimal, succ_hpd: Decimal, project_hpd: Decimal) -> Decimal:
    if rule == LAG_24_HOUR:
        return Decimal("24")
    if rule == LAG_SUCCESSOR:
        return succ_hpd
    if rule == LAG_PROJECT:
        return project_hpd
    return pred_hpd


def select_primary_project(
    tables: dict[str, list[dict[str, str]]],
    primary_proj_id: str | None = None,
) -> str:
    """Choose the primary ``proj_id`` in a single- or multi-project XER file."""
    project_rows = tables.get("PROJECT", [])
    task_rows = tables.get("TASK", [])
    known_ids = {r.get("proj_id", "").strip() for r in project_rows if r.get("proj_id", "").strip()}
    known_ids |= {_row_proj_id(r) for r in task_rows}
    if not known_ids:
        return ""
    if primary_proj_id and primary_proj_id.strip() in known_ids:
        return primary_proj_id.strip()

    for proj in project_rows:
        pid = proj.get("proj_id", "").strip()
        if pid in known_ids and proj.get("export_flag", "").strip().upper() == "Y":
            return pid

    for opt in tables.get("SCHEDOPTIONS", []):
        pid = opt.get("proj_id", "").strip()
        if pid in known_ids:
            return pid

    task_counts = Counter(_row_proj_id(r) for r in task_rows)
    pred_counts = Counter(
        r.get("proj_id", "").strip() for r in tables.get("TASKPRED", []) if r.get("proj_id", "").strip()
    )
    rsrc_counts = Counter(
        r.get("proj_id", "").strip() for r in tables.get("TASKRSRC", []) if r.get("proj_id", "").strip()
    )
    return max(sorted(known_ids), key=lambda pid: (rsrc_counts[pid], pred_counts[pid], task_counts[pid]))


# ── Activity, resource, memo, financial period, and WBS builders ─────────────


def _build_resource_aggregates(
    tables: dict[str, list[dict[str, str]]],
    included_task_ids: set[str],
    warnings: list[str],
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    dict[str, dict[str, str]],
    set[str],
    int,
    int,
]:
    """Aggregate ``TASKRSRC``, ``RSRC``, ``RSRCCURVDATA``, and ``TRSRCFIN``."""
    rsrc_by_id = {r.get("rsrc_id", ""): r for r in tables.get("RSRC", []) if r.get("rsrc_id")}
    curve_by_id = {
        c.get("curv_id", ""): c.get("curv_name", "") for c in tables.get("RSRCCURVDATA", []) if c.get("curv_id")
    }
    task_code_by_id = {t.get("task_id", ""): t.get("task_code", "") for t in tables.get("TASK", []) if t.get("task_id")}

    tr_rows = [r for r in tables.get("TASKRSRC", []) if r.get("task_id", "") in included_task_ids]
    fixes = sanitize_inflated_unit_prices(tr_rows, task_code_by_id)
    if fixes:
        sample = fixes[0]
        warnings.append(
            f"Sanitized {len(fixes)} resource assignment unit price(s) inflated by powers of 10,000 "
            f"(e.g. {sample['task_code']}: {sample['before']} -> {sample['after']})."
        )

    # Optional financial-period actuals (FINDATES + TRSRCFIN).
    fin_dates: dict[str, str] = {}
    for fd in tables.get("FINDATES", []):
        fid = fd.get("fin_dates_id", "").strip()
        iso = _parse_iso_date(fd.get("start_date"))
        if fid and iso:
            fin_dates[fid] = iso
    taskrsrc_to_task: dict[str, str] = {
        r.get("taskrsrc_id", ""): r.get("task_id", "") for r in tr_rows if r.get("taskrsrc_id")
    }
    fin_periods_by_task: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    if fin_dates:
        for trf in tables.get("TRSRCFIN", []):
            trid = trf.get("taskrsrc_id", "")
            fid = trf.get("fin_dates_id", "")
            tid = taskrsrc_to_task.get(trid)
            period_key = fin_dates.get(fid)
            if not tid or not period_key:
                continue
            qty = parse_xer_decimal(trf.get("act_qty")) or Decimal("0")
            if qty != 0:
                fin_periods_by_task[tid][period_key] += qty

    resources_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    assignments_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    distinct_rsrc_ids: set[str] = set()
    unknown_rsrc = 0
    cost_planned: dict[str, Decimal] = defaultdict(Decimal)
    cost_actual: dict[str, Decimal] = defaultdict(Decimal)
    has_cost: set[str] = set()
    non_cost_budget_units: dict[str, Decimal] = defaultdict(Decimal)
    non_cost_actual_units: dict[str, Decimal] = defaultdict(Decimal)
    has_non_cost_units: set[str] = set()
    all_budget_units: dict[str, Decimal] = defaultdict(Decimal)
    all_actual_units: dict[str, Decimal] = defaultdict(Decimal)
    has_any_units: set[str] = set()

    for row in tr_rows:
        tid = row.get("task_id", "")
        rid = row.get("rsrc_id", "")
        if rid:
            distinct_rsrc_ids.add(rid)
        rsrc = rsrc_by_id.get(rid, {})
        if not rsrc:
            unknown_rsrc += 1
        curv_id = row.get("curv_id", "").strip()
        curv_name = curve_by_id.get(curv_id, "")

        units_dec = parse_xer_decimal(row.get("target_qty_per_hr"))
        units_f = float(units_dec) if units_dec is not None else None
        raw_t_qty = parse_xer_decimal(row.get("target_qty"))
        raw_t_cost = parse_xer_decimal(row.get("target_cost"))
        t_qty = raw_t_qty or Decimal("0")
        a_qty = (parse_xer_decimal(row.get("act_reg_qty")) or Decimal("0")) + (
            parse_xer_decimal(row.get("act_ot_qty")) or Decimal("0")
        )
        r_qty = parse_xer_decimal(row.get("remain_qty")) or Decimal("0")
        t_cost = raw_t_cost or Decimal("0")
        a_cost = (parse_xer_decimal(row.get("act_reg_cost")) or Decimal("0")) + (
            parse_xer_decimal(row.get("act_ot_cost")) or Decimal("0")
        )
        norm_type = _RESOURCE_TYPE_MAP.get(rsrc.get("rsrc_type") or row.get("rsrc_type") or "", "labor")
        rsrc_name = (rsrc.get("rsrc_name") or rsrc.get("rsrc_short_name") or f"Resource {rid}").strip()
        alloc_pct = round(min(1000.0, max(0.0, (units_f if units_f is not None else 1.0) * 100.0)), 2)

        resources_by_task[tid].append(
            {
                "name": rsrc_name[:255],
                "code": rsrc.get("rsrc_short_name", ""),
                "type": norm_type,
                "allocation_pct": alloc_pct,
                "target_qty": str(t_qty),
                "actual_qty": str(a_qty),
                "remain_qty": str(r_qty),
                "target_cost": str(t_cost),
                "actual_cost": str(a_cost),
                "curve_id": curv_id or None,
                "curve_name": curv_name or None,
            }
        )
        assignments_by_task[tid].append(
            {
                "rsrc_id": rid,
                "name": rsrc_name,
                "type": norm_type,
                "units": units_f,
                "qty": float(raw_t_qty) if raw_t_qty is not None else None,
                "cost": float(raw_t_cost) if raw_t_cost is not None else None,
            }
        )

        if t_cost != 0 or a_cost != 0:
            has_cost.add(tid)
            cost_planned[tid] += t_cost
            cost_actual[tid] += a_cost
        elif t_qty != 0 or a_qty != 0:
            has_non_cost_units.add(tid)
            non_cost_budget_units[tid] += t_qty
            non_cost_actual_units[tid] += a_qty

        if t_qty != 0 or a_qty != 0:
            has_any_units.add(tid)
            all_budget_units[tid] += t_qty
            all_actual_units[tid] += a_qty

    cp_out: dict[str, Decimal | None] = {tid: _quantize_20_4(cost_planned[tid]) for tid in has_cost}
    ca_out: dict[str, Decimal | None] = {tid: _quantize_20_4(cost_actual[tid]) for tid in has_cost}
    nc_bu: dict[str, Decimal | None] = {tid: _quantize_18_4(non_cost_budget_units[tid]) for tid in has_non_cost_units}
    nc_au: dict[str, Decimal | None] = {tid: _quantize_18_4(non_cost_actual_units[tid]) for tid in has_non_cost_units}
    all_bu: dict[str, Decimal | None] = {tid: _quantize_18_4(all_budget_units[tid]) for tid in has_any_units}
    all_au: dict[str, Decimal | None] = {tid: _quantize_18_4(all_actual_units[tid]) for tid in has_any_units}

    fin_out: dict[str, dict[str, str]] = {
        tid: {k: str(v.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)) for k, v in sorted(periods.items())}
        for tid, periods in fin_periods_by_task.items()
    }
    if unknown_rsrc > 0:
        warnings.append(f"{unknown_rsrc} resource assignments name a resource missing from RSRC; kept by id.")
    return (
        resources_by_task,
        assignments_by_task,
        cp_out,
        ca_out,
        nc_bu,
        nc_au,
        all_bu,
        all_au,
        fin_out,
        distinct_rsrc_ids,
        len(tr_rows),
        len(fixes),
    )


def _strip_memo_html(raw: str) -> str:
    cleaned = html.unescape(_HTML_TAG_RE.sub(" ", raw.replace("<br>", "\n")))
    return "\n".join(" ".join(line.split()) for line in cleaned.splitlines()).strip()


def _build_memos_by_task(
    tables: dict[str, list[dict[str, str]]], included_task_ids: set[str]
) -> dict[str, list[dict[str, str]]]:
    memo_types = {m.get("memo_type_id", ""): m.get("memo_type", "") for m in tables.get("MEMOTYPE", [])}
    out: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in tables.get("TASKMEMO", []):
        tid = row.get("task_id", "")
        text = _strip_memo_html(row.get("task_memo", ""))
        if tid in included_task_ids and text:
            out[tid].append({"type": memo_types.get(row.get("memo_type_id", ""), "Note"), "text": text})
    return out


def build_wbs_tree(
    tables: dict[str, list[dict[str, str]]],
    proj_ids: list[str],
    activities: list[ParsedXerActivity],
    *,
    single_project: bool = False,
) -> list[ParsedXerWbsNode]:
    """Build ordered WBS trees for ``proj_ids`` with cycle guards and rollups."""
    proj_set = set(proj_ids)
    raw_wbs = [w for w in tables.get("PROJWBS", []) if _row_proj_id(w) in proj_set]
    wbs_by_id = {w.get("wbs_id", "").strip(): w for w in raw_wbs if w.get("wbs_id", "").strip()}

    tasks_by_wbs: dict[str, list[ParsedXerActivity]] = defaultdict(list)
    for act in activities:
        if act.xer_wbs_id:
            tasks_by_wbs[act.xer_wbs_id].append(act)

    # Mark active WBS nodes (carrying tasks directly or through descendants).
    active_ids: set[str] = set()
    for act in activities:
        cur_id = act.xer_wbs_id
        depth = 0
        seen: set[str] = set()
        while cur_id and cur_id in wbs_by_id and cur_id not in seen and depth < _MAX_TREE_DEPTH:
            seen.add(cur_id)
            active_ids.add(cur_id)
            cur_id = wbs_by_id[cur_id].get("parent_wbs_id", "").strip()
            depth += 1

    # Compute deterministic levels and dot-joined codes with cycle protection.
    depth_cache: dict[str, int] = {}
    code_cache: dict[str, str] = {}
    parent_cache: dict[str, str | None] = {}

    def resolve_chain(wid: str) -> tuple[int, str, str | None]:
        if wid in depth_cache:
            return depth_cache[wid], code_cache[wid], parent_cache[wid]
        chain: list[dict[str, str]] = []
        seen: set[str] = set()
        cur_id: str | None = wid
        while cur_id and cur_id in wbs_by_id and cur_id not in seen and len(chain) < _MAX_TREE_DEPTH:
            seen.add(cur_id)
            node = wbs_by_id[cur_id]
            chain.append(node)
            pid = node.get("parent_wbs_id", "").strip() or None
            if pid and pid not in wbs_by_id:
                pid = None
            cur_id = pid
        chain.reverse()
        parts: list[str] = []
        for idx, node in enumerate(chain):
            nid = node.get("wbs_id", "").strip()
            short = node.get("wbs_short_name", "").strip() or nid
            is_proj_root = node.get("proj_node_flag", "").strip().upper() == "Y"
            if not (single_project and is_proj_root):
                parts.append(short)
            raw_parent = node.get("parent_wbs_id", "").strip() or None
            safe_parent = raw_parent if (idx > 0 and raw_parent == chain[idx - 1].get("wbs_id", "").strip()) else None
            depth_cache[nid] = idx
            code_cache[nid] = ".".join(parts) if parts else short
            parent_cache[nid] = safe_parent
        return depth_cache[wid], code_cache[wid], parent_cache[wid]

    nodes_by_id: dict[str, ParsedXerWbsNode] = {}
    for wid, row in wbs_by_id.items():
        level, full_code, safe_parent = resolve_chain(wid)
        short = row.get("wbs_short_name", "").strip() or wid
        name = _trunc((row.get("wbs_name") or short).strip(), 255)
        proj_id = _row_proj_id(row)
        is_proj_node = row.get("proj_node_flag", "").strip().upper() == "Y"
        is_root = is_proj_node or safe_parent is None
        nodes_by_id[wid] = ParsedXerWbsNode(
            xer_wbs_id=wid,
            proj_id=proj_id,
            parent_xer_wbs_id=safe_parent,
            code=_trunc(full_code, 50),
            full_code=full_code,
            name=name,
            level=level,
            sort_order=_safe_int(row.get("seq_num"), 0),
            is_project_root=is_root,
            has_tasks=wid in active_ids,
            metadata={
                "xer_wbs_id": wid,
                "xer_proj_id": proj_id,
                "xer_short_name": short,
                "full_wbs_code": full_code,
                "is_proj_node": is_proj_node,
            },
        )

    # Bottom-up rollups for dates, costs, and weighted progress.
    children_by_parent: dict[str, list[str]] = defaultdict(list)
    for wid, node in nodes_by_id.items():
        if node.parent_xer_wbs_id and node.parent_xer_wbs_id in nodes_by_id:
            children_by_parent[node.parent_xer_wbs_id].append(wid)

    ordered_desc = sorted(nodes_by_id.values(), key=lambda n: (-n.level, n.sort_order, n.full_code))
    for node in ordered_desc:
        starts: list[str] = []
        ends: list[str] = []
        total_cost_plan = Decimal("0")
        total_cost_act = Decimal("0")
        any_cost = False
        weighted_pct_num = Decimal("0")
        weighted_pct_den = Decimal("0")
        dur_pct_num = Decimal("0")
        dur_pct_den = Decimal("0")

        for act in tasks_by_wbs.get(node.xer_wbs_id, []):
            if act.start_date:
                starts.append(act.start_date)
            if act.end_date:
                ends.append(act.end_date)
            pct = parse_xer_decimal(act.progress_pct) or Decimal("0")
            if act.cost_planned is not None:
                any_cost = True
                total_cost_plan += act.cost_planned
                weighted_pct_num += act.cost_planned * pct
                weighted_pct_den += act.cost_planned
            if act.cost_actual is not None:
                any_cost = True
                total_cost_act += act.cost_actual
            dur_w = Decimal(max(1, act.duration_days))
            dur_pct_num += dur_w * pct
            dur_pct_den += dur_w

        for cid in children_by_parent.get(node.xer_wbs_id, []):
            child = nodes_by_id[cid]
            if not child.has_tasks:
                continue
            if child.start_date:
                starts.append(child.start_date)
            if child.end_date:
                ends.append(child.end_date)
            child_pct = parse_xer_decimal(child.progress_pct) or Decimal("0")
            if child.cost_planned is not None:
                any_cost = True
                total_cost_plan += child.cost_planned
                weighted_pct_num += child.cost_planned * child_pct
                weighted_pct_den += child.cost_planned
            if child.cost_actual is not None:
                any_cost = True
                total_cost_act += child.cost_actual
            dur_w = Decimal(max(1, child.duration_days))
            dur_pct_num += dur_w * child_pct
            dur_pct_den += dur_w

        if starts:
            node.start_date = min(starts)
        if ends:
            node.end_date = max(ends)
        if node.start_date and node.end_date:
            try:
                node.duration_days = max(
                    0, (date.fromisoformat(node.end_date) - date.fromisoformat(node.start_date)).days
                )
            except ValueError:
                node.duration_days = 0
        if any_cost:
            node.cost_planned = _quantize_20_4(total_cost_plan)
            node.cost_actual = _quantize_20_4(total_cost_act)
        if weighted_pct_den > 0:
            node.progress_pct = _format_pct(weighted_pct_num / weighted_pct_den)
        elif dur_pct_den > 0:
            node.progress_pct = _format_pct(dur_pct_num / dur_pct_den)

    return sorted(nodes_by_id.values(), key=lambda n: (n.level, n.proj_id, n.sort_order, n.full_code))


def build_relationships(
    tables: dict[str, list[dict[str, str]]],
    included_task_ids: set[str],
    task_cal_hours: dict[str, Decimal],
    default_hours_per_day: Decimal,
    warnings: list[str],
    *,
    lag_basis: str = LAG_PREDECESSOR,
    project_hours_per_day: Decimal | None = None,
) -> tuple[list[ParsedXerRelationship], list[dict[str, Any]], int]:
    """Deduplicate ``TASKPRED`` edges and preserve parallel links in metadata."""
    grouped: dict[tuple[str, str], list[tuple[str, int, str]]] = defaultdict(list)
    external_links: list[dict[str, Any]] = []

    for row in tables.get("TASKPRED", []):
        pred_id = row.get("pred_task_id", "").strip()
        succ_id = row.get("task_id", "").strip()
        if not pred_id or not succ_id or pred_id == succ_id:
            continue
        raw_type = row.get("pred_type", "PR_FS").strip()
        rel_type = _REL_TYPE_MAP.get(raw_type, "FS")
        lag_hr_raw = row.get("lag_hr_cnt", "").strip()
        lag_hr = parse_xer_decimal(lag_hr_raw) or Decimal("0")
        proj_hpd = project_hours_per_day if project_hours_per_day is not None else default_hours_per_day
        cal_hr = _lag_hours_per_day(
            lag_basis,
            task_cal_hours.get(pred_id, default_hours_per_day),
            task_cal_hours.get(succ_id, default_hours_per_day),
            proj_hpd,
        )
        lag_days = _round_hours_to_days(lag_hr, cal_hr)

        if pred_id in included_task_ids and succ_id in included_task_ids:
            grouped[(pred_id, succ_id)].append((rel_type, lag_days, lag_hr_raw or "0"))
        elif pred_id in included_task_ids or succ_id in included_task_ids:
            external_links.append(
                {
                    "pred_xer_task_id": pred_id,
                    "succ_xer_task_id": succ_id,
                    "relationship_type": rel_type,
                    "lag_days": lag_days,
                    "lag_hr_cnt": lag_hr_raw or "0",
                }
            )

    canonical: list[ParsedXerRelationship] = []
    merged_count = 0
    for (pred_id, succ_id), edges in grouped.items():
        # Deterministic election: FS > SS > FF > SF, then largest lag_days.
        ordered = sorted(edges, key=lambda e: (_REL_PRIORITY.get(e[0], 9), -e[1], e[2]))
        win_type, win_lag, win_hr = ordered[0]
        extras = ordered[1:]
        parallel: list[dict[str, Any]] = []
        if extras:
            merged_count += len(extras)
            parallel = [{"type": t, "lag_days": ld, "lag_hr_cnt": lh} for t, ld, lh in extras]
        meta: dict[str, Any] = {"xer_lag_hr_cnt": win_hr}
        if lag_basis == LAG_24_HOUR and win_lag != 0:
            meta[LAG_FORMAT_KEY] = LAG_ELAPSED
        if parallel:
            meta["parallel_xer_links"] = parallel
        canonical.append(
            ParsedXerRelationship(
                pred_xer_task_id=pred_id,
                succ_xer_task_id=succ_id,
                relationship_type=win_type,
                lag_days=win_lag,
                parallel_links=parallel,
                metadata=meta,
            )
        )

    if merged_count > 0:
        warnings.append(
            f"Merged {merged_count} parallel relationship edge(s) sharing the same predecessor/successor pair; "
            "secondary edges are preserved in relationship metadata."
        )

    return canonical, external_links, merged_count


def build_activity_codes(
    tables: dict[str, list[dict[str, str]]],
    included_task_ids: set[str],
    options: XerImportOptions,
) -> tuple[list[ParsedXerCodeDictionary], int]:
    """Build hierarchical activity code dictionaries assigned to imported tasks."""
    if not options.import_codes:
        return [], 0

    type_rows = tables.get("ACTVTYPE", [])
    code_rows = tables.get("ACTVCODE", [])
    assign_rows = tables.get("TASKACTV", [])

    code_by_id = {c.get("actv_code_id", "").strip(): c for c in code_rows if c.get("actv_code_id", "").strip()}
    assigns_by_type: dict[str, list[tuple[str, str]]] = defaultdict(list)
    used_codes_by_type: dict[str, set[str]] = defaultdict(set)

    for row in assign_rows:
        tid = row.get("task_id", "").strip()
        type_id = row.get("actv_code_type_id", "").strip()
        cid = row.get("actv_code_id", "").strip()
        if tid in included_task_ids and type_id and cid in code_by_id:
            assigns_by_type[type_id].append((tid, cid))
            used_codes_by_type[type_id].add(cid)

    dictionaries: list[ParsedXerCodeDictionary] = []
    filtered_count = 0
    seen_dict_names: set[str] = set()

    for idx, t_row in enumerate(type_rows):
        type_id = t_row.get("actv_code_type_id", "").strip()
        name = _trunc((t_row.get("actv_code_type") or f"Code {type_id}").strip(), 255)
        if not type_id:
            continue
        if _matches_excluded_prefix(name, options.exclude_code_prefixes):
            filtered_count += 1
            continue
        type_assigns = assigns_by_type.get(type_id, [])
        if options.only_used_codes_and_udfs and not type_assigns:
            continue

        dict_name = name
        if dict_name.lower() in seen_dict_names:
            suffix = f" ({type_id})"
            dict_name = f"{name[: 255 - len(suffix)]}{suffix}"
        seen_dict_names.add(dict_name.lower())

        # Keep every referenced code plus its full ancestor chain (cycle-guarded).
        needed_ids: set[str] = set()
        for cid in used_codes_by_type.get(type_id, set()):
            cur: str | None = cid
            depth = 0
            seen: set[str] = set()
            while cur and cur in code_by_id and cur not in seen and depth < _MAX_TREE_DEPTH:
                seen.add(cur)
                needed_ids.add(cur)
                parent_id = code_by_id[cur].get("parent_actv_code_id", "").strip() or None
                if parent_id and parent_id not in code_by_id:
                    parent_id = None
                cur = parent_id
                depth += 1

        # Compute depths cleanly.
        node_depth: dict[str, int] = {}
        node_parent: dict[str, str | None] = {}
        for cid in needed_ids:
            chain: list[str] = []
            seen = set()
            cur = cid
            while cur and cur in needed_ids and cur not in seen and len(chain) < _MAX_TREE_DEPTH:
                seen.add(cur)
                chain.append(cur)
                pid = code_by_id[cur].get("parent_actv_code_id", "").strip() or None
                cur = pid if pid in needed_ids else None
            chain.reverse()
            for depth_i, nid in enumerate(chain):
                node_depth[nid] = depth_i
                node_parent[nid] = chain[depth_i - 1] if depth_i > 0 else None

        # Sort topologically and disambiguate any sibling code collisions.
        sorted_ids = sorted(
            needed_ids,
            key=lambda cid: (
                node_depth.get(cid, 0),
                _safe_int(code_by_id[cid].get("seq_num"), 0),
                code_by_id[cid].get("short_name", ""),
                cid,
            ),
        )
        used_sibling_codes: dict[tuple[str | None, str], int] = defaultdict(int)
        nodes: list[ParsedXerCodeNode] = []
        for cid in sorted_ids:
            crow = code_by_id[cid]
            parent_id = node_parent.get(cid)
            raw_code = _trunc((crow.get("short_name") or cid).strip(), 100)
            sib_key = (parent_id, raw_code)
            if used_sibling_codes[sib_key] > 0:
                suffix = f"~{used_sibling_codes[sib_key]}"
                final_code = f"{raw_code[: 100 - len(suffix)]}{suffix}"
            else:
                final_code = raw_code
            used_sibling_codes[sib_key] += 1
            raw_color = crow.get("color", "").strip()
            color = _trunc(raw_color if raw_color.startswith("#") else "", 20)
            nodes.append(
                ParsedXerCodeNode(
                    xer_code_id=cid,
                    parent_xer_code_id=parent_id,
                    code=final_code,
                    label=_trunc((crow.get("actv_code_name") or raw_code).strip(), 255),
                    color=color,
                    depth=node_depth.get(cid, 0),
                    sort_order=_safe_int(crow.get("seq_num"), 0),
                )
            )

        # Deduplicate assignments per task (single-valued per dictionary in ERP).
        dedup_assigns: list[tuple[str, str]] = []
        seen_tasks: set[str] = set()
        for tid, cid in type_assigns:
            if tid not in seen_tasks:
                seen_tasks.add(tid)
                dedup_assigns.append((tid, cid))

        dictionaries.append(
            ParsedXerCodeDictionary(
                xer_type_id=type_id,
                name=dict_name,
                scope=t_row.get("actv_code_type_scope", "").strip(),
                sort_order=_safe_int(t_row.get("seq_num"), idx),
                nodes=nodes,
                assignments=dedup_assigns,
            )
        )

    return dictionaries, filtered_count


def _map_udf_type(logical_data_type: str) -> str:
    ldt = logical_data_type.strip().upper()
    if ldt in ("FT_INT", "FT_FLOAT", "FT_FLOAT_2_DECIMALS", "FT_COST"):
        return "number"
    if ldt in ("FT_START_DATE", "FT_END_DATE"):
        return "date"
    return "text"


def build_udfs(
    tables: dict[str, list[dict[str, str]]],
    included_task_ids: set[str],
    options: XerImportOptions,
) -> tuple[list[ParsedXerUdf], int]:
    """Build typed task UDF definitions and values, applying generic filters."""
    if not options.import_udfs:
        return [], 0

    raw_types = [u for u in tables.get("UDFTYPE", []) if u.get("table_name", "").strip().upper() == "TASK"]
    values_by_type: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in tables.get("UDFVALUE", []):
        fk_id = row.get("fk_id", "").strip()
        utid = row.get("udf_type_id", "").strip()
        if fk_id in included_task_ids and utid:
            values_by_type[utid].append(row)

    udfs: list[ParsedXerUdf] = []
    used_keys: set[str] = set()
    filtered_count = 0

    for idx, u_row in enumerate(raw_types):
        utid = u_row.get("udf_type_id", "").strip()
        label = _trunc((u_row.get("udf_type_label") or u_row.get("udf_type_name") or f"UDF {utid}").strip(), 255)
        if not utid:
            continue
        if options.exclude_msp_baseline_udfs and _MSP_BASELINE_UDF_RE.search(label):
            filtered_count += 1
            continue
        if _matches_excluded_prefix(label, options.exclude_udf_prefixes):
            filtered_count += 1
            continue

        raw_vals = values_by_type.get(utid, [])
        if options.only_used_codes_and_udfs and not raw_vals:
            continue

        declared_type = _map_udf_type(u_row.get("logical_data_type", "FT_TEXT"))
        effective_type = declared_type
        typed_pairs: list[tuple[str, Any]] = []
        raw_text_pairs: list[tuple[str, str]] = []
        seen_tasks: set[str] = set()
        fallback_to_text = False

        for vrow in raw_vals:
            tid = vrow.get("fk_id", "").strip()
            if tid in seen_tasks:
                continue
            raw_text = (
                vrow.get("udf_text") or vrow.get("udf_number") or vrow.get("udf_date") or vrow.get("udf_code_id") or ""
            ).strip()
            if not raw_text:
                continue
            seen_tasks.add(tid)
            raw_text_pairs.append((tid, raw_text))
            if effective_type == "number":
                dec = parse_xer_decimal(vrow.get("udf_number") or raw_text)
                q = _quantize_18_4(dec)
                if q is None:
                    fallback_to_text = True
                else:
                    typed_pairs.append((tid, q))
            elif effective_type == "date":
                iso = _parse_iso_date(vrow.get("udf_date") or raw_text)
                if iso is None:
                    fallback_to_text = True
                else:
                    typed_pairs.append((tid, iso))
            else:
                typed_pairs.append((tid, raw_text))

        if not raw_text_pairs:
            continue
        if fallback_to_text:
            effective_type = "text"
            typed_pairs = list(raw_text_pairs)

        base_key = _slugify_key(label, f"udf_{utid}", 64)
        key = base_key
        counter = 2
        while key in used_keys:
            suffix = f"_{counter}"
            key = f"{base_key[: 64 - len(suffix)]}{suffix}"
            counter += 1
        used_keys.add(key)

        udfs.append(
            ParsedXerUdf(
                xer_udf_type_id=utid,
                key=key,
                label=label,
                value_type=effective_type,
                sort_order=idx,
                values=typed_pairs,
            )
        )

    return udfs, filtered_count


# ── Diagnostics (DCMA-style & progress hygiene) ──────────────────────────────


def compute_xer_diagnostics(
    activities: list[ParsedXerActivity],
    relationships: list[ParsedXerRelationship],
    raw_task_by_id: dict[str, dict[str, str]],
    data_date: str | None,
    parallel_merged: int,
    inflated_prices_fixed: int,
    date_order_issues: int,
) -> dict[str, Any]:
    """Compute non-blocking logic and status-hygiene diagnostics for a bundle."""
    total = len(activities)
    incomplete = [a for a in activities if a.status != "completed"]
    completed = [a for a in activities if a.status == "completed"]
    n_inc = len(incomplete)

    has_pred = {r.succ_xer_task_id for r in relationships}
    has_succ = {r.pred_xer_task_id for r in relationships}

    missing_pred = sum(1 for a in incomplete if a.xer_task_id not in has_pred)
    missing_succ = sum(1 for a in incomplete if a.xer_task_id not in has_succ)
    leads = sum(1 for r in relationships if r.lag_days < 0)
    pos_lags = sum(1 for r in relationships if r.lag_days > 0)
    fs_count = sum(1 for r in relationships if r.relationship_type == "FS")
    n_rels = len(relationships)
    fs_pct = round((100.0 * fs_count / n_rels), 2) if n_rels else 0.0

    hard_constraints = sum(1 for a in incomplete if str(a.metadata.get("xer_cstr_type", "")) in _HARD_CONSTRAINTS)
    high_float = sum(1 for a in incomplete if a.total_float is not None and a.total_float > _HIGH_THRESHOLD_DAYS)
    neg_float = sum(1 for a in incomplete if a.total_float is not None and a.total_float < 0)
    high_dur = sum(1 for a in incomplete if a.activity_type == "task" and a.duration_days > _HIGH_THRESHOLD_DAYS)
    cstr_on_completed = sum(1 for a in completed if a.metadata.get("xer_cstr_type"))
    active_100_phys = sum(
        1
        for a in activities
        if a.status == "in_progress" and (parse_xer_decimal(a.progress_pct) or Decimal("0")) >= Decimal("100")
    )
    active_100_units = sum(
        1
        for a in activities
        if a.status == "in_progress"
        and a.budgeted_units is not None
        and a.budgeted_units > 0
        and a.installed_units is not None
        and (a.installed_units / a.budgeted_units) >= Decimal("0.9999")
    )

    oos_count = 0
    for rel in relationships:
        pred_raw = raw_task_by_id.get(rel.pred_xer_task_id, {})
        succ_raw = raw_task_by_id.get(rel.succ_xer_task_id, {})
        p_as = _parse_datetime(pred_raw.get("act_start_date"))
        p_af = _parse_datetime(pred_raw.get("act_end_date"))
        s_as = _parse_datetime(succ_raw.get("act_start_date"))
        s_af = _parse_datetime(succ_raw.get("act_end_date"))
        rt = rel.relationship_type
        if (
            (rt == "FS" and s_as and (not p_af or s_as < p_af))
            or (rt == "SS" and s_as and not p_as)
            or (rt == "FF" and s_af and (not p_af or s_af < p_af))
        ):
            oos_count += 1

    dd_dt = _parse_datetime(data_date)
    future_actuals = 0
    if dd_dt is not None:
        for a in activities:
            raw = raw_task_by_id.get(a.xer_task_id, {})
            as_dt = _parse_datetime(raw.get("act_start_date"))
            af_dt = _parse_datetime(raw.get("act_end_date"))
            if (as_dt and as_dt > dd_dt) or (af_dt and af_dt > dd_dt):
                future_actuals += 1

    return {
        "total_tasks": total,
        "incomplete_tasks": n_inc,
        "completed_tasks": len(completed),
        "total_relationships": n_rels,
        "parallel_links_merged": parallel_merged,
        "missing_predecessor": missing_pred,
        "missing_successor": missing_succ,
        "leads_count": leads,
        "positive_lags_count": pos_lags,
        "fs_count": fs_count,
        "fs_pct": fs_pct,
        "hard_constraints_count": hard_constraints,
        "high_float_count": high_float,
        "negative_float_count": neg_float,
        "high_duration_count": high_dur,
        "out_of_sequence_links": oos_count,
        "active_100_physical_count": active_100_phys,
        "active_100_units_count": active_100_units,
        "constraints_on_completed_count": cstr_on_completed,
        "date_order_issues_count": date_order_issues,
        "future_actuals_count": future_actuals,
        "inflated_unit_prices_fixed": inflated_prices_fixed,
    }


# ── Top-level entry point ────────────────────────────────────────────────────


def _build_bundle(
    tables: dict[str, list[dict[str, str]]],
    proj_ids: list[str],
    primary_proj_id: str,
    project_rows_by_id: dict[str, dict[str, str]],
    cal_by_id: dict[str, ParsedXerCalendar],
    alias_map: dict[str, str],
    options: XerImportOptions,
    header: list[str],
    decimal_sep: str,
    warnings: list[str],
    is_unified: bool,
    end_date_fn: Callable[[str, int], str] | None = None,
) -> tuple[ParsedXerScheduleBundle, int, set[str]]:
    """Assemble one schedule bundle (activities, WBS, relationships, diagnostics)."""
    proj_set = set(proj_ids)
    single_project = len(proj_ids) == 1
    derive_end = end_date_fn or _default_end_from_working_days
    raw_tasks = [t for t in tables.get("TASK", []) if _row_proj_id(t) in proj_set]
    raw_task_by_id = {t.get("task_id", "").strip(): t for t in raw_tasks if t.get("task_id", "").strip()}
    included_task_ids = set(raw_task_by_id.keys())

    # Detect external subprojects lacking internal logic links (for anchoring).
    internal_link_count: Counter[str] = Counter()
    cross_link_count: Counter[str] = Counter()
    for pred in tables.get("TASKPRED", []):
        p_id = pred.get("pred_task_id", "").strip()
        s_id = pred.get("task_id", "").strip()
        tp = raw_task_by_id.get(p_id)
        ts = raw_task_by_id.get(s_id)
        if not tp or not ts or p_id == s_id:
            continue
        p_proj = _row_proj_id(tp)
        s_proj = _row_proj_id(ts)
        if p_proj == s_proj:
            internal_link_count[p_proj] += 1
        else:
            cross_link_count[p_proj] += 1
            cross_link_count[s_proj] += 1

    anchor_projects: set[str] = set()
    if is_unified and options.anchor_external_subprojects:
        for pid in proj_ids:
            if pid != primary_proj_id and internal_link_count[pid] == 0 and cross_link_count[pid] > 0:
                anchor_projects.add(pid)

    (
        resources_by_task,
        assignments_by_task,
        cp_by_task,
        ca_by_task,
        nc_bu_by_task,
        nc_au_by_task,
        all_bu_by_task,
        all_au_by_task,
        fin_by_task,
        distinct_rsrc_ids,
        rsrc_assign_count,
        inflated_fixed,
    ) = _build_resource_aggregates(tables, included_task_ids, warnings)
    memos_by_task = _build_memos_by_task(tables, included_task_ids)

    # Pre-build WBS code lookup for task.wbs_code population.
    wbs_rows_by_id = {
        w.get("wbs_id", "").strip(): w
        for w in tables.get("PROJWBS", [])
        if w.get("wbs_id", "").strip() and _row_proj_id(w) in proj_set
    }

    def wbs_code_for(wid: str) -> str:
        parts: list[str] = []
        seen: set[str] = set()
        cur = wid
        while cur and cur in wbs_rows_by_id and cur not in seen and len(parts) < _MAX_TREE_DEPTH:
            seen.add(cur)
            node = wbs_rows_by_id[cur]
            if not (single_project and node.get("proj_node_flag", "").strip().upper() == "Y"):
                parts.append(node.get("wbs_short_name", "").strip() or cur)
            cur = node.get("parent_wbs_id", "").strip()
        parts.reverse()
        return _trunc(".".join(parts), 50)

    primary_proj = project_rows_by_id.get(primary_proj_id, {})
    data_date = _parse_iso_date(primary_proj.get("last_recalc_date")) or _parse_iso_date(primary_proj.get("data_date"))
    plan_start = _parse_iso_date(primary_proj.get("plan_start_date"))
    known_starts = sorted(
        iso
        for t in raw_tasks
        for k in ("target_start_date", "act_start_date", "early_start_date")
        if (iso := _parse_iso_date(t.get(k))) is not None
    )
    anchor_date = plan_start or data_date or (known_starts[0] if known_starts else "")
    anchor_source = "the project start" if plan_start else ("the data date" if data_date else "the earliest date")
    no_dates_error = False
    default_cal_id = alias_map.get(primary_proj.get("clndr_id", "").strip(), primary_proj.get("clndr_id", "").strip())
    default_cal = cal_by_id.get(default_cal_id) if default_cal_id else None
    project_hpd = default_cal.work_hours_per_day if default_cal else options.default_hours_per_day

    activities: list[ParsedXerActivity] = []
    task_cal_hours: dict[str, Decimal] = {}
    date_order_issues = 0
    anchored_count = 0

    for idx, row in enumerate(raw_tasks):
        tid = row.get("task_id", "").strip()
        if not tid:
            continue
        pid = _row_proj_id(row)
        wid = row.get("wbs_id", "").strip()
        raw_cid = row.get("clndr_id", "").strip()
        canon_cid = alias_map.get(raw_cid, raw_cid) or (default_cal_id if default_cal_id in cal_by_id else None)
        cal_obj = cal_by_id.get(canon_cid) if canon_cid else None
        hrs_per_day = cal_obj.work_hours_per_day if cal_obj else options.default_hours_per_day
        task_cal_hours[tid] = hrs_per_day

        raw_type = row.get("task_type", "TT_Task").strip()
        if "Mile" in raw_type:
            activity_type = "milestone"
        elif "WBS" in raw_type or raw_type == "TT_Summary":
            activity_type = "summary"
        else:
            activity_type = "task"

        phys_pct = parse_xer_decimal(row.get("phys_complete_pct"))
        raw_status = row.get("status_code", "").strip()
        if raw_status == "TK_Complete":
            status = "completed"
        elif raw_status == "TK_Active":
            status = "in_progress"
        elif raw_status:
            status = "not_started"
        elif phys_pct is not None and phys_pct >= Decimal("100"):
            status = "completed"
        elif phys_pct is not None and phys_pct > Decimal("0"):
            status = "in_progress"
        else:
            status = "not_started"

        target_drtn_hr = parse_xer_decimal(row.get("target_drtn_hr_cnt")) or Decimal("0")
        remain_drtn_hr = parse_xer_decimal(row.get("remain_drtn_hr_cnt"))
        if activity_type == "milestone":
            duration_days = 0
            remaining_duration: int | None = 0
        else:
            rounded_dur = _round_hours_to_days(target_drtn_hr, hrs_per_day)
            duration_days = max(1, rounded_dur) if target_drtn_hr > 0 else max(0, rounded_dur)
            remaining_duration = (
                max(0, _round_hours_to_days(remain_drtn_hr, hrs_per_day)) if remain_drtn_hr is not None else None
            )

        # Status-aware start and finish date extraction.
        act_s = _parse_iso_date(row.get("act_start_date"))
        act_f = _parse_iso_date(row.get("act_end_date"))
        early_s = _parse_iso_date(row.get("early_start_date"))
        early_f = _parse_iso_date(row.get("early_end_date"))
        late_s = _parse_iso_date(row.get("late_start_date"))
        late_f = _parse_iso_date(row.get("late_end_date"))
        tgt_s = _parse_iso_date(row.get("target_start_date"))
        tgt_f = _parse_iso_date(row.get("target_end_date"))
        rem_f = _parse_iso_date(row.get("reend_date"))

        if status == "completed":
            start_date = act_s or tgt_s or early_s
            end_date = act_f or tgt_f or early_f or start_date
        elif status == "in_progress":
            start_date = act_s or tgt_s or early_s
            end_date = rem_f or early_f or tgt_f or start_date
        else:
            start_date = early_s or tgt_s
            end_date = early_f or tgt_f

        if activity_type == "milestone":
            if start_date and not end_date:
                end_date = start_date
            elif end_date and not start_date:
                start_date = end_date

        task_code = row.get("task_code", "").strip() or f"ACT-{idx + 1:05d}"
        dates_derived = ""
        if not start_date and end_date:
            start_date = end_date
            dates_derived = "start set to the finish"
        elif not start_date:
            if not anchor_date:
                no_dates_error = True
                start_date = ""
                end_date = ""
            else:
                start_date = anchor_date
                dates_derived = f"start set to {anchor_source} {anchor_date}"
        if start_date and not end_date:
            end_date = derive_end(start_date, duration_days)
            dates_derived = (dates_derived + ", " if dates_derived else "") + "finish counted from the duration"
        if dates_derived:
            warnings.append(f"Task {task_code or tid}: no date in the file; {dates_derived}. Check it.")

        # Validate date ordering without rejecting the import.
        suspend_dt = _parse_datetime(row.get("suspend_date"))
        resume_dt = _parse_datetime(row.get("resume_date"))
        if suspend_dt and resume_dt and resume_dt <= suspend_dt:
            date_order_issues += 1
        act_s_dt = _parse_datetime(row.get("act_start_date"))
        act_f_dt = _parse_datetime(row.get("act_end_date"))
        if act_s_dt and act_f_dt and act_f_dt < act_s_dt:
            date_order_issues += 1
        es_dt = _parse_datetime(row.get("early_start_date"))
        ef_dt = _parse_datetime(row.get("early_end_date"))
        if es_dt and ef_dt and ef_dt < es_dt:
            date_order_issues += 1

        tf_hr = parse_xer_decimal(row.get("total_float_hr_cnt"))
        ff_hr = parse_xer_decimal(row.get("free_float_hr_cnt"))
        total_float = (
            _round_hours_to_days(tf_hr, hrs_per_day) if (tf_hr is not None and status != "completed") else None
        )
        free_float = _round_hours_to_days(ff_hr, hrs_per_day) if (ff_hr is not None and status != "completed") else None
        is_critical = status != "completed" and (
            (tf_hr is not None and tf_hr <= 0) or row.get("driving_path_flag", "").strip().upper() == "Y"
        )

        pct_type = _PCT_TYPE_MAP.get(row.get("complete_pct_type", "").strip(), "physical")
        if status == "completed":
            pct_val = Decimal("100")
        elif (
            pct_type == "duration"
            and (phys_pct is None or phys_pct == 0)
            and target_drtn_hr > 0
            and remain_drtn_hr is not None
        ):
            pct_val = Decimal("100") * (target_drtn_hr - remain_drtn_hr) / target_drtn_hr
        else:
            pct_val = phys_pct if phys_pct is not None else Decimal("0")
        progress_pct = _format_pct(pct_val)

        raw_cstr = row.get("cstr_type", "").strip()
        constraint_type = _CONSTRAINT_MAP.get(raw_cstr) if raw_cstr else None
        constraint_date = _parse_iso_date(row.get("cstr_date")) if raw_cstr else None

        meta: dict[str, Any] = {
            "source": "xer_import",
            "xer_task_id": tid,
            "xer_proj_id": pid,
            "xer_wbs_id": wid,
            "xer_task_type": raw_type,
            "xer_status_code": raw_status
            or (
                "TK_Complete" if status == "completed" else ("TK_Active" if status == "in_progress" else "TK_NotStart")
            ),
        }
        if canon_cid and canon_cid in cal_by_id:
            meta["xer_clndr_id"] = canon_cid
        if dates_derived:
            meta["xer_dates_derived"] = dates_derived
        if assignments_by_task.get(tid):
            meta["xer_assignments"] = assignments_by_task[tid]
        if raw_cstr:
            meta["xer_cstr_type"] = raw_cstr
        if memos_by_task.get(tid):
            meta["xer_memos"] = memos_by_task[tid]
        if fin_by_task.get(tid):
            meta["xer_financial_periods"] = fin_by_task[tid]

        if pid in anchor_projects and status != "completed" and not raw_cstr and early_s:
            constraint_type = "start_no_earlier"
            constraint_date = early_s
            meta["xer_external_anchor"] = True
            anchored_count += 1

        if pct_type == "units":
            budgeted_units = all_bu_by_task.get(tid)
            installed_units = all_au_by_task.get(tid)
        else:
            budgeted_units = nc_bu_by_task.get(tid)
            installed_units = nc_au_by_task.get(tid)

        task_name = row.get("task_name", "").strip() or task_code
        memo_entries = memos_by_task.get(tid, [])
        description = "\n\n".join(m["text"] for m in memo_entries if m.get("text")) if memo_entries else task_name
        if activity_type == "milestone":
            color = "#dc2626"
        elif is_critical:
            color = "#ef4444"
        else:
            color = "#0071e3"

        activities.append(
            ParsedXerActivity(
                xer_task_id=tid,
                proj_id=pid,
                xer_wbs_id=wid,
                wbs_code=wbs_code_for(wid),
                activity_code=_trunc(task_code, 50),
                name=_trunc(task_name, 255),
                description=description,
                activity_type=activity_type,
                status=status,
                start_date=start_date,
                end_date=end_date or "",
                duration_days=duration_days,
                remaining_duration=remaining_duration,
                progress_pct=progress_pct,
                percent_complete_type=pct_type,
                early_start=early_s,
                early_finish=early_f,
                late_start=late_s,
                late_finish=late_f,
                total_float=total_float,
                free_float=free_float,
                is_critical=is_critical,
                constraint_type=constraint_type,
                constraint_date=constraint_date,
                suspended_at=_parse_iso_date(row.get("suspend_date")),
                resumed_at=_parse_iso_date(row.get("resume_date")),
                xer_clndr_id=canon_cid if canon_cid in cal_by_id else None,
                cost_planned=cp_by_task.get(tid),
                cost_actual=ca_by_task.get(tid),
                budgeted_units=budgeted_units,
                installed_units=installed_units,
                resources=resources_by_task.get(tid, []),
                color=color,
                sort_order=idx + 1,
                actual_start=act_s,
                actual_end=act_f,
                metadata=meta,
            )
        )

    if anchored_count > 0:
        warnings.append(
            f"Anchored {anchored_count} incomplete task(s) from external subproject(s) lacking internal logic links "
            "using start_no_earlier at their early start date."
        )

    lag_basis = _lag_rule(primary_proj)
    relationships, external_links, parallel_merged = build_relationships(
        tables,
        included_task_ids,
        task_cal_hours,
        options.default_hours_per_day,
        warnings,
        lag_basis=lag_basis,
        project_hours_per_day=project_hpd,
    )
    wbs_nodes = build_wbs_tree(tables, proj_ids, activities, single_project=single_project)
    diagnostics = compute_xer_diagnostics(
        activities,
        relationships,
        raw_task_by_id,
        data_date,
        parallel_merged,
        inflated_fixed,
        date_order_issues,
    )

    starts = [a.start_date for a in activities if a.start_date]
    ends = [a.end_date for a in activities if a.end_date]
    bundle_name = primary_proj.get("proj_short_name") or f"XER-{primary_proj_id}"

    bundle = ParsedXerScheduleBundle(
        proj_ids=proj_ids,
        primary_proj_id=primary_proj_id,
        name=_trunc(bundle_name.strip(), 255),
        data_date=data_date,
        start_date=min(starts) if starts else None,
        end_date=max(ends) if ends else None,
        wbs_nodes=wbs_nodes,
        activities=activities,
        relationships=relationships,
        external_relationships=external_links,
        diagnostics=diagnostics,
        metadata={
            "header": header,
            "decimal_separator": decimal_sep,
            "proj_ids": proj_ids,
            "primary_proj_id": primary_proj_id,
            "anchored_external_tasks": anchored_count,
            "parallel_relationships_merged": parallel_merged,
            "no_dates_error": no_dates_error,
            "raw_project_row": dict(primary_proj) if primary_proj else {},
            "sched_options": next(
                (s for s in tables.get("SCHEDOPTIONS", []) if s.get("proj_id", "").strip() == primary_proj_id),
                tables.get("SCHEDOPTIONS", [{}])[0] if tables.get("SCHEDOPTIONS") else {},
            ),
        },
    )
    return bundle, rsrc_assign_count, distinct_rsrc_ids


def parse_xer_document(
    content: str,
    options: XerImportOptions | None = None,
    *,
    end_date_fn: Callable[[str, int], str] | None = None,
) -> ParsedXerDocument:
    """Parse decoded XER content into normalized bundles, codes, UDFs, and diagnostics.

    Args:
        content: Decoded XER text (already converted from bytes via ``decode_xer``).
        options: Import configuration; defaults to unified multi-project mode.
        end_date_fn: Optional callback ``(start_iso, duration_days) -> end_iso``
            used when a task omits its finish date.

    Returns:
        A :class:`ParsedXerDocument` ready for batch persistence.
    """
    opts = options or XerImportOptions()
    header, tables = parse_xer_content(content)
    decimal_sep = detect_decimal_separator(tables)
    warnings: list[str] = []

    calendars, alias_map, cal_warnings = parse_xer_calendars(tables, opts.default_hours_per_day)
    warnings.extend(cal_warnings)
    cal_by_id = {c.xer_clndr_id: c for c in calendars}

    project_rows = tables.get("PROJECT", [])
    project_rows_by_id = {p.get("proj_id", "").strip(): p for p in project_rows if p.get("proj_id", "").strip()}
    all_proj_ids: list[str] = []
    for pid in [p.get("proj_id", "").strip() for p in project_rows] + [_row_proj_id(t) for t in tables.get("TASK", [])]:
        if pid and pid not in all_proj_ids:
            all_proj_ids.append(pid)

    primary_proj_id = select_primary_project(tables, opts.primary_proj_id)
    if not all_proj_ids or not primary_proj_id:
        return ParsedXerDocument(
            header=header,
            decimal_separator=decimal_sep,
            primary_proj_id="",
            calendars=calendars,
            calendar_alias_map=alias_map,
            bundles=[],
            code_dictionaries=[],
            udfs=[],
            resource_assignments_count=0,
            filtered_items_count=0,
            resources_count=0,
            raw_rsrc_rows=list(tables.get("RSRC", [])),
            warnings=warnings,
        )

    ordered_proj_ids = [primary_proj_id] + [pid for pid in all_proj_ids if pid != primary_proj_id]
    bundles: list[ParsedXerScheduleBundle] = []
    total_rsrc_assigns = 0
    all_rsrc_ids: set[str] = set()

    if opts.multi_project_mode == "primary_only":
        bundle, r_cnt, r_ids = _build_bundle(
            tables,
            [primary_proj_id],
            primary_proj_id,
            project_rows_by_id,
            cal_by_id,
            alias_map,
            opts,
            header,
            decimal_sep,
            warnings,
            is_unified=False,
            end_date_fn=end_date_fn,
        )
        if len(ordered_proj_ids) > 1:
            prim_row = project_rows_by_id.get(primary_proj_id, {})
            prim_name = prim_row.get("proj_short_name") or primary_proj_id
            skipped = [
                (project_rows_by_id.get(pid, {}).get("proj_short_name") or pid)
                for pid in ordered_proj_ids
                if pid != primary_proj_id
            ]
            cross_count = len(bundle.external_relationships)
            warnings.insert(
                0,
                f"The file holds {len(ordered_proj_ids)} projects; imported {prim_name}, not imported: "
                + ", ".join(skipped)
                + (f". {cross_count} links to those projects are left out." if cross_count else "."),
            )
        bundles.append(bundle)
        total_rsrc_assigns += r_cnt
        all_rsrc_ids |= r_ids
    elif opts.multi_project_mode == "split":
        for pid in ordered_proj_ids:
            bundle, r_cnt, r_ids = _build_bundle(
                tables,
                [pid],
                pid,
                project_rows_by_id,
                cal_by_id,
                alias_map,
                opts,
                header,
                decimal_sep,
                warnings,
                is_unified=False,
                end_date_fn=end_date_fn,
            )
            bundles.append(bundle)
            total_rsrc_assigns += r_cnt
            all_rsrc_ids |= r_ids
    else:
        bundle, r_cnt, r_ids = _build_bundle(
            tables,
            ordered_proj_ids,
            primary_proj_id,
            project_rows_by_id,
            cal_by_id,
            alias_map,
            opts,
            header,
            decimal_sep,
            warnings,
            is_unified=True,
            end_date_fn=end_date_fn,
        )
        bundles.append(bundle)
        total_rsrc_assigns += r_cnt
        all_rsrc_ids |= r_ids

    all_included_task_ids = {a.xer_task_id for b in bundles for a in b.activities}
    code_dicts, filtered_codes = build_activity_codes(tables, all_included_task_ids, opts)
    udfs, filtered_udfs = build_udfs(tables, all_included_task_ids, opts)

    return ParsedXerDocument(
        header=header,
        decimal_separator=decimal_sep,
        primary_proj_id=primary_proj_id,
        calendars=calendars,
        calendar_alias_map=alias_map,
        bundles=bundles,
        code_dictionaries=code_dicts,
        udfs=udfs,
        resource_assignments_count=total_rsrc_assigns,
        filtered_items_count=filtered_codes + filtered_udfs,
        resources_count=len(all_rsrc_ids),
        raw_rsrc_rows=list(tables.get("RSRC", [])),
        warnings=warnings,
    )
