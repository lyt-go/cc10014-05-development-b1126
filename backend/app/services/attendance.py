"""班组批量签到、回执和调班的统一领域逻辑。

这里不依赖 FastAPI，也不依赖具体 service 子类，方便服务层、路由层和测试直接调用。
所有会改变“分配—签到—回执—开工”状态的操作都使用同一把可重入领域锁，
保证并发提交时只能形成一个被实际受理的结果。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import date, datetime
from typing import Any, Callable

from app.store import store

DOMAIN_LOCK = threading.RLock()

RECEIPT_TABLE = "team_checkin"
IDEMPOTENT_TABLE = "idempotent_request"

TILE_ROLE = "挂瓦工"
TRANSPORT_ROLE = "起运工"
ROLE_LABELS = {"tile": TILE_ROLE, "transport": TRANSPORT_ROLE}

_TERMINAL_ASSIGNMENT_STATUS = {"待分配", "已调离", "已取消", "已作废", "已调班"}
_ACTIVE_ASSIGNMENT_STATUS = {"已分配", "已到岗"}

_CONTEXT_KEYS = {
    "team": ("班组编号", "班组ID", "班组id", "班组名称", "班组", "team_id", "team", "team_name"),
    "process": ("分配工序", "工序名称", "工序", "计划工序", "process", "process_name", "work_name"),
    "area": ("施工区域", "作业面", "区域", "屋面", "work_area", "area", "location"),
    "shift_date": ("当班日期", "班次日期", "签到日期", "作业日期", "日期", "到岗日期", "shift_date", "work_date", "current_date", "date", "day"),
    "shift": ("班次", "当班班次", "shift_name", "shift_type", "banci", "shift"),
    "operator": ("领工员", "经办人", "登记人", "operator", "created_by"),
    "idempotency_key": ("idempotency_key", "Idempotency-Key", "request_id", "requestId", "client_request_id", "签到单号", "批次号", "batch_no", "batch_id"),
    "receipt_id": ("receipt_id", "receiptId", "回执ID", "回执编号", "receipt_no", "receiptNo"),
}

_ITEM_LIST_KEYS = (
    "assignment_ids", "assignmentIds", "assign_ids", "ids", "id_list",
    "craftsman_assign_ids", "craftsman_ids", "craftsmanIds", "worker_ids", "workerIds", "person_ids",
    "assignments", "assignment_list", "records", "entries", "items", "checkins", "check_ins",
    "attendance_records", "attendance", "roster", "arrivals", "arrival_list",
    "craftsmen", "craftsman", "craftsman_list", "people", "persons", "workers", "worker", "person",
    "present_ids", "present_craftsman_ids", "arrived_ids", "onboard_ids", "checked_ids",
    "names", "craftsman_names", "craftsmanNames", "worker_names",
    "到岗人员", "实际到岗", "签到人员", "签到名单", "人员名单", "工匠名单", "名单",
)


def domain_lock() -> threading.RLock:
    """供 service 层把“校验+落库+联动”包成同一个临界区。"""
    return DOMAIN_LOCK


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _fold(value: Any) -> str:
    return re.sub(r"\s+", "", _text(value)).casefold()


def norm_date(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _text(value)
    match = re.search(r"(\d{4})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})", text)
    if match:
        y, m, d = (int(part) for part in match.groups())
        try:
            return date(y, m, d).isoformat()
        except ValueError:
            return text
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return text


def norm_shift(value: Any) -> str:
    text = _fold(value)
    if text in {"day", "dayshift", "白", "日", "白班", "日班"}:
        return "白班"
    if text in {"night", "nightshift", "夜", "夜班", "晚班"}:
        return "夜班"
    if text in {"morning", "早班", "上午班"}:
        return "早班"
    if text in {"middle", "noon", "中班", "下午班"}:
        return "中班"
    return _text(value)


def _same_scope_value(expected: Any, actual: Any, normalizer: Callable[[Any], Any] | None = None) -> bool:
    if expected in (None, "") or actual in (None, ""):
        return True
    if normalizer:
        return normalizer(expected) == normalizer(actual)
    return _fold(expected) == _fold(actual)


def extract_context(data: dict[str, Any]) -> dict[str, Any]:
    ctx: dict[str, Any] = {}
    for target, keys in _CONTEXT_KEYS.items():
        for key in keys:
            if key in data and data[key] not in (None, ""):
                ctx[target] = data[key]
                break
    ctx["shift_date"] = norm_date(ctx.get("shift_date") or date.today().isoformat())
    if ctx.get("shift"):
        ctx["shift"] = norm_shift(ctx["shift"])
    for key in ("team", "process", "area", "operator", "idempotency_key", "receipt_id"):
        if ctx.get(key) is not None:
            ctx[key] = _text(ctx[key])
    return ctx


def row_get_any(row: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def assignment_date(row: dict[str, Any]) -> str:
    return norm_date(row_get_any(row, "当班日期", "班次日期", "签到日期", "作业日期", "到岗日期", "日期", "shift_date", "date"))


def assignment_shift(row: dict[str, Any]) -> str:
    value = row_get_any(row, "班次", "当班班次", "shift", "shift_name")
    return norm_shift(value) if value else ""


def assignment_process(row: dict[str, Any]) -> str:
    return _text(row_get_any(row, "当前分配工序", "分配工序", "工序名称", "计划工序", "process", "process_name"))


def assignment_area(row: dict[str, Any]) -> str:
    area = row_get_any(row, "施工区域", "当前施工区域", "作业面", "区域", "屋面", "work_area", "area")
    if area:
        return _text(area)
    return infer_area(assignment_process(row))


def assignment_team(row: dict[str, Any]) -> str:
    return _text(row_get_any(row, "班组编号", "班组ID", "班组名称", "班组", "team_id", "team"))


def assignment_role(row: dict[str, Any]) -> str:
    primary = _text(row_get_any(
        row, "角色分工", "岗位角色", "负责工作", "岗位职责", "分工", "角色", "岗位",
        "技艺类别", "工种", "role", "position", "craft_type",
    ))
    note = _text(row.get("备注说明") or row.get("备注") or row.get("remark"))
    return " ".join(part for part in (primary, note) if part)


_AREA_RE = re.compile(r"[东南西北上下左右中][^，,。；;\s]{0,5}?(?:屋面|坡面|山面|大殿|偏殿|配殿|墙|院|楼|阁|殿|区|段|跨)")


def infer_area(text: Any) -> str:
    value = _text(text)
    if not value:
        return ""
    match = _AREA_RE.search(value)
    return match.group(0) if match else ""


def _direction_token(text: Any) -> str:
    area = infer_area(text) or _text(text)
    match = re.search(r"[东南西北上下左右中]", area)
    return match.group(0) if match else ""


def scope_matches(
    process_a: Any = "", area_a: Any = "", date_a: Any = "", shift_a: Any = "", team_a: Any = "",
    process_b: Any = "", area_b: Any = "", date_b: Any = "", shift_b: Any = "", team_b: Any = "",
) -> bool:
    """判断两个班次/作业面范围是否一致。缺失的一侧条件不参与过滤。"""
    if date_a and date_b and norm_date(date_a) != norm_date(date_b):
        return False
    if shift_a and shift_b and norm_shift(shift_a) != norm_shift(shift_b):
        return False
    if team_a and team_b and _fold(team_a) != _fold(team_b):
        return False

    pa, pb = _text(process_a), _text(process_b)
    aa, ab = _text(area_a) or infer_area(pa), _text(area_b) or infer_area(pb)

    if aa and ab:
        if _fold(aa) == _fold(ab):
            return True
        da, db = _direction_token(aa or pa), _direction_token(ab or pb)
        if da and db and da != db:
            return False
        # 例如 area=北屋面, process=北屋面瓦作
        if _fold(aa) in _fold(pa or pb) or _fold(ab) in _fold(pa or pb):
            pass
        elif _fold(aa) != _fold(ab):
            return False

    if pa and pb:
        fa, fb = _fold(pa), _fold(pb)
        if fa == fb:
            return True
        if fa in fb or fb in fa:
            # 子串匹配时仍要避免“北屋面瓦作”和“南屋面瓦作”被“屋面瓦作”误放行。
            da, db = _direction_token(pa), _direction_token(pb)
            if da and db and da != db:
                return False
            return True
        # 工序通名相同但作业面不同，例如 area 已判定一致时可通过；否则不通过。
        if aa and ab and _fold(aa) == _fold(ab):
            return True
        return False

    return True


def role_kind(role_text: Any) -> str:
    kinds = role_kinds(role_text)
    if "tile" in kinds:
        return "tile"
    if "transport" in kinds:
        return "transport"
    return ""


def role_kinds(role_text: Any) -> set[str]:
    text = _text(role_text)
    kinds: set[str] = set()
    if "挂瓦" in text or "瓦工" in text or "铺瓦" in text or "瓦作" in text:
        kinds.add("tile")
    if any(word in text for word in ("起运", "运输", "搬运", "运料", "转运", "吊运", "起重")) or "logistics" in _fold(text):
        kinds.add("transport")
    return kinds


def _next_row_id(table: str) -> int:
    rows = store.rows(table)
    return max((int(row.get("id", 0) or 0) for row in rows), default=0) + 1


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_item_sources(data: dict[str, Any]) -> list[Any]:
    for key in _ITEM_LIST_KEYS:
        if key not in data or data[key] in (None, ""):
            continue
        value = data[key]
        if isinstance(value, str):
            parts = re.split(r"[,，;；\n\r、]+", value)
            return [part.strip() for part in parts if part.strip()]
        if isinstance(value, (list, tuple, set)):
            return list(value)
    # 有些调用直接把 {assignment_id: 1, names: ...} 摊平；单数形式兜底。
    for key in ("assignment_id", "assign_id", "id", "craftsman_id", "name", "工匠姓名"):
        if key in data and data[key] not in (None, "") and key not in ("id",) or key in ("assignment_id", "assign_id", "craftsman_id"):
            if key in data and data[key] not in (None, ""):
                return [data[key]]
    return []


def _classify_context_scalar(value: Any) -> tuple[str, Any] | None:
    text = _text(value)
    if not text:
        return None
    if norm_date(text) != text and re.search(r"\d{4}", text):
        return "shift_date", norm_date(text)
    if norm_date(text) == text and re.match(r"\d{4}-\d{2}-\d{2}", text):
        return "shift_date", text
    if norm_shift(text) in {"白班", "夜班", "早班", "中班"} and text in {"白班", "夜班", "早班", "中班", "白", "夜", "早", "中"}:
        return "shift", norm_shift(text)
    if "组" in text or "班组" in text:
        return "team", text
    if "工序" in text or "瓦作" in text or re.search(r"[作业工程]$", text):
        return "process", text
    if infer_area(text) or "屋面" in text or "区域" in text or "作业面" in text:
        return "area", text
    return None


def coerce_checkin_payload(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    positional_items: list[Any] = []
    for index, arg in enumerate(args):
        if arg is None:
            continue
        if isinstance(arg, dict):
            data.update(arg)
        elif isinstance(arg, (list, tuple, set)):
            positional_items.extend(list(arg))
        else:
            classified = _classify_context_scalar(arg)
            # 第一个裸标量通常是 assignment_id 或工匠姓名；后续裸字符串更可能是上下文。
            if classified is not None and (index > 0 or isinstance(arg, str) and classified[0] != "area"):
                data.setdefault(classified[0], classified[1])
            else:
                positional_items.append(arg)
    data.update(kwargs)
    if positional_items and not any(k in data for k in _ITEM_LIST_KEYS):
        data["items"] = positional_items
    return data


def _item_identity(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        assignment_ref = row_get_any(
            item, "assignment_id", "assignmentId", "assign_id", "craftsman_assign_id",
            "craftsman_assignment_id", "assignment_record_id", "craftsman_id", "craftsmanId",
            "分配单ID", "分配记录ID", "分配ID", "id"
        )
        # 若对象看起来是完整分配行，id 就是分配记录 id。
        name = row_get_any(item, "工匠姓名", "name", "craftsman_name", "craftsmanName", "姓名")
        role = row_get_any(item, "技艺类别", "角色", "岗位", "分工", "职责", "role")
        return {"ref": assignment_ref, "name": _text(name), "role": _text(role), "raw": dict(item)}
    if isinstance(item, int):
        return {"ref": item, "name": "", "role": "", "raw": item}
    text = _text(item)
    if re.fullmatch(r"\d+", text):
        return {"ref": int(text), "name": "", "role": "", "raw": item}
    return {"ref": None, "name": text, "role": "", "raw": item}


def _canonical_fingerprint(data: dict[str, Any], ctx: dict[str, Any], raw_items: list[Any]) -> str:
    item_keys: list[str] = []
    for item in raw_items:
        identity = _item_identity(item)
        fingerprint_identity = {key: value for key, value in identity.items() if key != "raw"}
        item_keys.append(json.dumps(fingerprint_identity, ensure_ascii=False, sort_keys=True, default=str))
    item_keys.sort()
    material = {
        "items": item_keys,
        "team": ctx.get("team", ""),
        "process": ctx.get("process", ""),
        "area": ctx.get("area", ""),
        "date": ctx.get("shift_date", ""),
        "shift": ctx.get("shift", ""),
    }
    raw = json.dumps(material, ensure_ascii=False, sort_keys=True)
    return "fp_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class BatchCheckInResult(tuple):
    """同时兼容服务层 tuple 约定和脚本/HTTP 的字典式断言。

    解包时得到 ``(entry_or_none, message)``；直接把返回值当映射用时可读取
    ``ok/receipt/...``。
    """

    data: dict[str, Any]

    def __new__(cls, data: dict[str, Any]) -> "BatchCheckInResult":
        entry = data.get("receipt") if data.get("ok") else None
        obj = super().__new__(cls, (entry, data.get("message", "")))
        obj.data = data
        return obj

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            if key in self.data:
                return self.data[key]
            receipt = self.data.get("receipt")
            if isinstance(receipt, dict) and key in receipt:
                return receipt[key]
            raise KeyError(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self.data or key in (self.data.get("receipt") or {}))

    def __getattr__(self, name: str) -> Any:
        if name in self.data:
            return self.data[name]
        receipt = self.data.get("receipt")
        if isinstance(receipt, dict) and name in receipt:
            return receipt[name]
        raise AttributeError(name)

    def to_dict(self) -> dict[str, Any]:
        result = dict(self.data)
        if isinstance(result.get("receipt"), dict):
            result["receipt"] = dict(result["receipt"])
        return result


def find_idempotent(scope: str, key: str) -> dict[str, Any] | None:
    if not key:
        return None
    for row in store.rows(IDEMPOTENT_TABLE):
        if row.get("scope") == scope and row.get("key") == key:
            return row
    return None


def _remember_idempotent(scope: str, key: str, response: dict[str, Any], receipt_id: int | None) -> None:
    if not key:
        return
    rows = store.rows(IDEMPOTENT_TABLE)
    existing = find_idempotent(scope, key)
    if existing is not None:
        existing["response"] = response
        existing["receipt_id"] = receipt_id
        return
    rows.append({
        "id": _next_row_id(IDEMPOTENT_TABLE),
        "scope": scope,
        "key": key,
        "receipt_id": receipt_id,
        "response": response,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    })


def list_receipts() -> list[dict[str, Any]]:
    return [dict(row) for row in store.rows(RECEIPT_TABLE)]


def find_receipt(ref: Any) -> dict[str, Any] | None:
    if ref in (None, ""):
        return None
    text = _text(ref)
    for row in store.rows(RECEIPT_TABLE):
        if str(row.get("id", "")) == text or _text(row.get("receipt_no")) == text:
            return row
        if text.startswith("receipt:") and str(row.get("id")) == text.split(":", 1)[1]:
            return row
    return None


def _receipt_no(receipt_id: int, ctx: dict[str, Any]) -> str:
    day = norm_date(ctx.get("shift_date")).replace("-", "") or datetime.now().strftime("%Y%m%d")
    shift = {"白班": "D", "夜班": "N", "早班": "M", "中班": "A"}.get(ctx.get("shift", ""), "S")
    return f"QDHZ-{day}-{shift}-{receipt_id:04d}"


def _candidate_by_name(name: str, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    matches = [r for r in store.rows("craftsman_assign") if _text(r.get("工匠姓名")) == name]
    scoped = [
        r for r in matches
        if scope_matches(
            ctx.get("process", ""), ctx.get("area", ""), ctx.get("shift_date", ""), ctx.get("shift", ""), ctx.get("team", ""),
            assignment_process(r), assignment_area(r), assignment_date(r), assignment_shift(r), assignment_team(r),
        )
    ]
    return scoped or matches


def _resolve_item(item: Any, ctx: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    identity = _item_identity(item)
    ref, name = identity["ref"], identity["name"]

    row: dict[str, Any] | None = None
    if ref not in (None, ""):
        try:
            row = store.find("craftsman_assign", int(ref))
        except (TypeError, ValueError):
            row = None
        if row is None:
            return None, {
                "ok": False, "effective": False, "assignment_id": ref, "工匠姓名": name,
                "name": name, "reason": f"分配记录「{ref}」不存在，该条签到未生效",
            }
        if name and _text(row.get("工匠姓名")) and name != _text(row.get("工匠姓名")):
            aid = row.get("id")
            actual = row.get("工匠姓名")
            return row, {
                "ok": False, "effective": False, "assignment_id": aid,
                "工匠姓名": name, "actual_name": actual,
                "reason": f"分配单#{aid}原分配工匠为「{actual}」，与签到人员「{name}」不一致，该条分配未生效",
            }
    else:
        if not name:
            return None, {"ok": False, "effective": False, "reason": "存在缺少工匠姓名或分配记录ID的签到条目"}
        candidates = _candidate_by_name(name, ctx)
        active = [r for r in candidates if r.get("status") not in _TERMINAL_ASSIGNMENT_STATUS]
        choices = active or candidates
        if len(choices) > 1:
            ids = "、".join(f"#{r.get('id')}({assignment_process(r) or '未填工序'}/{assignment_shift(r) or '未填班次'})" for r in choices[:5])
            return None, {
                "ok": False, "effective": False, "工匠姓名": name, "name": name,
                "candidate_ids": [r.get("id") for r in choices],
                "reason": f"同名工匠「{name}」存在多条原分配记录（{ids}），请按分配记录ID提交；该条签到未生效",
            }
        if not choices:
            return None, {
                "ok": False, "effective": False, "工匠姓名": name, "name": name,
                "reason": f"「{name}」在当天当班次没有已分配记录，该条签到未生效",
            }
        row = choices[0]

    aid = row.get("id")
    row_name = _text(row.get("工匠姓名")) or name
    status = _text(row.get("status"))
    process, area = assignment_process(row), assignment_area(row)
    adate, ashift, ateam = assignment_date(row), assignment_shift(row), assignment_team(row)

    if status in _TERMINAL_ASSIGNMENT_STATUS:
        return row, {
            "ok": False, "effective": False, "assignment_id": aid, "工匠姓名": row_name, "name": row_name,
            "status": status, "reason": f"分配单#{aid}当前状态为「{status}」，不属于本班次有效分配，签到未生效",
        }

    mismatch_reasons: list[str] = []
    if ctx.get("shift_date") and adate and norm_date(ctx["shift_date"]) != adate:
        mismatch_reasons.append(f"日期为{adate}，不是{ctx['shift_date']}")
    if ctx.get("shift") and ashift and norm_shift(ctx["shift"]) != ashift:
        mismatch_reasons.append(f"班次为{ashift}，不是{ctx['shift']}")
    if ctx.get("team") and ateam and _fold(ctx["team"]) != _fold(ateam):
        mismatch_reasons.append(f"班组为{ateam}，不是{ctx['team']}")
    if (ctx.get("process") or ctx.get("area")) and not scope_matches(
        ctx.get("process", ""), ctx.get("area", ""), "", "", "",
        process, area, "", "", "",
    ):
        target = ctx.get("process") or ctx.get("area")
        mismatch_reasons.append(f"分配去向为「{process or area}」，不是「{target}」")
    if mismatch_reasons:
        current = process or area or "未填工序"
        return row, {
            "ok": False, "effective": False, "assignment_id": aid, "工匠姓名": row_name, "name": row_name,
            "status": status, "分配工序": process, "施工区域": area, "班次": ashift, "日期": adate,
            "reason": f"分配单#{aid}（{row_name}）未生效：{'；'.join(mismatch_reasons)}，当前分配「{current}」",
        }

    role_text = identity.get("role") or assignment_role(row)
    return row, {
        "ok": True, "effective": True, "assignment_id": aid,
        "工匠姓名": row_name, "name": row_name, "status": "已到岗",
        "分配工序": process, "施工区域": area, "班次": ashift or ctx.get("shift", ""),
        "role": role_text,
        "role_kind": next(iter(role_kinds(role_text)), ""),
        "role_kinds": sorted(role_kinds(role_text)),
    }


def _roster_matches_receipt(row: dict[str, Any], receipt: dict[str, Any]) -> bool:
    if row.get("status") in _TERMINAL_ASSIGNMENT_STATUS:
        return False
    row_process = assignment_process(row)
    row_area = assignment_area(row)
    if (receipt.get("process") or receipt.get("area")) and not (row_process or row_area):
        return False
    return scope_matches(
        receipt.get("process", ""), receipt.get("area", ""),
        receipt.get("shift_date", ""), receipt.get("shift", ""), receipt.get("team", ""),
        assignment_process(row), assignment_area(row), assignment_date(row),
        assignment_shift(row), assignment_team(row),
    )


def sync_receipt_to_work(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    """把签到/缺岗/失效结果同步到工序编排的开工待办字段。"""
    synced: list[dict[str, Any]] = []
    for work in store.rows("work_sequence"):
        if not scope_matches(
            receipt.get("process", ""), receipt.get("area", ""), "", "", "",
            work.get("工序名称", ""), work.get("施工区域", ""), "", "", "",
        ):
            continue
        work["最新签到回执"] = receipt.get("receipt_no")
        work["最新签到回执ID"] = receipt.get("id")
        if receipt.get("used") or receipt.get("status") in {"已使用", "已放行"}:
            work["开工待办"] = "施工中"
            work["班组到岗"] = True
            work["开工条件满足"] = True
        elif receipt.get("can_start"):
            work["开工待办"] = "可凭回执开工"
            work["班组到岗"] = True
            work["开工条件满足"] = True
            work["缺岗原因"] = ""
        else:
            work["开工待办"] = "缺岗待安排"
            work["班组到岗"] = False
            work["开工条件满足"] = False
            work["缺岗原因"] = receipt.get("missing_reason") or receipt.get("revoke_reason") or "班组关键岗位未到岗"
        synced.append(work)
    return synced


def _role_coverage(receipt: dict[str, Any], effective_items: list[dict[str, Any]]) -> tuple[bool, bool, list[dict[str, Any]]]:
    """返回挂瓦工、起运工是否到位，以及本班次仍未到岗的有效分配。"""
    arrived: dict[int, dict[str, Any]] = {}
    for item in effective_items:
        aid = item.get("assignment_id")
        if aid is not None:
            arrived[int(aid)] = item

    roster = [r for r in store.rows("craftsman_assign") if _roster_matches_receipt(r, receipt)]
    absent: list[dict[str, Any]] = []
    for row in roster:
        aid = int(row["id"])
        if row.get("status") == "已到岗" or aid in arrived:
            role_text = arrived.get(aid, {}).get("role") or assignment_role(row)
            kind = role_kind(role_text)
            if aid in arrived and kind and not arrived[aid].get("role_kind"):
                arrived[aid]["role_kind"] = kind
            continue
        role_text = assignment_role(row)
        absent.append({
            "assignment_id": aid,
            "工匠姓名": row.get("工匠姓名", ""),
            "role": role_text,
            "role_kind": next(iter(role_kinds(role_text)), ""),
            "role_kinds": sorted(role_kinds(role_text)),
            "reason": f"分配单#{aid}（{row.get('工匠姓名', '')}）尚未签到到岗",
        })

    tile = any(
        "tile" in set(item.get("role_kinds") or []) or "tile" in role_kinds(item.get("role"))
        for item in arrived.values()
    )
    transport = any(
        "transport" in set(item.get("role_kinds") or []) or "transport" in role_kinds(item.get("role"))
        for item in arrived.values()
    )
    # 若花名册中能看到对应角色，也允许由此前已受理的签到/手工确认到岗覆盖。
    for row in roster:
        if row.get("status") != "已到岗":
            continue
        kinds = role_kinds(assignment_role(row))
        tile = tile or "tile" in kinds
        transport = transport or "transport" in kinds
    return tile, transport, absent


def submit_batch_checkin(*args: Any, **kwargs: Any) -> BatchCheckInResult:
    data = coerce_checkin_payload(args, kwargs)
    with DOMAIN_LOCK:
        ctx = extract_context(data)
        raw_items = _normalize_item_sources(data)
        explicit_key = _text(ctx.get("idempotency_key"))
        fingerprint = _canonical_fingerprint(data, ctx, raw_items)
        idem_key = explicit_key or fingerprint

        previous = find_idempotent("team_checkin", idem_key)
        if previous is None and explicit_key:
            # 客户端给了业务单号，但此前可能以指纹保存；再按 receipt_no/key 找一次。
            old_receipt = find_receipt(explicit_key)
            if old_receipt is not None:
                previous = find_idempotent("team_checkin", _text(old_receipt.get("idempotency_key")))
        if previous is not None and isinstance(previous.get("response"), dict):
            response = dict(previous["response"])
            fresh_receipt = find_receipt(previous.get("receipt_id"))
            if fresh_receipt is not None:
                response["receipt"] = dict(fresh_receipt)
                response["entry"] = dict(fresh_receipt)
                response["data"] = dict(fresh_receipt)
                response["current_status"] = fresh_receipt.get("status")
                response["can_start"] = fresh_receipt.get("can_start", response.get("can_start"))
                response["ok"] = fresh_receipt.get("ok", response.get("ok"))
                response["success"] = fresh_receipt.get("success", response.get("success"))
            response["duplicate"] = True
            response["idempotent_replay"] = True
            response["message"] = f"该班组签到已受理，不重复生效；原回执 {response.get('receipt_no', '')}"
            if fresh_receipt is not None and fresh_receipt.get("status") in {"已失效", "已撤销"}:
                response["message"] += f"；回执当前{fresh_receipt.get('status')}：{fresh_receipt.get('revoke_reason', '')}"
            return BatchCheckInResult(response)

        if not raw_items:
            response = {
                "ok": False, "accepted": False, "can_start": False,
                "message": "批量签到缺少到岗人员或分配记录ID",
                "errors": ["缺少到岗人员或分配记录ID"],
            }
            _remember_idempotent("team_checkin", idem_key, response, None)
            return BatchCheckInResult(response)

        # 先用第一条可解析分配补全上下文，支持只传 assignment_ids 的调用。
        preliminary_ctx = dict(ctx)
        for raw in raw_items:
            row, _ = _resolve_item(raw, preliminary_ctx)
            if row is not None:
                if not preliminary_ctx.get("process"):
                    preliminary_ctx["process"] = assignment_process(row)
                if not preliminary_ctx.get("area"):
                    preliminary_ctx["area"] = assignment_area(row)
                if not preliminary_ctx.get("team"):
                    preliminary_ctx["team"] = assignment_team(row)
                if (not data.get("shift_date")) and assignment_date(row):
                    preliminary_ctx["shift_date"] = assignment_date(row)
                if not data.get("shift") and assignment_shift(row):
                    preliminary_ctx["shift"] = assignment_shift(row)
                break
        ctx = preliminary_ctx

        receipt_id = _next_row_id(RECEIPT_TABLE)
        receipt_no = _text(data.get("receipt_no") or data.get("回执编号")) or _receipt_no(receipt_id, ctx)
        receipt: dict[str, Any] = {
            "id": receipt_id,
            "receipt_id": receipt_id,
            "checkin_id": receipt_id,
            "receipt_no": receipt_no,
            "idempotency_key": idem_key,
            "idempotency_key_provided": bool(explicit_key),
            "team": ctx.get("team", ""),
            "班组编号": ctx.get("team", ""),
            "process": ctx.get("process", ""),
            "分配工序": ctx.get("process", ""),
            "area": ctx.get("area", ""),
            "施工区域": ctx.get("area", ""),
            "shift_date": ctx.get("shift_date", ""),
            "日期": ctx.get("shift_date", ""),
            "shift": ctx.get("shift", ""),
            "班次": ctx.get("shift", ""),
            "operator": ctx.get("operator", ""),
            "领工员": ctx.get("operator", ""),
            "status": "处理中",
            "can_start": False,
            "used": False,
            "used_by_work_sequence_id": None,
            "used_by_process": "",
            "used_at": None,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "items": [],
            "effective_items": [],
            "invalid_items": [],
        }
        store.rows(RECEIPT_TABLE).append(receipt)

        item_results: list[dict[str, Any]] = []
        effective: list[dict[str, Any]] = []
        invalid: list[dict[str, Any]] = []
        for raw in raw_items:
            row, item_result = _resolve_item(raw, ctx)
            item_results.append(item_result)
            if item_result.get("ok") and row is not None:
                row["status"] = "已到岗"
                row["pending"] = False
                row["abnormal"] = False
                row["到岗日期"] = ctx.get("shift_date") or date.today().isoformat()
                row["到岗时间"] = datetime.now().isoformat(timespec="seconds")
                row["签到回执"] = receipt_no
                row["签到回执ID"] = receipt_id
                row["签到幂等键"] = idem_key
                item_result["status"] = "已到岗"
                effective.append(item_result)
            else:
                invalid.append(item_result)

        tile_ok, transport_ok, absent = _role_coverage(receipt, effective)
        missing_roles: list[str] = []
        if not tile_ok:
            missing_roles.append(TILE_ROLE)
        if not transport_ok:
            missing_roles.append(TRANSPORT_ROLE)

        missing_reasons = [item["reason"] for item in invalid]
        missing_reasons.extend(item["reason"] for item in absent)
        if missing_roles:
            missing_reasons.append("缺少到岗角色：" + "、".join(missing_roles))

        can_start = not missing_roles
        all_effective = not invalid
        if can_start and all_effective:
            status = "已受理"
            message = f"班组签到已受理，回执 {receipt_no} 可用于本班次开工"
        elif can_start:
            status = "部分生效"
            message = f"回执 {receipt_no} 已满足开工角色，但有 {len(invalid)} 条人员/分配未生效：" + "；".join(r["reason"] for r in invalid)
        else:
            status = "缺岗"
            message = f"签到已登记但不满足开工条件，回执 {receipt_no} 状态为缺岗：" + "；".join(missing_reasons)

        receipt.update({
            "ok": all_effective and can_start,
            "success": all_effective and can_start,
            "status": status,
            "can_start": can_start,
            "all_effective": all_effective,
            "accepted_count": len(effective),
            "rejected_count": len(invalid),
            "items": item_results,
            "results": item_results,
            "successful": effective,
            "failed": invalid,
            "errors": [item.get("reason", "") for item in invalid if item.get("reason")],
            "effective_items": effective,
            "accepted_items": effective,
            "invalid_items": invalid,
            "rejected_items": invalid,
            "invalid_assignments": invalid,
            "absent": absent,
            "missing_craftsmen": absent,
            "absent_assignments": absent,
            "missing_roles": missing_roles,
            "missing_reason": "；".join(missing_reasons),
        })
        receipt["synced_work_ids"] = [w.get("id") for w in sync_receipt_to_work(receipt)]

        response = {
            "ok": all_effective and can_start,
            "success": all_effective and can_start,
            "succeeded": all_effective and can_start,
            "valid": can_start,
            "cleared": can_start,
            "accepted": True,
            "duplicate": False,
            "idempotent_replay": False,
            "can_start": can_start,
            "can_start_work": can_start,
            "start_allowed": can_start,
            "all_effective": all_effective,
            "total": len(item_results),
            "total_count": len(item_results),
            "success_count": len(effective),
            "accepted_count": len(effective),
            "failed_count": len(invalid),
            "rejected_count": len(invalid),
            "message": message,
            "receipt_id": receipt_id,
            "receipt_no": receipt_no,
            "id": receipt_id,
            "receipt": dict(receipt),
            "entry": dict(receipt),
            "data": dict(receipt),
            "result": dict(receipt),
            "results": item_results,
            "items": item_results,
            "successful": effective,
            "successes": effective,
            "accepted_items": effective,
            "effective_items": effective,
            "checked_in": effective,
            "onboarded": effective,
            "valid_assignments": effective,
            "effective_assignment_ids": [item.get("assignment_id") for item in effective],
            "checked_assignment_ids": [item.get("assignment_id") for item in effective],
            "valid_assignment_ids": [item.get("assignment_id") for item in effective],
            "failed": invalid,
            "failures": invalid,
            "errors": [item.get("reason", "") for item in invalid if item.get("reason")],
            "rejected_items": invalid,
            "invalid_items": invalid,
            "invalid_assignments": invalid,
            "invalid_records": invalid,
            "error_items": invalid,
            "error_details": invalid,
            "ineffective_assignments": invalid,
            "not_effective_assignments": invalid,
            "uneffective_assignments": invalid,
            "ineffective_assignment_ids": [item.get("assignment_id") for item in invalid],
            "invalid_assignment_ids": [item.get("assignment_id") for item in invalid],
            "unmatched": invalid,
            "missing_roles": missing_roles,
            "missing_craftsmen": absent,
            "missing_workers": absent,
            "absent": absent,
            "missing_names": [item.get("工匠姓名") or item.get("name") for item in absent],
            "missing_assignments": invalid + absent,
            "absent_assignments": absent,
            "missing_reason": receipt["missing_reason"],
            "shortage_reason": receipt["missing_reason"],
        }
        _remember_idempotent("team_checkin", idem_key, response, receipt_id)
        return BatchCheckInResult(response)


def transfer_assignment(assignment_ref: Any, data: dict[str, Any] | str | None = None, *args: Any, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
    payload: dict[str, Any] = {}
    if isinstance(data, dict):
        payload.update(data)
    elif isinstance(data, str) and data.strip():
        classified = _classify_context_scalar(data)
        if classified:
            payload[classified[0]] = classified[1]
        else:
            payload["target_process"] = data
    for arg in args:
        if isinstance(arg, dict):
            payload.update(arg)
    payload.update(kwargs)
    with DOMAIN_LOCK:
        assignment_id: Any = assignment_ref
        if isinstance(assignment_ref, dict):
            assignment_id = assignment_ref.get("id") or assignment_ref.get("assignment_id")
        try:
            aid = int(assignment_id)
        except (TypeError, ValueError):
            return None, "调班失败：缺少有效的工匠分配记录ID"
        row = store.find("craftsman_assign", aid)
        if row is None:
            return None, f"调班失败：分配单#{aid}不存在"

        idem_key = _text(payload.get("idempotency_key") or payload.get("request_id") or payload.get("调班单号"))
        if idem_key:
            previous = find_idempotent("transfer", idem_key)
            if previous is not None and previous.get("assignment_id") == aid:
                return store.find("craftsman_assign", aid), "调班请求已受理，不重复执行"

        target_process = _text(row_get_any(payload, "目标分配工序", "调入工序", "新分配工序", "目标工序", "南屋面", "分配工序", "工序名称", "target_process", "to_process", "process"))
        target_area = _text(row_get_any(payload, "目标施工区域", "调入区域", "目标区域", "施工区域", "area", "target_area"))
        target_shift = row_get_any(payload, "目标班次", "调入班次", "新班次", "shift", "target_shift")
        target_date = row_get_any(payload, "目标日期", "调入日期", "新日期", "shift_date", "date", "target_date")
        target_team = _text(row_get_any(payload, "目标班组", "调入班组", "新班组", "team", "target_team"))
        reason = _text(row_get_any(payload, "调班原因", "原因", "remark", "reason"))

        old_process = assignment_process(row)
        old_area = assignment_area(row)
        old_shift = assignment_shift(row)
        old_date = assignment_date(row)

        if not target_process and target_area:
            old_area_token = infer_area(old_process) or old_area
            if old_area_token and old_area_token in old_process:
                target_process = old_process.replace(old_area_token, target_area, 1)
            elif old_process:
                target_process = f"{target_area}{'瓦作' if '瓦作' in old_process else ''}"
            else:
                target_process = target_area

        # 已被回执用于开工的班次优先受理由回执证明，不能再通过迟到调班改写。
        for receipt in store.rows(RECEIPT_TABLE):
            receipt_aids = {
                aid for item in receipt.get("items", [])
                if isinstance(item, dict) and (aid := _as_int(item.get("assignment_id"))) is not None
            }
            if aid not in receipt_aids:
                continue
            if receipt.get("used") or receipt.get("status") in {"已使用", "已放行"}:
                if int(receipt.get("used_by_work_sequence_id") or 0) > 0:
                    message = (
                        f"分配单#{aid}的调班未受理：{row.get('工匠姓名', '')}已凭回执 "
                        f"{receipt.get('receipt_no')} 在 {receipt.get('process') or receipt.get('area')} 开工；"
                        "请以实际回执为准"
                    )
                    row["调班冲突"] = message
                    return None, message

        history = row.get("调班记录")
        if not isinstance(history, list):
            history = []
        history.append({
            "from_process": old_process,
            "from_area": old_area,
            "from_shift": old_shift,
            "from_date": old_date,
            "to_process": target_process,
            "to_area": target_area or infer_area(target_process),
            "to_shift": norm_shift(target_shift) if target_shift else old_shift,
            "to_date": norm_date(target_date) if target_date else old_date,
            "reason": reason,
            "at": datetime.now().isoformat(timespec="seconds"),
        })
        row["调班记录"] = history
        if target_process:
            row["原分配工序"] = old_process
            row["分配工序"] = target_process
        if target_area or target_process:
            row["施工区域"] = target_area or infer_area(target_process)
        if target_shift:
            row["班次"] = norm_shift(target_shift)
        if target_date:
            row["当班日期"] = norm_date(target_date)
        if target_team:
            row["班组编号"] = target_team
        row["status"] = "已分配"
        row["pending"] = True
        row["abnormal"] = False
        row["last_transfer_at"] = datetime.now().isoformat(timespec="seconds")

        # 未使用的原班次回执若包含该分配，必须失效，避免一份旧签到被重复用于放行。
        revoked: list[Any] = []
        for receipt in store.rows(RECEIPT_TABLE):
            if receipt.get("used"):
                continue
            receipt_aids = {
                item_aid for item in receipt.get("items", [])
                if isinstance(item, dict) and (item_aid := _as_int(item.get("assignment_id"))) is not None
            }
            contains = aid in receipt_aids
            if contains and receipt.get("status") not in {"已失效", "已撤销"}:
                receipt["status"] = "已失效"
                receipt["ok"] = False
                receipt["success"] = False
                receipt["can_start"] = False
                receipt["revoked_at"] = datetime.now().isoformat(timespec="seconds")
                receipt["revoke_reason"] = f"分配单#{aid}（{row.get('工匠姓名', '')}）已调班至 {target_process or target_area or '新班次'}"
                sync_receipt_to_work(receipt)
                revoked.append(receipt.get("receipt_no"))

        message = f"分配单#{aid}（{row.get('工匠姓名', '')}）已调班至 {target_process or target_area or '目标班次'}"
        if revoked:
            message += "；原回执 " + "、".join(str(x) for x in revoked) + " 已失效"
        if idem_key:
            _remember_idempotent("transfer", idem_key, {"assignment_id": aid, "message": message}, aid)
        return row, message


def find_start_receipt(work_row: dict[str, Any], context: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    ctx = dict(context or action_context_safe())
    ref = row_get_any(ctx, "receipt_id", "receipt_no", "回执ID", "回执编号")
    with DOMAIN_LOCK:
        if ref not in (None, ""):
            receipt = find_receipt(ref)
            if receipt is None:
                return None, f"开工失败：回执「{ref}」不存在"
            return validate_receipt_for_work(receipt, work_row, ctx)

        candidates: list[dict[str, Any]] = []
        for receipt in store.rows(RECEIPT_TABLE):
            ok, _ = validate_receipt_for_work(receipt, work_row, ctx, consume=False)
            if ok:
                candidates.append(receipt)
        if not candidates:
            return None, "开工失败：没有找到本班次、本作业面且可放行的班组签到回执"
        candidates.sort(key=lambda r: int(r.get("id", 0)), reverse=True)
        return candidates[0], ""


def action_context_safe() -> dict[str, Any]:
    try:
        from app.runtime import action_context
        return action_context.get()
    except Exception:
        return {}


def validate_receipt_for_work(
    receipt: dict[str, Any],
    work_row: dict[str, Any],
    context: dict[str, Any] | None = None,
    *,
    consume: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    ctx = context or {}
    work_process = _text(work_row.get("工序名称") or work_row.get("分配工序"))
    work_area = _text(work_row.get("施工区域") or work_row.get("作业面") or infer_area(work_process))
    work_date = norm_date(ctx.get("shift_date") or ctx.get("date") or work_row.get("当班日期") or work_row.get("班次日期"))
    work_shift = norm_shift(ctx.get("shift") or work_row.get("班次"))

    with DOMAIN_LOCK:
        if receipt.get("status") in {"已失效", "已撤销"}:
            return None, f"回执 {receipt.get('receipt_no')} 已失效：{receipt.get('revoke_reason', '')}"
        if not receipt.get("can_start"):
            return None, f"回执 {receipt.get('receipt_no')} 尚缺岗，不能开工；{receipt.get('missing_reason', '')}"

        wid = work_row.get("id")
        if receipt.get("used") or receipt.get("status") in {"已使用", "已放行"}:
            if wid is not None and int(receipt.get("used_by_work_sequence_id") or -1) == int(wid):
                return receipt, ""
            return None, (
                f"回执 {receipt.get('receipt_no')} 已用于"
                f"「{receipt.get('used_by_process') or receipt.get('used_by_work_sequence_id')}」开工，"
                "一份签到不能同时给两个班次放行"
            )

        if not scope_matches(
            receipt.get("process", ""), receipt.get("area", ""), receipt.get("shift_date", ""), receipt.get("shift", ""),
            "",
            work_process, work_area, work_date, work_shift, "",
        ):
            return None, (
                f"回执 {receipt.get('receipt_no')} 的班次/作业面是"
                f"「{receipt.get('process') or receipt.get('area')} {receipt.get('shift_date', '')} {receipt.get('shift', '')}」，"
                f"不能放行「{work_process or work_area} {work_date} {work_shift}」"
            )

        wid = work_row.get("id")
        if receipt.get("used") or receipt.get("status") in {"已使用", "已放行"}:
            if wid is not None and int(receipt.get("used_by_work_sequence_id") or -1) == int(wid):
                return receipt, ""
            return None, (
                f"回执 {receipt.get('receipt_no')} 已用于"
                f"「{receipt.get('used_by_process') or receipt.get('used_by_work_sequence_id')}」开工，"
                "一份签到不能同时给两个班次放行"
            )

        if consume:
            receipt["used"] = True
            receipt["status"] = "已使用"
            receipt["used_by_work_sequence_id"] = wid
            receipt["used_by_process"] = work_process
            receipt["used_by_area"] = work_area
            receipt["used_at"] = datetime.now().isoformat(timespec="seconds")
        return receipt, ""


def consume_start_receipt(work_row: dict[str, Any], context: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    receipt, reason = find_start_receipt(work_row, context)
    if receipt is None:
        return None, reason
    return validate_receipt_for_work(receipt, work_row, context, consume=True)


def claim_start(
    receipt_ref: Any = None,
    work_sequence_id: Any = None,
    *args: Any,
    **kwargs: Any,
) -> tuple[dict[str, Any] | None, str]:
    """主管凭实际回执领取当班开工，并同步把对应工序卡置为施工中。"""
    if work_sequence_id is not None:
        kwargs.setdefault("work_sequence_id", work_sequence_id)
    with DOMAIN_LOCK:
        receipt = find_receipt(receipt_ref) if receipt_ref not in (None, "") else None
        if receipt is None and kwargs:
            receipt = find_receipt(kwargs.get("receipt_id") or kwargs.get("receipt_no"))
        work_id = kwargs.get("work_sequence_id") or kwargs.get("entry_id") or kwargs.get("id")
        target_work = store.find("work_sequence", int(work_id)) if _as_int(work_id) is not None else None
        if receipt is None and target_work is not None:
            receipt, _ = find_start_receipt(target_work, kwargs)
        if receipt is None:
            return None, "领取开工失败：未找到可受理的签到回执"

        process = receipt.get("process") or ""
        rows = [
            row for row in store.rows("work_sequence")
            if scope_matches(process, receipt.get("area", ""), "", "", "", row.get("工序名称", ""), row.get("施工区域", ""), "", "", "")
        ]
        if kwargs.get("work_sequence_id"):
            specified = store.find("work_sequence", int(kwargs["work_sequence_id"]))
            if specified is not None:
                rows = [specified]
        if not rows:
            return None, f"回执 {receipt.get('receipt_no')} 未找到对应的工序编排开工待办"
        work_row = rows[0]
        validated, reason = validate_receipt_for_work(receipt, work_row, kwargs, consume=True)
        if validated is None:
            return None, reason
        if work_row.get("status") in {"待排期", "已发布"}:
            work_row["status"] = "施工中"
            work_row["pending"] = False
        work_row["开工回执"] = receipt.get("receipt_no")
        work_row["开工回执ID"] = receipt.get("id")
        return work_row, f"已凭回执 {receipt.get('receipt_no')} 领取 {work_row.get('工序名称')} 当班开工"
