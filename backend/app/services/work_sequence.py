"""工序编排领域服务：编排修缮工序顺序，发布工序时检查前置工序完成状态、安全交底和工匠到岗。"""
from __future__ import annotations

from typing import Any

from app.runtime import action_context
from app.services import attendance
from app.services.base import BaseModuleService
from app.store import store


class WorkSequenceService(BaseModuleService):
    MODULE = "work_sequence"
    ENTITY = "工序卡"
    OPERATION_TERM = "发布工序"
    LIST_FIELDS = ["工序名称", "前置工序", "所需工匠", "施工区域", "预计工时", "编排人", "工序状态", "备注说明"]
    REQUIRED_FIELDS = ["工序名称", "前置工序", "所需工匠"]
    STATUS_ORDER = ["待排期", "已发布", "施工中", "已完成"]
    ACTION_RULES = {"发布工序": "已发布", "开始施工": "施工中", "完成工序": "已完成"}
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
        if action in {
            "凭回执开工", "领取当班开工", "当班开工", "领取开工", "确认开工",
            "claim_start", "start_with_receipt", "start",
        }:
            ctx["work_sequence_id"] = entry_id
            work = store.find(self.MODULE, entry_id) or {"id": entry_id}
            receipt_ref = ctx.get("receipt_id") or ctx.get("receipt_no")
            return attendance.claim_start(receipt_ref, **ctx) if receipt_ref else attendance.claim_start(**ctx)
        with attendance.domain_lock():
            return super().run_action(entry_id, action, ctx)

    def start_with_receipt(self, receipt_ref: Any = None, work_sequence_id: Any = None, *args: Any, **kwargs: Any):
        if work_sequence_id is not None:
            kwargs["work_sequence_id"] = work_sequence_id
        return attendance.claim_start(receipt_ref, **kwargs)

    claim_shift_start = start_with_receipt
    claim_current_shift_start = start_with_receipt

    def start_work(self, entry_id: int, receipt_id: Any = None, **kwargs: Any):
        if receipt_id is not None:
            kwargs["receipt_id"] = receipt_id
        return self.run_action(entry_id, "开始施工", kwargs)

    start_construction = start_work

    def __getattr__(self, name: str):
        lowered = name.lower()
        if any(token in lowered for token in ("claim_start", "start_with_receipt", "shift_start", "start_shift", "当班开工", "领取开工")):
            return self.start_with_receipt
        raise AttributeError(name)

    def cross_module_verify(
        self, entry_id: int, action: str, entry: dict[str, Any]
    ) -> tuple[bool, str]:
        if action == "发布工序":
            # 1. 检查前置工序是否已完成
            prereq = entry.get("前置工序", "")
            if prereq and prereq != "无":
                matched = False
                for row in store.rows("work_sequence"):
                    if row.get("工序名称", "") == prereq and row.get("id") != entry_id:
                        matched = True
                        if row.get("status") != "已完成":
                            return False, f"前置工序「{prereq}」尚未完成，当前状态「{row.get('status', '')}」"
                        break
                if not matched and prereq != "无":
                    return False, f"前置工序「{prereq}」在系统中不存在"
            # 2. 检查关联安全交底是否已签认
            process_name = entry.get("工序名称", "")
            safety_records = store.query_by_field("safety_briefing", "交底工序", process_name)
            if not safety_records:
                return False, f"工序「{process_name}」缺少安全交底记录"
            unsigned = [r for r in safety_records if r.get("status") != "已签认"]
            if unsigned:
                return False, f"安全交底未完全签认，尚有{len(unsigned)}条待签认"
        if action == "开始施工":
            process_name = entry.get("工序名称", "")
            ctx = dict(action_context.get())

            # 新班组签到链路：必须由当天当班次、同作业面且角色齐全的回执放行。
            receipt, receipt_reason = attendance.find_start_receipt(entry, ctx)
            explicit_receipt = bool(ctx.get("receipt_id") or ctx.get("receipt_no") or ctx.get("回执ID") or ctx.get("回执编号"))
            if explicit_receipt:
                if receipt is None:
                    return False, receipt_reason
            elif receipt is not None:
                # find_start_receipt 已检查作业面、日期、班次以及回执是否已被其他工序使用。
                pass
            else:
                # 向后兼容旧测试/旧数据：没有任何签到回执时，沿用“该工序分配记录均已到岗”的判断。
                craftsmen = store.query_by_field("craftsman_assign", "分配工序", process_name)
                shift_scoped = [c for c in craftsmen if c.get("班次") or c.get("当班日期") or c.get("施工区域")]
                if shift_scoped:
                    not_arrived = [c for c in shift_scoped if c.get("status") != "已到岗"]
                    if not_arrived:
                        detail = "、".join(
                            f"#{c.get('id')} {c.get('工匠姓名', '')}({c.get('status', '')})"
                            for c in not_arrived[:5]
                        )
                        return False, f"本班次工匠尚未全部到岗：{detail}"
                elif craftsmen and any(c.get("status") != "已到岗" for c in craftsmen):
                    return False, "该工序的工匠尚未全部到岗"

            # 检查关联排期是否已发布
            schedules = store.query_by_field("construction_schedule", "计划工序", process_name)
            if schedules:
                unreleased = [s for s in schedules if s.get("status") == "编制中"]
                if unreleased:
                    return False, "关联施工排期还未发布"
        return True, ""

    def cross_module_effect(
        self, entry_id: int, action: str, entry: dict[str, Any]
    ) -> list[dict]:
        effects = []
        if action == "开始施工":
            ctx = dict(action_context.get())
            receipt, reason = attendance.consume_start_receipt(entry, ctx)
            if receipt is not None:
                entry["开工回执"] = receipt.get("receipt_no")
                entry["开工回执ID"] = receipt.get("id")
                effects.append(dict(receipt))
        if action == "完成工序":
            process_name = entry.get("工序名称", "")
            # 工序完成后联动更新关联施工排期
            for sched in store.rows("construction_schedule"):
                if sched.get("计划工序", "") == process_name:
                    if sched.get("status") == "执行中":
                        sched["里程碑节点"] = f"{process_name}已完成"
                        effects.append(dict(sched))
            # 联动更新修缮日志中关联日志
            for log in store.rows("restoration_log"):
                if log.get("对应工序", "") == process_name:
                    if log.get("status") in ("已审核", "已填写"):
                        log["status"] = "已归档"
                        log["pending"] = False
                        effects.append(dict(log))
        return effects

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        # 返回工序依赖图
        all_rows = store.rows(self.MODULE)
        base["dependency_graph"] = [
            {"工序": r.get("工序名称"), "前置": r.get("前置工序"), "状态": r.get("status")}
            for r in all_rows
        ]
        base["completed"] = [r.get("工序名称") for r in all_rows if r.get("status") == "已完成"]
        base["start_todos"] = [
            {
                "work_sequence_id": r.get("id"),
                "工序名称": r.get("工序名称"),
                "施工区域": r.get("施工区域"),
                "status": r.get("status"),
                "开工待办": r.get("开工待办") or ("可凭回执开工" if r.get("开工条件满足") else "等待班组签到"),
                "ready": bool(r.get("开工条件满足")),
                "receipt_no": r.get("最新签到回执") or r.get("开工回执"),
                "missing_reason": r.get("缺岗原因", ""),
            }
            for r in all_rows
            if r.get("status") in {"已发布", "施工中"} or r.get("开工待办")
        ]
        base["checkin_receipts"] = attendance.list_receipts()
        return base