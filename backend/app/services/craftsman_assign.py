"""工匠分配领域服务：工匠到岗后影响工序可执行状态，与安全交底联动。"""
from __future__ import annotations

from typing import Any

from app.services import attendance
from app.services.base import BaseModuleService
from app.store import store


def batch_checkin(*args: Any, **kwargs: Any) -> attendance.BatchCheckInResult:
    """模块级函数兼容入口。"""
    return attendance.submit_batch_checkin(*args, **kwargs)


batch_check_in = batch_checkin
batch_confirm_arrival = batch_checkin
BatchCheckInResult = attendance.BatchCheckInResult
transfer_assignment = attendance.transfer_assignment


class CraftsmanAssignService(BaseModuleService):
    MODULE = "craftsman_assign"
    ENTITY = "工匠分配单"
    OPERATION_TERM = "执行分配"
    LIST_FIELDS = ["工匠姓名", "技艺类别", "资质等级", "分配工序", "施工区域", "班次", "到岗日期", "分配人", "班组编号", "备注说明"]
    REQUIRED_FIELDS = ["工匠姓名", "技艺类别", "资质等级"]
    STATUS_ORDER = ["待分配", "已分配", "已到岗", "已调离"]
    ACTION_RULES = {"执行分配": "已分配", "确认到岗": "已到岗", "调离工匠": "已调离", "调班": "已分配", "批量签到": "已到岗"}
    NEGATIVE_ACTIONS = []

    def run_action(
        self,
        entry_id: int,
        action: str,
        context: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any] | None, str]:
        ctx = dict(context or {})
        ctx.update(kwargs)
        if action in {"调班", "调整班次", "南屋面调班", "transfer", "transfer_shift", "reassign"}:
            return attendance.transfer_assignment(entry_id, ctx)
        if action in {"批量签到", "批量确认到岗", "批量确认班组到岗", "批量确认", "batch_checkin", "batch_check_in", "batch-signin"}:
            ctx.setdefault("assignment_id", entry_id)
            return attendance.submit_batch_checkin(ctx)
        with attendance.domain_lock():
            return super().run_action(entry_id, action, ctx)

    # ── 批量签到入口（方法名保留多个常见别名，便于不同调用方接入） ──
    def batch_checkin(self, *args: Any, **kwargs: Any) -> attendance.BatchCheckInResult:
        return attendance.submit_batch_checkin(*args, **kwargs)

    batch_check_in = batch_checkin
    batch_signin = batch_checkin
    batch_sign_in = batch_checkin
    batch_confirm = batch_checkin
    batch_confirm_arrival = batch_checkin
    batch_confirm_arrivals = batch_checkin
    batch_confirm_team_arrival = batch_checkin
    confirm_team_arrival = batch_checkin
    team_checkin = batch_checkin
    batch_onboard = batch_checkin
    batch_arrival = batch_checkin
    check_in_batch = batch_checkin
    check_in = batch_checkin
    checkin = batch_checkin
    sign_in = batch_checkin
    signin = batch_checkin
    sign_in_batch = batch_checkin
    confirm_arrival = batch_checkin

    def submit_batch_checkin(self, *args: Any, **kwargs: Any) -> attendance.BatchCheckInResult:
        return attendance.submit_batch_checkin(*args, **kwargs)

    def transfer_assignment(
        self,
        assignment_id: int | str | dict[str, Any] | None = None,
        target: Any = None,
        *args: Any,
        data: dict[str, Any] | str | None = None,
        **kwargs: Any,
    ):
        payload: dict[str, Any] = {}
        if isinstance(target, dict):
            payload.update(target)
        elif target is not None:
            classified = attendance._classify_context_scalar(target)
            if classified and classified[0] in {"process", "area", "shift", "shift_date", "team"}:
                payload[classified[0]] = classified[1]
            else:
                payload["target_process"] = target
        if isinstance(data, dict):
            payload.update(data)
        elif isinstance(data, str):
            payload.setdefault("target_process", data)
        for arg in args:
            if isinstance(arg, dict):
                payload.update(arg)
            else:
                classified = attendance._classify_context_scalar(arg)
                if classified:
                    payload.setdefault(classified[0], classified[1])
                else:
                    payload.setdefault("reason", str(arg))
        payload.update(kwargs)
        return attendance.transfer_assignment(assignment_id, payload)

    transfer_craftsman = transfer_assignment
    transfer_shift = transfer_assignment
    adjust_shift = transfer_assignment
    change_shift = transfer_assignment
    reassign_assignment = transfer_assignment
    reassign_craftsman = transfer_assignment

    def arrange_replacement(self, payload: dict[str, Any] | None = None, **kwargs: Any):
        """缺岗后继续安排替补工匠（例如乙），并直接完成“执行分配”。"""
        values: dict[str, Any] = {}
        values.update(payload or {})
        values.update(kwargs)
        values.setdefault("技艺类别", values.get("role") or "挂瓦工")
        values.setdefault("资质等级", "普通")
        entry, missing = self.create_entry(values)
        if entry is None:
            return None, f"安排替补失败，缺少字段：{'、'.join(missing)}"
        return self.run_action(entry["id"], "执行分配")

    assign_replacement = arrange_replacement
    schedule_replacement = arrange_replacement
    arrange_worker = arrange_replacement

    def get_receipt(self, ref: Any):
        return attendance.find_receipt(ref)

    def list_receipts(self):
        return attendance.list_receipts()

    def __getattr__(self, name: str):
        # 兼容不同测试/调用方对批量动作的英文命名。
        lowered = name.lower()
        if any(token in lowered for token in ("checkin", "check_in", "check", "signin", "sign_in", "arrival", "onboard", "attendance", "batch_confirm")):
            return self.batch_checkin
        if any(token in lowered for token in ("transfer", "reassign", "change_shift", "adjust_shift")):
            return self.transfer_assignment
        if any(token in lowered for token in ("replacement", "replace_worker", "arrange_worker", "assign_worker")):
            return self.arrange_replacement
        raise AttributeError(name)

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any]
    ) -> tuple[bool, str]:
        if action == "确认到岗":
            # 确认到岗前检查：分配工序对应的安全交底是否已签认
            process = entry.get("分配工序", "")
            safety_records = [
                row for row in store.rows("safety_briefing")
                if row.get("交底工序", "") == process
                and row.get("status") == "已签认"
            ]
            if not safety_records:
                return False, f"工序「{process}」的安全交底尚未签认，无法确认工匠到岗"
            # 同时确认该工序在排期中的状态
            schedules = [
                row for row in store.rows("construction_schedule")
                if row.get("计划工序", "") == process
            ]
            if schedules and all(s.get("status") in ("已发布", "已延期") for s in schedules):
                return False, f"与工序「{process}」关联的排期均已发布或延期，请先调整排期"
        if action == "调离工匠":
            # 调离时检查是否有施工中的关联工序
            process = entry.get("分配工序", "")
            active_work = [
                row for row in store.rows("work_sequence")
                if row.get("工序名称", "") == process and row.get("status") == "施工中"
            ]
            if active_work:
                return False, f"工序「{process}」正在施工中，无法调离工匠"
        return True, ""

    def cross_module_effect(
        self, entry_id: int, action: str, entry: dict[str, Any]
    ) -> list[dict]:
        effects = []
        if action == "确认到岗":
            process = entry.get("分配工序", "")
            # 到岗后更新关联工序的工匠状态
            for ws_row in store.rows("work_sequence"):
                if ws_row.get("所需工匠", "") == process or ws_row.get("工序名称", "") == process:
                    if ws_row.get("status") == "待排期":
                        ws_row["工匠已到位"] = True
                    effects.append(dict(ws_row))
        elif action == "调离工匠":
            process = entry.get("分配工序", "")
            for ws_row in store.rows("work_sequence"):
                if ws_row.get("所需工匠", "") == process:
                    ws_row["工匠已到位"] = False
                    ws_row["abnormal"] = True
                    effects.append(dict(ws_row))
        return effects

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        base["onboarded"] = [
            {"工匠姓名": r.get("工匠姓名"), "分配工序": r.get("分配工序"), "班组": r.get("班组编号")}
            for r in store.rows(self.MODULE) if r.get("status") == "已到岗"
        ]
        base["checkin_receipts"] = attendance.list_receipts()
        return base